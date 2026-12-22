"""Loopback-only Heuristics routes scoped to the verified Katyusha account."""

from ipaddress import ip_address
from typing import Annotated
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from app.analytics.alpha_library import library_rows
from app.core.config import get_settings
from app.db import base
from app.heuristics import dossier, service
from app.memetic.launch import Conflict
from app.memetic.runtime import current_runtime

from . import contracts
from .contracts import HeuristicsError


def _is_loopback(host: str | None) -> bool:
    if host in {"localhost", "testserver"}:
        return True
    try:
        address = ip_address(host)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return (mapped or address).is_loopback


def _require_loopback(request: Request) -> None:
    origin = request.headers.get("origin")
    try:
        local = (
            request.client is not None
            and (request.client.host == "testclient" or _is_loopback(request.client.host))
            and _is_loopback(request.url.hostname)
            and (
                origin is None
                or (
                    _is_loopback(urlsplit(origin).hostname)
                    and origin in {str(request.base_url).rstrip("/"), get_settings().frontend_dev_origin}
                )
            )
        )
    except ValueError:
        local = False
    if not local:
        raise HeuristicsError(403, "forbidden", "Heuristics is available only from local Katyusha.")


def _session_required() -> HeuristicsError:
    return HeuristicsError(401, "session_required", "A verified Katyusha session is required.")


def _verified_account(runtime) -> str:
    try:
        if runtime.verify() is not False and (account := runtime.scope.account):
            return account
    except (AttributeError, Conflict, PermissionError):
        pass
    raise _session_required()


def _verified_runtime(request: Request):
    runtime = getattr(request.app.state, "memetic_runtime", None)
    if runtime is not None:
        return runtime, _verified_account(runtime)
    try:
        runtime = current_runtime()
        return runtime, _verified_account(runtime)
    except (Conflict, PermissionError, HeuristicsError):
        # An active BRAIN adapter must provide the same verified scope as Katyusha.
        runtime = getattr(request.app.state, "brain_runtime", None)
        return runtime, _verified_account(runtime)


class AccountRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request: Request) -> Response:
            try:
                _require_loopback(request)
                runtime, account_id = await run_in_threadpool(_verified_runtime, request)
                request.state.heuristics_account_id = account_id
                request.state.heuristics_runtime = runtime
                try:
                    response = await handler(request)
                finally:
                    if await run_in_threadpool(_verified_account, runtime) != account_id:
                        raise _session_required()
            except RequestValidationError as error:
                issue = HeuristicsError(
                    422, "invalid_request", "The request does not match the API contract.",
                    errors=[
                        {"location": record["loc"], "type": record["type"]}
                        for record in error.errors()
                    ],
                )
                response = JSONResponse(issue.body.model_dump(mode="json"), status_code=422)
            except HeuristicsError as issue:
                response = JSONResponse(issue.body.model_dump(mode="json"), status_code=issue.status_code)
            except (service.ServiceError, dossier.DossierConflictError, dossier.DossierValidationError) as issue:
                status = (
                    issue.status_code if isinstance(issue, service.ServiceError)
                    else 409 if isinstance(issue, dossier.DossierConflictError) else 422
                )
                response = _error_response(status, issue.code, issue.reason, issue.details)
            except dossier.DossierNotFoundError:
                response = _error_response(404, "DOSSIER_NOT_FOUND", "Alpha dossier was not found.")
            except PermissionError:
                issue = _session_required()
                response = _error_response(issue.status_code, issue.body.code, issue.body.reason)
            response.headers["Cache-Control"] = "no-store"
            return response

        return guarded


# The module loader adds PREFIX at mount time. The router owns this module's prefix.
PREFIX = ""
router = APIRouter(
    prefix="/api/heuristics",
    tags=["heuristics"],
    route_class=AccountRoute,
    responses={
        status: {"model": contracts.ErrorResponse}
        for status in (401, 403, 404, 409, 410, 422)
    },
)

# Exclude absent phase fields while preserving explicitly nullable measurements.
response_options = {"response_model_exclude_unset": True}


class StudySchedule(contracts.ScheduleModel):
    final_is: contracts.WindowModel | None = None


class StudyInputs(contracts.PreviewRequest):
    schedule: StudySchedule


class StudyPreview(contracts.PreviewResponse):
    inputs: StudyInputs


class StudyResponse(contracts.StudyResponse):
    preview: StudyPreview


class StudyListResponse(contracts.StudyListResponse):
    items: list[StudyResponse]


def _error_response(status, code, reason, details=None):
    body = contracts.ErrorResponse(code=code, reason=reason, details=details)
    return JSONResponse(body.model_dump(mode="json"), status_code=status)


def _override(request, name):
    return getattr(request.app.state, f"heuristics_{name}", None)


def _call(request, action, *args, include_library=False, **kwargs):
    account_id = request.state.heuristics_account_id
    with base.db_session() as db:
        if include_library:
            runtime = request.state.heuristics_runtime
            history = getattr(runtime, "alpha_history", None)
            kwargs["library_rows"] = library_rows(db, account_id, history() if history else ())
        return action(db, account_id, *args, **kwargs)


class ProbeQuery(contracts.ProbeQuery):
    instrument: str | None = None


@router.get("/probes", response_model=contracts.ProbeListResponse, **response_options)
def list_probes(request: Request, query: Annotated[ProbeQuery, Query()]):
    return _call(
        request, service.list_probes, query.model_dump(exclude_none=True),
        runtime=request.state.heuristics_runtime, fixture_probes=_override(request, "fixture_probes"),
        catalog=_override(request, "catalog"), brain_provider=_override(request, "brain_provider"),
    )


@router.post(
    "/studies/preview", status_code=201, response_model=contracts.PreviewResponse, **response_options,
)
def preview_study(request: Request, payload: contracts.PreviewRequest):
    data = payload.model_dump(mode="json", exclude_unset=True)
    if payload.super_control is not None:
        data["super_control"]["factor"] = payload.super_control.factor.upper()
    cap = _override(request, "account_concurrency_cap")
    return _call(
        request, service.create_preview, data,
        runtime=request.state.heuristics_runtime,
        catalog=_override(request, "catalog"),
        fixture_probes=_override(request, "fixture_probes"),
        **({"account_concurrency_cap": cap} if cap is not None else {}),
    )


@router.post(
    "/studies",
    status_code=201,
    response_model=StudyResponse,
    responses={202: {"model": contracts.StudyResponse, "description": "Live study queued"}},
    **response_options,
)
def confirm_study(request: Request, response: Response, payload: contracts.ConfirmRequest):
    study, status = _call(
        request, service.confirm_study, payload.model_dump(),
        runtime=request.state.heuristics_runtime,
        brain_provider=_override(request, "brain_provider"),
        offline_evaluator=_override(request, "offline_evaluator"),
        catalog=_override(request, "catalog"),
    )
    response.status_code = status
    return study


@router.get("/studies", response_model=StudyListResponse, **response_options)
def list_studies(request: Request):
    return _call(request, service.list_studies)


@router.get("/studies/{study_id}", response_model=StudyResponse, **response_options)
def get_study(request: Request, study_id: str):
    return _call(request, service.get_study, study_id)


@router.post(
    "/studies/{study_id}/lock-shortlist", response_model=StudyResponse, **response_options,
)
def lock_shortlist(request: Request, study_id: str):
    return _call(request, service.lock_shortlist, study_id)


@router.post("/studies/{study_id}/pause", response_model=StudyResponse, **response_options)
def pause_study(request: Request, study_id: str):
    return _call(request, service.pause_study, study_id)


@router.post("/studies/{study_id}/cancel", response_model=StudyResponse, **response_options)
def cancel_study(request: Request, study_id: str):
    return _call(request, service.cancel_study, study_id)


@router.post("/studies/{study_id}/resume", response_model=StudyResponse, **response_options)
def resume_study(request: Request, study_id: str):
    return _call(
        request, service.resume_study, study_id, runtime=request.state.heuristics_runtime,
        brain_provider=_override(request, "brain_provider"),
    )


@router.post("/studies/{study_id}/reconcile", response_model=StudyResponse, **response_options)
def reconcile_study(request: Request, study_id: str):
    return _call(request, service.reconcile_study, study_id, brain_provider=_override(request, "brain_provider"),
                 runtime=request.state.heuristics_runtime)


@router.post("/studies/{study_id}/candidates/{candidate_id}/save", response_model=contracts.SaveCandidateResponse)
def save_candidate(request: Request, study_id: str, candidate_id: str):
    return _call(request, service.save_candidate_to_library, study_id, candidate_id)


@router.get(
    "/studies/{study_id}/export",
    response_model=contracts.ExportResponse,
    responses={200: {"content": {"text/csv": {"schema": {"type": "string"}}}}},
    **response_options,
)
def export_study(request: Request, study_id: str, query: Annotated[contracts.ExportQuery, Query()]):
    data, media_type = _call(
        request, service.export_study, study_id, fmt=query.format,
        arm_id=query.arm_id, status=query.status, kind=query.kind, q=query.q,
    )
    if query.format == "csv":
        filename = f"katyusha-study-{quote(study_id, safe='')}.csv"
        return Response(content=data, media_type=media_type,
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})
    return data


@router.get("/alphas/{ref}", response_model=contracts.DossierResponse, **response_options)
def get_dossier(request: Request, ref: str, query: Annotated[contracts.DossierQuery, Query()]):
    if ref.startswith("campaign:"):
        from app.modules.ops_center.campaign_contracts import CampaignDossier
        result = _call(request, dossier.get_alpha_dossier, ref, study_id=query.study_id, compare_to=query.compare_to)
        return JSONResponse(CampaignDossier.model_validate(result).model_dump(mode="json"))
    return _call(
        request, dossier.get_alpha_dossier, ref, include_library=True,
        study_id=query.study_id, compare_to=query.compare_to,
    )


@router.post(
    "/alphas/{ref}/recheck-correlation", status_code=202,
    response_model=contracts.RecheckAcceptedResponse, **response_options,
)
def recheck_correlation(request: Request, ref: str):
    return _call(request, dossier.request_correlation_recheck, ref, include_library=True)


@router.get("/recheck-queue", response_model=contracts.QueueListResponse, **response_options)
def list_recheck_queue(request: Request):
    return _call(request, dossier.list_recheck_queue)


@router.get("/watchlist", response_model=contracts.WatchListResponse, **response_options)
def list_watchlist(request: Request, query: Annotated[contracts.WatchQuery, Query()]):
    return _call(
        request, dossier.list_watchlist, include_library=True,
        status=query.status, kind=query.kind, q=query.q,
    )


@router.put("/watchlist/{ref}", response_model=contracts.WatchResponse, **response_options)
def update_watch(request: Request, ref: str, payload: contracts.WatchUpdateRequest):
    return _call(request, dossier.upsert_watchlist, ref, note=payload.note, include_library=True)


@router.delete("/watchlist/{ref}", status_code=204, response_class=Response)
def delete_watch(request: Request, ref: str):
    _call(request, dossier.delete_watchlist, ref, include_library=True)
    return Response(status_code=204)
