"""Loopback HTTP routes for the Rescue Combo Tuner."""

import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException

from app.experiment_core.errors import ACEError
from app.modules.quality_guards import _scope_key, require_local_request
from app.modules.submission_hub import _validate_payload
from app.quality_guards.service import QualityGuardsError, _safe_text
from app.rescue_tuner import RescueTunerError, RescueTunerService
from app.submission_hub.service import parse_strict_json

from . import contracts as c

PREFIX = ""
API_PATH = "/api/rescue-tuner"
NO_STORE = {"Cache-Control": "no-store"}
_CACHE_DOC = {"Cache-Control": {"schema": {"type": "string", "enum": ["no-store"]}}}
_LOG = logging.getLogger(__name__)


def _identity_selector(key: str) -> bool:
    normalized = "".join(char for char in key.casefold() if char.isalnum())
    additional = {"session", "sessiontoken", "userid", "user", "scopeaccount", "scopeactor", "scopeowner"}
    return _scope_key(normalized) or normalized in additional or normalized.removeprefix("x") in additional


def _reject_scope(value: object) -> None:
    if isinstance(value, dict):
        if any(_identity_selector(key) for key in value):
            raise RescueTunerError("INVALID_INPUT", "The server selects account, actor and session scope.")
        for item in value.values():
            _reject_scope(item)
    elif isinstance(value, list):
        for item in value:
            _reject_scope(item)


async def _strict_body(request: Request) -> None:
    body = await request.body()
    if not body:
        return
    try:
        types = request.headers.getlist("content-type")
        if len(types) != 1 or types[0].split(";", 1)[0].strip().lower() != c.JSON_MEDIA_TYPE:
            raise ValueError
        payload = parse_strict_json(body)
        if not isinstance(payload, dict):
            raise ValueError
        _validate_payload(payload, allow_account=True)
    except (ValueError, RecursionError, ArithmeticError):
        raise RescueTunerError("INVALID_INPUT", "Expected a UTF-8 JSON object with unique keys and finite numbers.") from None
    _reject_scope(payload)
    request.state.rescue_tuner_has_body = True


def _error(exc: RescueTunerError, headers=None) -> JSONResponse:
    envelope = c.RescueTunerErrorResponse.model_validate({
        "error": {"code": exc.code, "message": _safe_text(exc.message), "details": exc.details},
    })
    return JSONResponse(envelope.model_dump(mode="json", exclude_unset=True), status_code=exc.status_code,
                        headers={**(headers or {}), **NO_STORE})


def _route_error(status: int, headers=None) -> JSONResponse:
    status = 400 if status == 422 else status
    code, message = {
        400: ("INVALID_INPUT", "The request does not match the Rescue Tuner API contract."),
        401: ("AUTH_REQUIRED", "A verified local account and region are required."),
        403: ("INVALID_INPUT", "Rescue Tuner requires loopback access."),
        404: ("NOT_FOUND", "The requested record or route was not found."),
        405: ("INVALID_INPUT", "The method is unavailable for this route."),
        500: ("INTERNAL_ERROR", "Rescue Tuner could not complete the request."),
    }.get(status, ("INTERNAL_ERROR", "Rescue Tuner could not complete the request."))
    return _error(RescueTunerError(code, message, status_code=500 if code == "INTERNAL_ERROR" else status), headers)


def _unmatched(request: Request, response: Response) -> Response:
    if request.method == "OPTIONS" and 200 <= response.status_code < 300:
        return response  # CORS preflight was handled by the app.
    headers = {key: value for key, value in response.headers.items()
               if key.startswith("access-control-") or key == "vary"}
    if response.status_code >= 400 and response.status_code not in {404, 405}:
        return _route_error(response.status_code, headers)
    # The SPA fallback can otherwise turn a wrong method into a successful page.
    methods = {method for route in router.routes if route.path_regex.fullmatch(request.scope["path"])
               for method in route.methods}
    if methods and request.method not in methods:
        headers["Allow"] = response.headers.get("Allow") or ", ".join(sorted(methods))
        return _route_error(405, headers)
    return _route_error(404, headers)


async def handle_prefix_request(request: Request, call_next) -> Response:
    try:
        require_local_request(request)
        if any(_identity_selector(key) for key in (*request.query_params, *request.headers)):
            raise RescueTunerError("INVALID_INPUT", "The server selects account, actor and session scope.")
        await _strict_body(request)
        response = await call_next(request)
        if not getattr(request.state, "rescue_tuner_routed", False):
            response = _unmatched(request, response)
    except QualityGuardsError as exc:
        response = _route_error(exc.status_code)
    except RescueTunerError as exc:
        response = _error(exc)
    except Exception as exc:
        _LOG.error("Rescue Tuner request failed (%s).", type(exc).__name__)
        response = _route_error(500)
    response.headers.update(NO_STORE)
    return response


class RescueTunerRoute(APIRoute):
    def __init__(self, *args, **kwargs):
        kwargs["response_model_exclude_unset"] = True
        super().__init__(*args, **kwargs)

    def get_route_handler(self):
        handler = super().get_route_handler()
        has_query = bool(self.dependant.query_params)
        has_body = self.body_field is not None

        async def guarded(request: Request) -> Response:
            request.state.rescue_tuner_routed = True
            if (not has_query and request.query_params) or (
                not has_body and getattr(request.state, "rescue_tuner_has_body", False)
            ):
                return _route_error(400)
            try:
                return await handler(request)
            except RequestValidationError as exc:
                issues = [{"location": list(issue["loc"][:1]), "type": issue["type"]} for issue in exc.errors()]
                return _error(RescueTunerError(
                    "INVALID_INPUT", "The request does not match the Rescue Tuner API contract.", {"issues": issues},
                ))
            except RescueTunerError as exc:
                return _error(exc)
            except PermissionError:
                return _route_error(401)
            except HTTPException as exc:
                return _route_error(exc.status_code, exc.headers)
            except ACEError as exc:
                return _route_error(exc.status_code)

        return guarded


def get_rescue_tuner_service() -> RescueTunerService:
    return RescueTunerService()


Service = Annotated[RescueTunerService, Depends(get_rescue_tuner_service)]
router = APIRouter(
    prefix=API_PATH, tags=["rescue-tuner"], route_class=RescueTunerRoute,
    default_response_class=JSONResponse, redirect_slashes=False,
    responses={
        200: {"headers": _CACHE_DOC},
        405: {"model": c.RescueTunerErrorResponse, "headers": {**_CACHE_DOC, "Allow": {"schema": {"type": "string"}}}},
        **{status: {"model": c.RescueTunerErrorResponse, "headers": _CACHE_DOC}
           for status in (400, 401, 403, 404, 409, 500, "default")},
    },
)


def _write_docs(model, status):
    return {200: {"model": model, "headers": _CACHE_DOC, "description": "Saved response for a replay."},
            status: {"headers": _CACHE_DOC}}


def _read(service, operation, query, *path):
    account, _ = service.resolve_verified_account()
    filters = query.model_dump(mode="json", exclude={"region"}, exclude_none=True)
    return operation(account, query.region, *map(str, path), **filters)


def _write(service, operation, response, body, *path, **options):
    account, actor = service.resolve_verified_account()
    intent = body.model_dump(mode="json", by_alias=True, exclude={"region"}, exclude_unset=True)
    result, replayed = operation(account, body.region, *map(str, path), actor_id=actor,
                                 include_replay=True, **intent, **options)
    if replayed:
        response.status_code = 200
    return result


@router.get("/policy", response_model=c.Policy)
def get_policy(query: Annotated[c.RegionQuery, Query()], service: Service):
    return _read(service, service.get_policy, query)


@router.patch("/policy", response_model=c.Policy)
def patch_policy(body: c.PatchPolicy, response: Response, service: Service):
    return _write(service, service.patch_policy, response, body)


@router.post("/clinic/{kind}/scan", status_code=201, response_model=c.ClinicScan, responses=_write_docs(c.ClinicScan, 201))
def run_clinic_scan(kind: c.ClinicKind, body: c.FieldGapScan, response: Response, service: Service):
    if kind != "field-gap" and "include_low_usage" in body.model_fields_set:
        raise RescueTunerError("INVALID_INPUT", "Only field-gap scans accept include_low_usage.")
    return _write(service, service.run_clinic_scan, response, body, kind)


@router.get("/clinic/{kind}/scans", response_model=c.ResourcePage[c.ClinicSummary])
def list_clinic_scans(kind: c.ClinicKind, query: Annotated[c.ClinicQuery, Query()], service: Service):
    return _read(service, service.list_clinic_scans, query, kind)


@router.get("/clinic/{kind}/scans/{id}", response_model=c.ClinicScan)
def get_clinic_scan(kind: c.ClinicKind, id: UUID, query: Annotated[c.RegionQuery, Query()], service: Service):
    return _read(service, service.get_clinic_scan, query, kind, id)


@router.post("/combo/plans", status_code=201, response_model=c.ComboPlan, responses=_write_docs(c.ComboPlan, 201))
def create_combo_plan(body: Annotated[c.ComboPlanRequest, Body()], response: Response, service: Service):
    return _write(service, service.create_combo_plan, response, body)


@router.get("/combo/plans", response_model=c.ResourcePage[c.ComboSummary])
def list_combo_plans(query: Annotated[c.ComboQuery, Query()], service: Service):
    return _read(service, service.list_combo_plans, query)


@router.get("/combo/plans/{id}", response_model=c.ComboPlan)
def get_combo_plan(id: UUID, query: Annotated[c.RegionQuery, Query()], service: Service):
    return _read(service, service.get_combo_plan, query, id)


@router.post("/settings-tuner/preview", status_code=201, response_model=c.SettingsPreview,
             responses=_write_docs(c.SettingsPreview, 201))
def preview_settings_study(body: c.SettingsPreviewRequest | c.RefreshStudy, response: Response, service: Service):
    return _write(service, service.preview_settings_study, response, body)


@router.post("/settings-tuner/studies", status_code=201, response_model=c.SettingsStudy,
             responses=_write_docs(c.SettingsStudy, 201))
def create_settings_study(body: c.CreateStudy, response: Response, service: Service):
    return _write(service, service.create_settings_study, response, body)


@router.get("/settings-tuner/studies", response_model=c.ResourcePage[c.SettingsStudySummary])
def list_settings_studies(query: Annotated[c.StudyQuery, Query()], service: Service):
    return _read(service, service.list_settings_studies, query)


@router.get("/settings-tuner/studies/{id}", response_model=c.SettingsStudy)
def get_settings_study(id: UUID, query: Annotated[c.RegionQuery, Query()], service: Service):
    return _read(service, service.get_settings_study, query, id)


@router.post("/settings-tuner/studies/{id}/confirm", response_model=c.SettingsStudy)
def confirm_settings_study(id: UUID, body: c.ConfirmStudy, response: Response, service: Service):
    return _write(service, service.confirm_settings_study, response, body, id)


@router.post("/settings-tuner/studies/{id}/run-step", status_code=202, response_model=c.StepReceipt,
             responses=_write_docs(c.StepReceipt, 202))
def run_settings_step(id: UUID, body: c.RunStep, response: Response, service: Service):
    return _write(service, service.run_settings_step, response, body, id)


@router.post("/settings-tuner/studies/{id}/retry-failed", status_code=202, response_model=c.StepReceipt,
             responses=_write_docs(c.StepReceipt, 202))
def retry_settings_trial(id: UUID, body: c.RetryTrial, response: Response, service: Service):
    return _write(service, service.retry_settings_trial, response, body, id)


@router.post("/settings-tuner/studies/{id}/close", response_model=c.SettingsStudy)
def close_settings_study(id: UUID, body: c.CloseStudy, response: Response, service: Service):
    return _write(service, service.close_settings_study, response, body, id)


@router.post("/robustness/params", status_code=201, response_model=c.RobustnessPreview,
             responses=_write_docs(c.RobustnessPreview, 201))
def preview_robustness_params(body: c.RobustnessPreviewRequest | c.RefreshAudit, response: Response, service: Service):
    return _write(service, service.preview_robustness_params, response, body)


@router.post("/robustness/audits", status_code=201, response_model=c.RobustnessAudit,
             responses=_write_docs(c.RobustnessAudit, 201))
def create_robustness_audit(body: c.CreateAudit, response: Response, service: Service):
    return _write(service, service.create_robustness_audit, response, body)


@router.get("/robustness/audits", response_model=c.ResourcePage[c.AuditSummary])
def list_robustness_audits(query: Annotated[c.AuditQuery, Query()], service: Service):
    return _read(service, service.list_robustness_audits, query)


@router.get("/robustness/audits/{id}", response_model=c.RobustnessAudit)
def get_robustness_audit(id: UUID, query: Annotated[c.RegionQuery, Query()], service: Service):
    return _read(service, service.get_robustness_audit, query, id)


@router.post("/robustness/audits/{id}/confirm", response_model=c.RobustnessAudit)
def confirm_robustness_audit(id: UUID, body: c.Confirm, response: Response, service: Service):
    return _write(service, service.confirm_robustness_audit, response, body, id)


@router.post("/robustness/audits/{id}/run-step", status_code=202, response_model=c.StepReceipt,
             responses=_write_docs(c.StepReceipt, 202))
def run_robustness_step(id: UUID, body: c.RunStep | c.RetryAuditStep, response: Response, service: Service):
    return _write(service, service.run_robustness_step, response, body, id)


@router.post("/robustness/audits/{id}/close", response_model=c.RobustnessAudit)
def close_robustness_audit(id: UUID, body: c.CloseAudit, response: Response, service: Service):
    return _write(service, service.close_robustness_audit, response, body, id)


@router.post("/handoffs", status_code=201, response_model=c.HistoryEvent, responses=_write_docs(c.HistoryEvent, 201))
def record_handoff(body: c.Handoff, response: Response, service: Service):
    return _write(service, service.record_handoff, response, body)


def _history_query(query):
    return query.model_dump(mode="json", by_alias=True, include={"event_type", "status", "start", "end"}, exclude_none=True)


@router.get("/history", response_model=c.HistoryPage)
def list_history(query: Annotated[c.HistoryQuery, Query()], service: Service):
    account, _ = service.resolve_verified_account()
    return service.list_history(account, query.region, filters=_history_query(query), limit=query.limit, cursor=query.cursor)


@router.get("/history/{event_id}", response_model=c.HistoryEvent)
def get_history_event(event_id: UUID, query: Annotated[c.RegionQuery, Query()], service: Service):
    return _read(service, service.get_history_event, query, event_id)


@router.post("/history/{event_id}/corrections", status_code=201, response_model=c.HistoryEvent,
             responses=_write_docs(c.HistoryEvent, 201))
def create_history_correction(event_id: UUID, body: c.Correction, response: Response, service: Service):
    return _write(service, service.create_audit_correction, response, body, event_id)


@router.get("/exports/history", response_model=c.HistoryExport, responses={200: {
    "headers": {**_CACHE_DOC, "Content-Disposition": {"schema": {"type": "string"}}},
    "content": {c.CSV_MEDIA_TYPE: {"schema": {"type": "string", "format": "binary"}}},
}})
def export_history(query: Annotated[c.HistoryExportQuery, Query()], service: Service):
    account, _ = service.resolve_verified_account()
    export = service.export_history(account, query.region, format=query.format,
                                    filters=_history_query(query), watermark=query.watermark)
    return Response(export["content_bytes"], media_type=export["media_type"], headers=export["headers"])
