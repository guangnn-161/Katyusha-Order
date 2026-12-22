"""Loopback-only Osmosis routes bound to the server-selected account."""

import json
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from app.db import base
from app.modules.heuristics import HeuristicsError, _require_loopback, _verified_account
from app.osmosis.service import (
    AceOsmosisBrainGateway, OsmosisBrainGateway, OsmosisService, OsmosisServiceError,
    parse_retry_after,
)

from . import contracts as c


PREFIX = "/api"
_NO_STORE = {"Cache-Control": "no-store"}
_CACHE_HEADER = {"Cache-Control": {"schema": {"type": "string", "enum": ["no-store"]}}}
_SQLITE_MAX_LIMIT = 2**63 - 1


def _auth_required() -> OsmosisServiceError:
    return OsmosisServiceError("AUTH_REQUIRED", "A verified Katyusha account is required.")


def _forbidden() -> OsmosisServiceError:
    return OsmosisServiceError("FORBIDDEN", "Osmosis requires loopback access and the verified account.")


def _error_response(exc: OsmosisServiceError) -> JSONResponse:
    headers = dict(_NO_STORE)
    if exc.error_code == "RATE_LIMITED" and isinstance(exc.diagnostics, dict):
        retry_after = parse_retry_after(exc.diagnostics.get("retry_after_seconds"))
        if retry_after is not None:
            headers["Retry-After"] = str(retry_after)
    return JSONResponse(
        status_code=exc.status_code,
        content={"error_code": exc.error_code, "detail": exc.detail, "diagnostics": exc.diagnostics},
        headers=headers,
    )


def _require_local_request(request: Request) -> None:
    try:
        _require_loopback(request)
    except HeuristicsError:
        raise _forbidden() from None
    origin_host = urlsplit(request.headers.get("origin", "")).hostname
    if request.client.host != "testclient" and "testserver" in (
        request.client.host, request.url.hostname, origin_host,
    ):
        raise _forbidden()
    if "account_id" in request.query_params or "x-account-id" in request.headers:
        raise _forbidden()


def _unique_json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def _reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


async def _validate_json_body(request: Request) -> None:
    body = await request.body()
    if not body:
        return
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    try:
        if media_type != "application/json":
            raise ValueError("Expected JSON")
        payload = json.loads(
            body.decode("utf-8"), object_pairs_hook=_unique_json_object, parse_constant=_reject_json_constant,
        )
        if not isinstance(payload, dict):
            raise ValueError("Expected a JSON object")
        json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError):
        raise OsmosisServiceError("INVALID_REQUEST", "Expected UTF-8 JSON with unique object keys.") from None


class OsmosisRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request: Request) -> Response:
            try:
                _require_local_request(request)
                if request.method in {"POST", "PUT"}:
                    await _validate_json_body(request)
                response = await handler(request)
            except RequestValidationError as exc:
                return _error_response(OsmosisServiceError(
                    "INVALID_REQUEST", "The request does not match the Osmosis API contract.",
                    [{"location": error["loc"], "type": error["type"]} for error in exc.errors()],
                ))
            except OsmosisServiceError as exc:
                return _error_response(exc)
            except PermissionError:
                return _error_response(_auth_required())
            response.headers.update(_NO_STORE)
            return response

        return guarded


def get_verified_account(request: Request) -> str | None:
    """Resolve local account context without opening or refreshing a BRAIN session."""
    state = request.app.state
    for name in ("memetic_runtime", "brain_runtime"):
        runtime = getattr(state, name, None)
        if runtime is not None:
            try:
                return _verified_account(runtime)
            except HeuristicsError:
                raise _auth_required() from None

    selected = getattr(state, "osmosis_verified_account", None)
    if selected:
        return selected

    from app.brain import engine

    verified = getattr(state, "osmosis_live_identity", None)
    if verified is not None and verified[0] == _session_epoch():
        return verified[1]
    return engine.cached_user_profile().get("user_id")


def _session_epoch() -> int | None:
    from app.brain import engine
    from app.memetic.identity import epoch

    try:
        return epoch(engine)
    except OSError:
        return None


def get_osmosis_gateway(request: Request) -> OsmosisBrainGateway:
    gateway = getattr(request.app.state, "osmosis_gateway", None)
    return gateway if gateway is not None else AceOsmosisBrainGateway()


def get_osmosis_service(request: Request) -> OsmosisService:
    service = getattr(request.app.state, "osmosis_service", None)
    if service is not None:
        return service
    return OsmosisService(base.SessionLocal, gateway=getattr(request.state, "osmosis_gateway", None))


VerifiedAccount = Annotated[str | None, Depends(get_verified_account)]
Gateway = Annotated[OsmosisBrainGateway, Depends(get_osmosis_gateway)]
Service = Annotated[OsmosisService, Depends(get_osmosis_service)]


def _local_account(account_id: VerifiedAccount) -> str:
    if not account_id:
        raise _auth_required()
    return account_id


def _live_account(request: Request, account_id: VerifiedAccount, gateway: Gateway) -> str:
    session_epoch = _session_epoch() if isinstance(gateway, AceOsmosisBrainGateway) else None
    verified = gateway.verify_account()
    if not verified or (account_id and account_id != verified):
        raise _auth_required()
    if session_epoch is not None:
        # A session replacement during identity verification must not inherit the old account.
        if _session_epoch() != session_epoch:
            raise _auth_required()
        request.app.state.osmosis_live_identity = (session_epoch, verified)
    request.state.osmosis_gateway = gateway
    return verified


LocalAccount = Annotated[str, Depends(_local_account)]
LiveAccount = Annotated[str, Depends(_live_account)]


def _error_docs(status: int) -> dict:
    response = {
        "model": c.ErrorResponse,
        "headers": dict(_CACHE_HEADER),
    }
    if status == 503:
        response["headers"]["Retry-After"] = {"schema": {"type": "integer", "minimum": 0}}
    return response


router = APIRouter(
    prefix="/osmosis", tags=["osmosis"], route_class=OsmosisRoute, default_response_class=JSONResponse,
    responses={
        200: {"headers": _CACHE_HEADER},
        **{status: _error_docs(status) for status in (400, 401, 403, 404, 409, 422, 503)},
    },
)


@router.post("/snapshots/capture", response_model=c.SnapshotResponse)
def capture_snapshot(body: c.SnapshotCaptureRequest, account_id: LiveAccount, gateway: Gateway, service: Service):
    snapshot = service.capture_snapshot(account_id, body.scope_key)
    if gateway.verify_account() != account_id:
        raise _auth_required()
    return snapshot


@router.post("/snapshots/import", response_model=c.SnapshotResponse)
def import_snapshot(body: c.SnapshotImportRequest, account_id: LocalAccount, service: Service):
    if body.account_id != account_id:
        raise _forbidden()
    return service.import_snapshot(account_id, body.model_dump(mode="json"))


@router.get("/snapshots", response_model=c.SnapshotListResponse)
def list_snapshots(filters: Annotated[c.SnapshotFilters, Query()], account_id: LocalAccount, service: Service):
    return {"items": service.list_snapshots(account_id, **filters.model_dump(), limit=_SQLITE_MAX_LIMIT)}


@router.get("/snapshots/{snapshot_id}", response_model=c.SnapshotResponse)
def get_snapshot(snapshot_id: c.EntityId, account_id: LocalAccount, service: Service):
    return service.get_snapshot(account_id, snapshot_id)


@router.get("/policies", response_model=c.PolicyResponse)
def get_policies(filters: Annotated[c.PolicyFilters, Query()], account_id: LocalAccount, service: Service):
    return service.get_policies(account_id, filters.scope_key, include_inactive=True)


@router.put("/policies", response_model=c.PolicyResponse)
def upsert_policies(body: c.PolicyUpsertRequest, account_id: LocalAccount, service: Service):
    return service.upsert_policies(account_id, body.scope_key, [entry.model_dump() for entry in body.entries])


@router.post("/plans/preview", response_model=c.PlanResponse)
def preview_plan(body: c.PlanPreviewRequest, account_id: LocalAccount, service: Service):
    snapshot = service.get_snapshot(account_id, body.snapshot_id)
    if snapshot["scope_key"] != body.scope_key:
        raise OsmosisServiceError("NOT_FOUND", "Osmosis record was not found in the selected scope.")
    if body.action == "CLEAR":
        return service.preview_clear_plan(account_id, body.snapshot_id, body.config)
    return service.preview_apply_plan(account_id, body.snapshot_id, body.method, body.config)


@router.get("/plans/{plan_id}", response_model=c.PlanResponse)
def get_plan(plan_id: c.EntityId, account_id: LocalAccount, service: Service):
    return service.get_plan(account_id, plan_id)


@router.post("/plans/{plan_id}/confirm", response_model=c.JobResponse)
def confirm_plan(plan_id: c.EntityId, body: c.ConfirmRequest, account_id: LiveAccount, gateway: Gateway, service: Service):
    return service.confirm_and_execute_plan(account_id, plan_id, **body.model_dump(), gateway=gateway)


@router.get("/jobs", response_model=c.JobListResponse)
def list_jobs(filters: Annotated[c.JobFilters, Query()], account_id: LocalAccount, service: Service):
    return {"items": service.list_jobs(account_id, **filters.model_dump())}


@router.get("/jobs/{job_id}", response_model=c.JobResponse)
def get_job(job_id: c.EntityId, account_id: LocalAccount, service: Service):
    return service.get_job(account_id, job_id)


@router.post("/jobs/{job_id}/reconcile", response_model=c.JobResponse)
def reconcile_job(
    job_id: c.EntityId, account_id: LiveAccount, gateway: Gateway, service: Service,
    body: c.ReconcileRequest | None = None,
):
    return service.reconcile_job(account_id, job_id, gateway=gateway, assume_settled=bool(body and body.assume_settled))


@router.post("/jobs/{job_id}/release-lock", response_model=c.ReleaseLockResponse)
def release_job_lock(job_id: c.EntityId, account_id: LocalAccount, service: Service, body: c.EmptyRequest | None = None):
    return service.release_job_lock(account_id, job_id)


@router.post("/jobs/{job_id}/resume/preview", response_model=c.PlanResponse)
def preview_resume(job_id: c.EntityId, account_id: LocalAccount, service: Service, body: c.EmptyRequest | None = None):
    return service.preview_resume_plan(account_id, job_id)


@router.post("/jobs/{job_id}/rollback/preview", response_model=c.PlanResponse)
def preview_rollback(job_id: c.EntityId, account_id: LocalAccount, service: Service, body: c.EmptyRequest | None = None):
    return service.preview_rollback_plan(account_id, job_id)


@router.get("/history", response_model=c.HistoryResponse)
def list_history(filters: Annotated[c.HistoryQuery, Query()], account_id: LocalAccount, service: Service):
    return service.list_history(account_id, **filters.model_dump())


@router.get(
    "/history/export", response_class=Response,
    responses={200: {
        "model": c.HistoryExportResponse,
        "content": {"text/csv": {"schema": {"type": "string", "format": "binary"}}},
        "headers": {
            "Content-Disposition": {"schema": {"type": "string"}},
            **_CACHE_HEADER,
        },
    }},
)
def export_history(filters: Annotated[c.HistoryExportQuery, Query()], account_id: LocalAccount, service: Service):
    result = service.export_history(account_id, **filters.model_dump())
    return Response(
        content=result["content_bytes"], media_type=result["media_type"],
        headers={"Content-Disposition": f'attachment; filename="{result["filename"]}"'},
    )
