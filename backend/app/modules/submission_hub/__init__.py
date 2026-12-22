"""Loopback-only Submission Hub API."""

import re
from decimal import Decimal
from math import isfinite
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from app.core.config import get_settings
from app.core.module import LoadedModule
from app.submission_hub.service import (
    AceSubmissionHubGateway, SubmissionHubError, SubmissionHubService, parse_strict_json,
    sanitize_evidence,
)

from . import contracts as c

PREFIX = ""
API_PATH = "/api/submission-hub"
NO_STORE = {"Cache-Control": "no-store"}
_CACHE_DOC = {"Cache-Control": {"schema": {"type": "string", "enum": ["no-store"]}}}
_RETRY_DOC = {"Retry-After": {"schema": {"type": "integer", "minimum": 0}}}
_LOCAL_HOST = re.compile(r"(localhost|127\.0\.0\.1|\[::1\]|testserver)(?::([0-9]{1,5}))?", re.I)
_LOCAL_PEERS = {"localhost", "127.0.0.1", "::1", "testclient"}
_ERROR_ALIASES = {
    "BATCH_SCOPE_LOCKED": ("SCOPE_LOCKED", 409),
    "CONFIRMATION_CONFLICT": ("HASH_MISMATCH", 409),
    **{code: ("BATCH_BLOCKED", 409) for code in (
        "NATIVE_CORRELATION_GATE_FAILED", "TRACK_INELIGIBLE", "PP_BUDGET_NOT_MET",
        "PP_ELIGIBILITY_UNVERIFIED", "PURE_PP_DESCRIPTION_REQUIRED", "ATOM_LIVE_RULES_UNVERIFIED",
    )},
}


def error_response(exc: SubmissionHubError) -> JSONResponse:
    code, status = _ERROR_ALIASES.get(exc.code, (exc.code, exc.status_code))
    details = sanitize_evidence(exc.details)
    if code == "POOL_CHANGED" and "batch" in details:
        details["batch"] = c.ReviewBatchResponse.model_validate(details["batch"]).model_dump(mode="json")
    headers = dict(NO_STORE)
    if exc.retry_after is not None:
        headers["Retry-After"] = str(exc.retry_after)
    return JSONResponse(
        status_code=status,
        content=jsonable_encoder({"error": {"code": code, "message": exc.message, "details": details}}),
        headers=headers,
    )


def _invalid(message: str) -> SubmissionHubError:
    return SubmissionHubError("INVALID_INPUT", message)


def _not_found() -> SubmissionHubError:
    return SubmissionHubError("NOT_FOUND", "Submission Hub record or route was not found.")


def require_local_request(request: Request) -> None:
    hosts = request.headers.getlist("host")
    origins = request.headers.getlist("origin")
    peer = request.client.host if request.client else None
    host = _LOCAL_HOST.fullmatch(hosts[0]) if len(hosts) == 1 else None
    dev_origin = get_settings().frontend_dev_origin
    valid_origins = {f"{request.url.scheme}://{hosts[0]}", dev_origin} if host else set()
    if (
        peer not in _LOCAL_PEERS or host is None
        or (host[1].lower() == "testserver" and peer != "testclient")
        or (host[2] is not None and not 0 < int(host[2]) <= 65535)
        or (origins and (len(origins) != 1 or origins[0] not in valid_origins))
    ):
        raise SubmissionHubError("INVALID_INPUT", "Submission Hub requires loopback access.", status_code=403)
    if "account_id" in request.query_params or any(
        key in request.headers for key in ("account_id", "account-id", "x-account-id", "x-account_id")
    ):
        raise _invalid("Account scope is selected by the server.")


def _validate_payload(value: object, *, allow_account: bool) -> None:
    if isinstance(value, dict):
        if "account_id" in value and not allow_account:
            raise _invalid("Account scope is selected by the server.")
        for key, item in value.items():
            key.encode("utf-8")
            _validate_payload(item, allow_account=allow_account)
    elif isinstance(value, list):
        for item in value:
            _validate_payload(item, allow_account=allow_account)
    elif isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, Decimal):
        if not isfinite(value) or value and value.adjusted() < -324:
            raise ValueError("JSON number is outside the supported range.")


async def _strict_body(request: Request) -> None:
    raw = await request.body()
    if not raw:
        return
    try:
        media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            raise ValueError
        payload = parse_strict_json(raw)
        if not isinstance(payload, dict):
            raise ValueError
        _validate_payload(payload, allow_account=request.url.path.endswith("/import"))
        request.state.submission_hub_payload = payload
    except (ValueError, RecursionError, ArithmeticError):
        raise _invalid("Expected a UTF-8 JSON object with unique keys and finite numbers.") from None


class SubmissionHubRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request: Request) -> Response:
            request.state.submission_hub_routed = True
            try:
                require_local_request(request)
                await _strict_body(request)
                response = await handler(request)
            except RequestValidationError as exc:
                errors = exc.errors()
                if any(error["loc"][0] == "path" for error in errors):
                    return error_response(_not_found())
                return error_response(SubmissionHubError(
                    "INVALID_INPUT", "The request does not match the Submission Hub API contract.",
                    {"issues": [{"location": error["loc"], "type": error["type"]} for error in errors]},
                ))
            except SubmissionHubError as exc:
                return error_response(exc)
            except PermissionError:
                return error_response(SubmissionHubError("AUTH_REQUIRED", "A verified Katyusha account is required."))
            response.headers.update(NO_STORE)
            return response

        return guarded


def _local_identity() -> tuple[str, str] | None:
    from app.brain import engine
    from app.memetic.identity import windows_sid

    account = engine.cached_user_profile().get("user_id")
    if isinstance(account, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", account):
        return account, windows_sid()
    return None


def get_submission_hub_service() -> SubmissionHubService:
    return SubmissionHubService(gateway=AceSubmissionHubGateway(account_provider=_local_identity))


Service = Annotated[SubmissionHubService, Depends(get_submission_hub_service)]


def get_submission_hub_identity(service: Service) -> tuple[str, str]:
    return service.resolve_verified_account()


Identity = Annotated[tuple[str, str], Depends(get_submission_hub_identity)]


def _error_docs() -> dict:
    return {
        code: {"model": c.SubmissionErrorResponse, "headers": {**_CACHE_DOC, **_RETRY_DOC}}
        for code in (400, 401, 403, 404, 409, 422, 429, 500, 503)
    }


router = APIRouter(
    prefix=API_PATH, tags=["submission-hub"], route_class=SubmissionHubRoute,
    default_response_class=JSONResponse,
    responses={200: {"headers": _CACHE_DOC}, **_error_docs()},
)
MODULE = LoadedModule("submission_hub", router, PREFIX, None)
def _created_docs(model) -> dict:
    return {201: {"model": model, "headers": _CACHE_DOC}}


_ACCEPTED = {202: {"model": c.ReviewBatchResponse, "headers": {**_CACHE_DOC, **_RETRY_DOC}}}


def _created(response: Response, result: dict, *, existing: bool) -> dict:
    response.status_code = 200 if existing else 201
    return result


@router.post("/os-pool/capture", response_model=c.OsSnapshotDetail, responses=_created_docs(c.OsSnapshotDetail))
def capture_os_pool(body: c.OsCaptureRequest, response: Response, identity: Identity, service: Service):
    account, actor = identity
    result = service.capture_os_pool(account, body.region, actor, body.ttl_hours)
    return _created(response, result, existing=result["reused"])


@router.post("/os-pool/import", response_model=c.OsSnapshotDetail, responses=_created_docs(c.OsSnapshotDetail))
def import_os_pool(body: c.OsImportRequest, request: Request, response: Response, identity: Identity, service: Service):
    account, actor = identity
    result = service.import_os_pool(account, request.state.submission_hub_payload, actor)
    return _created(response, result, existing=result["reused"])


@router.get("/os-pools", response_model=c.OsSnapshotList)
@router.get("/os-pool/snapshots", response_model=c.OsSnapshotList)
def list_os_pools(filters: Annotated[c.OsPoolFilters, Query()], identity: Identity, service: Service):
    return {"items": service.list_os_pools(identity[0], **filters.model_dump())}


@router.get("/os-pool/snapshots/{snapshot_id}", response_model=c.OsSnapshotDetail)
def get_os_pool(snapshot_id: c.UUID, identity: Identity, service: Service):
    return service.get_os_pool(identity[0], str(snapshot_id))


@router.post("/os-pool/local-corr", response_model=c.LocalCorrResponse)
def compute_local_corr(body: c.LocalCorrRequest, identity: Identity, service: Service):
    account = identity[0]
    snapshot = service.get_os_pool(account, str(body.snapshot_id))
    return service.compute_local_corr(account, snapshot["region"], body.alpha_id, str(body.snapshot_id))


@router.post("/classifications/evaluate", response_model=c.SubmissionClassificationResponse, responses=_created_docs(c.SubmissionClassificationResponse))
def evaluate_classification(
    body: c.ClassificationEvaluateRequest, response: Response, identity: Identity, service: Service,
):
    account, actor = identity
    result = service.evaluate_saved_alpha(
        account, body.alpha_id, snapshot_id=str(body.snapshot_id) if body.snapshot_id else None,
        idea_rationale=body.idea_rationale, actor_id=actor,
    )
    return _created(response, result, existing=result["reused"])


@router.post("/classifications/classify", response_model=c.SubmissionClassificationResponse, responses=_created_docs(c.SubmissionClassificationResponse))
def classify_live(body: c.ClassificationEvaluateRequest, response: Response, identity: Identity, service: Service):
    account, actor = identity
    result, = service.classify_alphas(
        account, body.alpha_id, snapshot_id=str(body.snapshot_id) if body.snapshot_id else None,
        idea_rationale=body.idea_rationale, actor_id=actor,
    )
    return _created(response, result, existing=result["reused"])


@router.get("/classifications", response_model=c.SubmissionClassificationList)
def list_classifications(filters: Annotated[c.ClassificationFilters, Query()], identity: Identity, service: Service):
    return {"items": service.list_classifications(identity[0], **filters.model_dump())}


@router.get("/classifications/{classification_id}", response_model=c.SubmissionClassificationResponse)
def get_classification(classification_id: c.UUID, identity: Identity, service: Service):
    return service.get_classification(identity[0], str(classification_id))


@router.get("/staging", response_model=c.StagingListResponse)
def list_staging(filters: Annotated[c.StagingFilters, Query()], identity: Identity, service: Service):
    return {"items": service.list_staging(identity[0], **filters.model_dump())}


@router.post("/staging", response_model=c.StagingItemResponse, responses=_created_docs(c.StagingItemResponse))
def add_staging_item(body: c.StagingAddRequest, response: Response, identity: Identity, service: Service):
    account, actor = identity
    result = service.add_staging_item(account, **body.model_dump(mode="json"), actor_id=actor)
    return _created(response, result, existing=result["revision"] > 1)


@router.post("/staging/reorder", response_model=c.StagingListResponse)
def reorder_staging(body: c.StagingReorderRequest, identity: Identity, service: Service):
    account, actor = identity
    return {"items": service.reorder_staging_items(
        account, body.model_dump(mode="json", exclude_none=True)["items"], actor_id=actor,
    )}


@router.get("/staging/{item_id}", response_model=c.StagingItemResponse)
def get_staging_item(item_id: c.UUID, identity: Identity, service: Service):
    return service.get_staging_item(identity[0], str(item_id))


@router.patch("/staging/{item_id}", response_model=c.StagingItemResponse)
def update_staging_item(item_id: c.UUID, body: c.StagingUpdateRequest, identity: Identity, service: Service):
    account, actor = identity
    return service.update_staging_item(account, str(item_id), **body.model_dump(mode="json"), actor_id=actor)


@router.post("/staging/{item_id}/remove", response_model=c.StagingItemResponse)
def remove_staging_item(item_id: c.UUID, body: c.StagingRemoveRequest, identity: Identity, service: Service):
    account, actor = identity
    return service.remove_staging_item(account, str(item_id), **body.model_dump(), actor_id=actor)


@router.get("/pyramids", response_model=c.PyramidMatrixResponse)
def list_pyramids(filters: Annotated[c.RegionFilters, Query()], identity: Identity, service: Service):
    return service.list_pyramids(identity[0], region=filters.region)


@router.post("/review/preview", response_model=c.ReviewBatchResponse, status_code=201, responses={201: {"headers": _CACHE_DOC}})
def create_review_preview(body: c.ReviewPreviewRequest, identity: Identity, service: Service):
    account, actor = identity
    return service.create_review_preview(account, **body.model_dump(), actor_id=actor)


@router.get("/review", response_model=c.ReviewBatchList)
def list_review_batches(filters: Annotated[c.ReviewFilters, Query()], identity: Identity, service: Service):
    return {"items": service.list_review_batches(identity[0], **filters.model_dump())}


@router.get("/review/{batch_id}", response_model=c.ReviewBatchResponse)
def get_review_batch(batch_id: c.UUID, identity: Identity, service: Service):
    return service.get_review_batch(identity[0], str(batch_id))


def _forward_stop_retry(response: Response, batch: dict) -> None:
    retry = (batch.get("stop_reason") or {}).get("retry_after")
    if retry is not None:
        response.headers["Retry-After"] = str(retry)


@router.post(
    "/review/{batch_id}/confirm", response_model=c.ReviewBatchResponse,
    responses={200: {"headers": {**_CACHE_DOC, **_RETRY_DOC}}, **_ACCEPTED},
)
def confirm_review_batch(
    batch_id: c.UUID, body: c.ReviewConfirmRequest, response: Response, identity: Identity, service: Service,
):
    account, actor = identity
    batch = service.confirm_review_batch(
        account, str(batch_id), expected_pool_hash=body.pool_hash, expected_batch_hash=body.batch_hash,
        confirmation_id=body.confirmation_id, actor_id=actor,
    )
    stop = batch.get("stop_reason") or {}
    if batch["status"] == "BLOCKED" and stop.get("code") == "POOL_CHANGED":
        raise SubmissionHubError(
            "POOL_CHANGED", stop["message"], {"batch": batch, "diff": batch["diff"]}, status_code=409,
        )
    response.status_code = 202 if batch["status"] in {"QUEUED", "RUNNING", "VERIFYING"} else 200
    _forward_stop_retry(response, batch)
    return batch


@router.post(
    "/review/{batch_id}/reconcile", response_model=c.ReviewBatchResponse,
    responses={200: {"headers": {**_CACHE_DOC, **_RETRY_DOC}}},
)
def reconcile_review_batch(
    batch_id: c.UUID, response: Response, identity: Identity, service: Service,
    body: c.ReviewReconcileRequest | None = None,
):
    account, actor = identity
    batch = service.reconcile_review_batch(account, str(batch_id), actor_id=actor)
    _forward_stop_retry(response, batch)
    return batch


@router.post("/genius/snapshots/capture", response_model=c.GeniusSnapshotDetail, responses=_created_docs(c.GeniusSnapshotDetail))
def capture_genius(body: c.GeniusCaptureRequest, response: Response, identity: Identity, service: Service):
    account, actor = identity
    result = service.capture_genius_snapshot(account, body.quarter_date, actor)
    return _created(response, result, existing=result["reused"])


@router.post("/genius/snapshots/import", response_model=c.GeniusSnapshotDetail, responses=_created_docs(c.GeniusSnapshotDetail))
def import_genius(body: c.GeniusImportRequest, request: Request, response: Response, identity: Identity, service: Service):
    account, actor = identity
    result = service.import_genius_snapshot(account, request.state.submission_hub_payload, actor)
    return _created(response, result, existing=result["reused"])


@router.get("/genius/snapshots", response_model=c.GeniusSnapshotList)
def list_genius(filters: Annotated[c.GeniusFilters, Query()], identity: Identity, service: Service):
    return {"items": service.list_genius_snapshots(identity[0], quarter_date=filters.quarter_date)}


@router.get("/genius/snapshots/{snapshot_id}", response_model=c.GeniusSnapshotDetail)
def get_genius(snapshot_id: c.UUID, identity: Identity, service: Service):
    return service.get_genius_snapshot(identity[0], str(snapshot_id))


@router.post("/genius/snapshots/{snapshot_id}/what-if", response_model=c.GeniusWhatIfResponse)
def genius_what_if(
    snapshot_id: c.UUID, body: c.GeniusWhatIfRequest, request: Request, identity: Identity, service: Service,
):
    payload = request.state.submission_hub_payload
    return service.run_genius_what_if(
        identity[0], str(snapshot_id), body.tier, payload["changes"], gain_bounds=payload.get("gain_bounds"),
    )


@router.get("/history", response_model=c.SubmissionHistoryPage)
def list_history(filters: Annotated[c.HistoryQuery, Query()], identity: Identity, service: Service):
    return service.list_history(
        identity[0], filters.model_dump(by_alias=True, exclude={"cursor", "limit"}, exclude_none=True),
        limit=filters.limit, cursor=filters.cursor,
    )


@router.get("/history/{event_id}", response_model=c.SubmissionHistoryEvent)
def get_history_event(event_id: c.UUID, identity: Identity, service: Service):
    return service.get_history_event(identity[0], str(event_id))


@router.get(
    "/exports/{view}", response_class=Response,
    responses={200: {
        "model": c.SubmissionExportResponse,
        "content": {"text/csv": {"schema": {"type": "string", "format": "binary"}}},
        "headers": {"Content-Disposition": {"schema": {"type": "string"}}, **_CACHE_DOC},
    }},
)
def export_view(view: c.ExportView, query: Annotated[c.ExportQuery, Query()], identity: Identity, service: Service):
    result = service.export_data(
        identity[0], view, query.format,
        query.model_dump(by_alias=True, exclude={"format", "watermark"}, exclude_none=True),
        watermark=query.watermark,
    )
    return Response(content=result["content_bytes"], media_type=result["media_type"], headers=result["headers"])
