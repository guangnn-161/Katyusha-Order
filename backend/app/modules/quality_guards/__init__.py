"""Loopback-only REST API over the offline Quality Guards service."""

import logging
from ipaddress import ip_address
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException

from app.core.config import get_settings
from app.core.module import LoadedModule
from app.modules.submission_hub import _LOCAL_HOST, _validate_payload
from app.quality_guards.service import QualityGuardsError, QualityGuardsService
from app.submission_hub.service import SubmissionHubError, parse_strict_json

from . import contracts as c

PREFIX = ""
API_PATH = "/api/quality-guards"
NO_STORE = {"Cache-Control": "no-store"}
_CACHE_DOC = {"Cache-Control": {"schema": {"type": "string", "enum": ["no-store"]}}}
_SCOPE_KEYS = {"account", "accountid", "actor", "actorid", "owner", "ownerid", "alphaowner",
               "sessiongeneration", "scoperegion", "scopeoverride", "accountscope", "actorscope",
               "sessionid", "sessionkey", "ownertoken"}
_LOG = logging.getLogger(__name__)


def _scope_key(key: str) -> bool:
    normalized = key.lower().replace("-", "").replace("_", "")
    return normalized in _SCOPE_KEYS or normalized.removeprefix("x") in _SCOPE_KEYS


def _reject_scope(value: object) -> None:
    if isinstance(value, dict):
        if any(_scope_key(key) for key in value):
            raise QualityGuardsError("INVALID_INPUT", "Account and actor scope are selected by the server.")
        for item in value.values():
            _reject_scope(item)
    elif isinstance(value, list):
        for item in value:
            _reject_scope(item)


def _is_loopback(peer: str | None) -> bool:
    if peer in {"testclient", "localhost"}:
        return True
    try:
        address = ip_address(peer)
    except ValueError:
        return False
    return (getattr(address, "ipv4_mapped", None) or address).is_loopback


def require_local_request(request: Request) -> None:
    hosts = request.headers.getlist("host")
    origins = request.headers.getlist("origin")
    fetch_sites = request.headers.getlist("sec-fetch-site")
    peer = request.client.host if request.client else None
    host = _LOCAL_HOST.fullmatch(hosts[0]) if len(hosts) == 1 else None
    valid_origins = {f"{request.scope['scheme']}://{hosts[0]}", get_settings().frontend_dev_origin} if host else set()
    if (
        host is None or not _is_loopback(peer)
        or (host[1].lower() == "testserver" and peer != "testclient")
        or (host[2] is not None and not 0 < int(host[2]) <= 65535)
        or (origins and (len(origins) != 1 or origins[0] not in valid_origins))
        or any(site not in {"same-origin", "same-site", "none"} for site in fetch_sites)
        or len(fetch_sites) > 1
    ):
        raise QualityGuardsError("INVALID_INPUT", "Quality Guards requires loopback access.", status_code=403)
    query_keys = [key for key, _ in request.query_params.multi_items()]
    if len(set(query_keys)) != len(query_keys):
        raise QualityGuardsError("INVALID_INPUT", "Multiple values for a query parameter are not allowed.")
    if any(_scope_key(key) for key in (*query_keys, *request.headers)):
        raise QualityGuardsError("INVALID_INPUT", "Account and actor scope are selected by the server.")


async def _strict_body(request: Request) -> None:
    raw = await request.body()
    if raw:
        try:
            media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if media_type != "application/json":
                raise ValueError
            payload = parse_strict_json(raw)
            if not isinstance(payload, dict):
                raise ValueError
            _validate_payload(payload, allow_account=True)
            _reject_scope(payload)
        except (ValueError, RecursionError, ArithmeticError, SubmissionHubError):
            raise QualityGuardsError(
                "INVALID_INPUT", "Expected a UTF-8 JSON object with unique keys and finite numbers.",
            ) from None
        request.state.quality_guards_payload = payload


def error_response(exc: QualityGuardsError) -> JSONResponse:
    envelope = c.QualityGuardsErrorResponse.model_validate({
        "error": {"code": exc.code, "message": exc.message, "details": exc.details},
    })
    return JSONResponse(
        status_code=exc.status_code, headers=NO_STORE, content=envelope.model_dump(mode="json", exclude_none=True),
    )


def _route_error(status_code: int) -> JSONResponse:
    code, message = {
        400: ("INVALID_INPUT", "The request does not match the Quality Guards API contract."),
        401: ("AUTH_REQUIRED", "A verified local account is required."),
        403: ("INVALID_INPUT", "Quality Guards requires loopback access."),
        404: ("NOT_FOUND", "The requested record or route was not found."),
        405: ("INVALID_INPUT", "The method is unavailable for this route."),
        422: ("INVALID_INPUT", "The request does not match the Quality Guards API contract."),
    }.get(status_code, ("INTERNAL_ERROR", "Quality Guards could not complete the request."))
    if code == "INTERNAL_ERROR":
        status_code = 500
    return error_response(QualityGuardsError(code, message, status_code=status_code))


async def handle_prefix_request(request: Request, call_next) -> Response:
    """Apply transport guards and normalize failures before the global session gate."""
    try:
        require_local_request(request)
        await _strict_body(request)
        response = await call_next(request)
        if not getattr(request.state, "quality_guards_routed", False):
            if request.method == "OPTIONS" and response.status_code < 400:
                pass  # Successful CORS preflight.
            else:
                original = response
                status = original.status_code
                response = _route_error(status if status >= 400 else 404)
                if status == 405 and "allow" in original.headers:
                    response.headers["Allow"] = original.headers["allow"]
    except QualityGuardsError as exc:
        response = error_response(exc)
    except Exception as exc:
        _LOG.error("Quality Guards request failed (%s).", type(exc).__name__)
        response = _route_error(500)
    response.headers.update(NO_STORE)
    return response


class QualityGuardsRoute(APIRoute):
    def __init__(self, *args, **kwargs):
        kwargs["response_model_exclude_unset"] = True
        super().__init__(*args, **kwargs)

    def get_route_handler(self):
        handler = super().get_route_handler()
        has_query = bool(self.dependant.query_params)
        has_body = self.body_field is not None

        async def guarded(request: Request) -> Response:
            request.state.quality_guards_routed = True
            try:
                if (not has_query and request.query_params) or (
                    not has_body and hasattr(request.state, "quality_guards_payload")
                ):
                    return _route_error(400)
                return await handler(request)
            except RequestValidationError as exc:
                issues = [
                    {"location": list(error["loc"][:1]), "type": error["type"]}
                    for error in exc.errors()
                ]
                return error_response(QualityGuardsError(
                    "INVALID_INPUT", "The request does not match the Quality Guards API contract.", {"issues": issues},
                ))
            except QualityGuardsError as exc:
                return error_response(exc)
            except PermissionError:
                return _route_error(401)
            except HTTPException as exc:
                return _route_error(exc.status_code)

        return guarded


def get_quality_guards_service() -> QualityGuardsService:
    return QualityGuardsService()


Service = Annotated[QualityGuardsService, Depends(get_quality_guards_service)]


router = APIRouter(
    prefix=API_PATH, tags=["quality-guards"], route_class=QualityGuardsRoute,
    default_response_class=JSONResponse,
    responses={
        200: {"headers": _CACHE_DOC},
        **{status: {"model": c.QualityGuardsErrorResponse, "headers": _CACHE_DOC}
           for status in (400, 401, 403, 404, 405, 409, 422, 500)},
    },
)
MODULE = LoadedModule("quality_guards", router, "", None)


def _created_docs(model) -> dict:
    return {201: {"model": model, "headers": _CACHE_DOC}}


def _evaluation(response: Response, outcome):
    result, replayed = outcome
    response.status_code = 200 if replayed else 201
    return result


@router.get("/policy", response_model=c.QualityPolicy)
def get_policy(query: Annotated[c.RegionQuery, Query()], service: Service):
    return service.get_policy(service.resolve_verified_account()[0], query.region)


@router.patch("/policy", response_model=c.QualityPolicy)
def update_policy(body: c.PolicyPatchRequest, service: Service):
    account, actor = service.resolve_verified_account()
    return service.update_policy(account, actor_id=actor, **body.model_dump(exclude_unset=True))


@router.get("/dead-cores", response_model=c.DeadCoreList)
def list_dead_cores(query: Annotated[c.DeadCoreQuery, Query()], service: Service):
    return service.list_dead_cores(service.resolve_verified_account()[0], **query.model_dump())


@router.post("/dead-cores/ban", response_model=c.DeadCoreItem, responses=_created_docs(c.DeadCoreItem))
def ban_dead_core(body: c.DeadCoreBanRequest, response: Response, service: Service):
    account, actor = service.resolve_verified_account()
    result = service.ban_dead_core(account, actor_id=actor, **body.model_dump(exclude_unset=True))
    response.status_code = 201 if body.expected_revision == 0 else 200
    return result


@router.post("/dead-cores/{id}/release", response_model=c.DeadCoreItem)
def release_dead_core(id: UUID, body: c.ChangeRequest, service: Service):
    account, actor = service.resolve_verified_account()
    return service.release_dead_core(account, str(id), actor_id=actor, **body.model_dump())


@router.post("/dead-cores/{id}/extend", response_model=c.DeadCoreItem)
def extend_dead_core(id: UUID, body: c.ExpiryChangeRequest, service: Service):
    account, actor = service.resolve_verified_account()
    return service.extend_dead_core(account, str(id), actor_id=actor, **body.model_dump())


@router.get("/field-blacklist", response_model=c.FieldList)
def list_field_blacklist(query: Annotated[c.FieldBlacklistQuery, Query()], service: Service):
    return service.list_field_blacklist(service.resolve_verified_account()[0], **query.model_dump())


@router.post("/field-blacklist", response_model=c.FieldItem, responses=_created_docs(c.FieldItem))
def add_field_blacklist(body: c.FieldAddRequest, response: Response, service: Service):
    account, actor = service.resolve_verified_account()
    result = service.add_field_blacklist(account, actor_id=actor, **body.model_dump(exclude_unset=True))
    response.status_code = 201 if body.expected_revision == 0 else 200
    return result


@router.post("/field-blacklist/{id}/release", response_model=c.FieldItem)
def release_field_blacklist(id: UUID, body: c.ChangeRequest, service: Service):
    account, actor = service.resolve_verified_account()
    return service.release_field_blacklist(account, str(id), actor_id=actor, **body.model_dump())


@router.post("/field-blacklist/{id}/override", response_model=c.FieldItem)
def override_field_blacklist(id: UUID, body: c.ExpiryChangeRequest, service: Service):
    account, actor = service.resolve_verified_account()
    return service.override_field_blacklist(account, str(id), actor_id=actor, **body.model_dump())


@router.post("/preflight", response_model=c.PreflightRun, responses=_created_docs(c.PreflightRun))
def run_preflight(body: c.PreflightRequest, request: Request, response: Response, service: Service):
    account, actor = service.resolve_verified_account()
    candidates = [row.model_dump(exclude_unset=True) for row in body.candidates]
    for candidate, raw in zip(candidates, request.state.quality_guards_payload["candidates"], strict=True):
        if "truncation" in candidate["settings"]:
            # Preserve exact decimal input for the D5 replay hash.
            candidate["settings"]["truncation"] = raw["settings"]["truncation"]
    return _evaluation(response, service.run_preflight(
        account, body.region, candidates=candidates, request_id=body.request_id, actor_id=actor, include_replay=True,
    ))


@router.get("/preflight", response_model=c.PreflightList)
def list_preflight(query: Annotated[c.OptionalRegionQuery, Query()], service: Service):
    return service.list_preflight_runs(service.resolve_verified_account()[0], region=query.region)


@router.get("/preflight/{run_id}", response_model=c.PreflightRun)
def get_preflight(run_id: UUID, service: Service):
    return service.get_preflight_run(service.resolve_verified_account()[0], str(run_id))


@router.post("/radar/evaluate", response_model=c.RadarSnapshot, responses=_created_docs(c.RadarSnapshot))
def evaluate_radar(body: c.RadarRequest, response: Response, service: Service):
    account, actor = service.resolve_verified_account()
    values = body.model_dump(exclude_unset=True)
    return _evaluation(response, service.evaluate_radar(
        account, actor_id=actor, include_replay=True, referenced_only=True,
        attempted_expressions=values.pop("attempted_expression_refs", ()), rounds=values.pop("round_refs", ()),
        expressions_complete="attempted_expression_refs" in body.model_fields_set, **values,
    ))


@router.get("/radar/snapshots", response_model=c.RadarList)
def list_radar_snapshots(query: Annotated[c.RadarQuery, Query()], service: Service):
    return service.list_radar_snapshots(service.resolve_verified_account()[0], limit=None, **query.model_dump())


@router.get("/radar/snapshots/{id}", response_model=c.RadarSnapshot)
def get_radar_snapshot(id: UUID, service: Service):
    return service.get_radar_snapshot(service.resolve_verified_account()[0], str(id))


@router.post("/diagnostics/is-ladder", response_model=c.IsLadderReport, responses=_created_docs(c.IsLadderReport))
def evaluate_is_ladder(body: c.IsLadderRequest, response: Response, service: Service):
    account, actor = service.resolve_verified_account()
    return _evaluation(response, service.evaluate_is_ladder_report(
        account, body.region, metrics=body.evidence_ref.model_dump(), alpha_id=body.alpha_id,
        request_id=body.request_id, actor_id=actor, include_replay=True,
    ))


@router.post("/diagnostics/failures", response_model=c.FailureTaxonomyReport,
             responses=_created_docs(c.FailureTaxonomyReport))
def evaluate_failures(body: c.FailureRequest, response: Response, service: Service):
    account, actor = service.resolve_verified_account()
    references = sorted(body.evidence_refs, key=lambda ref: (ref.kind, ref.id))
    return _evaluation(response, service.evaluate_failure_taxonomy_report(
        account, region=body.region, alpha_id=body.alpha_id, evidence_refs=[ref.model_dump() for ref in references],
        request_id=body.request_id, actor_id=actor, include_replay=True,
    ))


@router.get("/diagnostics", response_model=c.DiagnosticList)
def list_diagnostics(query: Annotated[c.DiagnosticQuery, Query()], service: Service):
    return service.list_diagnostic_reports(service.resolve_verified_account()[0], limit=None, **query.model_dump())


@router.get("/diagnostics/{report_id}", response_model=c.IsLadderReport | c.FailureTaxonomyReport)
def get_diagnostics(report_id: UUID, service: Service):
    return service.get_diagnostic_report(service.resolve_verified_account()[0], str(report_id))


@router.get("/history", response_model=c.HistoryPage)
def list_history(query: Annotated[c.HistoryQuery, Query()], service: Service):
    filters = query.model_dump(exclude={"cursor", "limit"}, exclude_none=True, by_alias=True)
    return service.list_history(service.resolve_verified_account()[0], filters=filters, limit=query.limit, cursor=query.cursor)


@router.get("/history/{event_id}", response_model=c.HistoryEvent)
def get_history(event_id: UUID, service: Service):
    return service.get_history_event(service.resolve_verified_account()[0], str(event_id))


@router.post("/history/{event_id}/corrections", status_code=201, response_model=c.HistoryEvent,
             responses={201: {"headers": _CACHE_DOC}})
def correct_history(event_id: UUID, body: c.CorrectionRequest, service: Service):
    account, actor = service.resolve_verified_account()
    evidence = {"evidence_ref": body.evidence_ref.model_dump()} if body.evidence_ref else None
    return service.create_audit_correction(account, str(event_id), reason=body.reason, evidence=evidence, actor_id=actor)


@router.get("/exports/history", response_model=c.HistoryExport, responses={200: {
    "headers": {**_CACHE_DOC, "Content-Disposition": {"schema": {"type": "string"}}},
    "content": {c.CSV_MEDIA_TYPE: {"schema": {"type": "string", "format": "binary"}}},
}})
def export_history(query: Annotated[c.HistoryExportQuery, Query()], service: Service):
    filters = query.model_dump(exclude={"format", "watermark"}, exclude_none=True, by_alias=True)
    result = service.export_history(service.resolve_verified_account()[0], format=query.format, filters=filters, watermark=query.watermark)
    return Response(result["content_bytes"], media_type=result["media_type"], headers=result["headers"])
