"""Loopback REST and stateless MCP routes for the Ops Center."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPBearer
from starlette.exceptions import HTTPException

from app.core.config import get_settings
from app.ops_center import MCPServer, OpsCenterError, OpsCenterService, handle_http_rpc, list_tools
from app.ops_center.mcp_server import guard_http, load_callers, reject_scope, scope_selector
from app.modules.submission_hub import _validate_payload
from app.quality_guards.service import _safe_text
from app.submission_hub.service import parse_strict_json

from . import contracts as c
from .campaign_routes import attach as attach_campaign_routes

PREFIX = ""
API_PATH = "/api/ops-center"
_RPC_PATH = API_PATH + "/mcp/rpc"
_LOG = logging.getLogger(__name__)
_QUERY_SELECTORS = {("region",), ("scope_key",), ("view",)}
_REST_HEADERS = {"accept", "content-type", "x-trace-id"}
_MCP_HEADERS = {"accept", "authorization", "content-type", "mcp-protocol-version"}
_HTTP_ERRORS = {
    400: ("INVALID_INPUT", "The request does not match the Ops Center API contract."),
    401: ("AUTH_REQUIRED", "A verified local caller is required."),
    403: ("LOCAL_ACCESS_DENIED", "Ops Center requires approved loopback access."),
    404: ("NOT_FOUND", "The resource or route is unavailable in this scope."),
    405: ("METHOD_NOT_ALLOWED", "The method is unavailable for this route."),
    500: ("INTERNAL_ERROR", "Ops Center could not complete the request."),
}


def _error(exc, headers=None):
    envelope = c.ErrorResponse.model_validate({
        "error": {"code": exc.code, "message": _safe_text(exc.message), "details": exc.details},
    })
    headers = {**(headers or {}), **c.NO_STORE}
    if type(exc.retry_after) is int and exc.retry_after >= 0:
        headers["Retry-After"] = str(exc.retry_after)
    return JSONResponse(envelope.model_dump(mode="json", exclude_unset=True),
                        status_code=exc.status_code, headers=headers)


def _route_error(status, headers=None):
    status = 400 if status == 422 else status if status in _HTTP_ERRORS else 500
    return _error(OpsCenterError(*_HTTP_ERRORS[status]), headers)


def _preflight(request, methods, allowed_headers):
    origin = request.headers.get("origin")
    methods_requested = request.headers.getlist("access-control-request-method")
    headers_requested = request.headers.getlist("access-control-request-headers")
    requested = [part.strip().lower() for header in headers_requested for part in header.split(",")]
    if (origin is None or len(methods_requested) != 1 or methods_requested[0] not in methods
            or len(headers_requested) > 1 or len(requested) != len(set(requested))
            or any(scope_selector(header) or header not in allowed_headers for header in requested)):
        return _route_error(400)
    return Response(status_code=204, headers={
        "Vary": "Origin, Access-Control-Request-Method, Access-Control-Request-Headers",
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Methods": ", ".join(sorted(methods)),
        "Access-Control-Allow-Headers": ", ".join(sorted(allowed_headers)),
    })


async def _strict_body(request):
    raw = await request.body()
    if not raw:
        return False
    try:
        media = request.headers.getlist("content-type")
        if len(media) != 1 or media[0].partition(";")[0].strip().lower() != c.JSON_MEDIA_TYPE:
            raise ValueError
        payload = parse_strict_json(raw)
        if not isinstance(payload, dict):
            raise ValueError
        _validate_payload(payload, allow_account=True)
        reject_scope(payload, selectors=_QUERY_SELECTORS)
    except (ValueError, ArithmeticError, RecursionError):
        raise OpsCenterError("INVALID_INPUT", "Expected a UTF-8 JSON object with unique keys and finite numbers.") from None
    return True


async def handle_prefix_request(request, call_next):
    path = request.scope["path"]
    method = request.method
    verified_origin = None
    try:
        if path == _RPC_PATH and method == "POST":
            # The shared RPC dispatcher owns parse and transport-denial audits.
            response = await call_next(request)
        else:
            settings = get_settings()
            guard_http(request, settings.port, settings.frontend_dev_origin)
            verified_origin = request.headers.get("origin")
            methods = {verb for route in router.routes if route.path_regex.fullmatch(path) for verb in route.methods}
            if path == _RPC_PATH:
                methods.discard("GET")  # The GET route describes and answers the SSE probe.
            if not methods:
                response = _route_error(404)
            elif method == "OPTIONS":
                headers = _MCP_HEADERS if path == _RPC_PATH else _REST_HEADERS | {"authorization"} if (
                    path == API_PATH + "/mcp/tools"
                ) else _REST_HEADERS
                response = _preflight(request, methods, headers)
            elif method not in methods and (path, method) != (_RPC_PATH, "GET"):
                response = _route_error(405, {"Allow": ", ".join([*sorted(methods), "OPTIONS"])})
            else:
                request.state.ops_center_has_body = await _strict_body(request)
                response = await call_next(request)
                if not getattr(request.state, "ops_center_routed", False):
                    response = _route_error(404)
    except OpsCenterError as exc:
        response = _error(exc)
    except Exception as exc:
        _LOG.error("Ops Center request failed (%s).", type(exc).__name__)
        response = _route_error(500)
    response.headers.update(c.NO_STORE)
    if verified_origin and "access-control-allow-origin" not in response.headers:
        response.headers["Access-Control-Allow-Origin"] = verified_origin
        response.headers.add_vary_header("Origin")
    if "access-control-allow-origin" in response.headers:
        response.headers["Access-Control-Expose-Headers"] = "Allow, Content-Disposition, Retry-After, X-Katyusha-Brain-Calls"
    return response


class OpsCenterRoute(APIRoute):
    def __init__(self, *args, **kwargs):
        kwargs["response_model_exclude_unset"] = True
        super().__init__(*args, **kwargs)

    def get_route_handler(self):
        handler = super().get_route_handler()
        query_keys = {
            field.alias or name
            for param in self.dependant.query_params
            for name, field in param.field_info.annotation.model_fields.items()
        }
        has_body = self.body_field is not None
        rpc_post = self.path == _RPC_PATH and "POST" in self.methods

        async def guarded(request):
            request.state.ops_center_routed = True
            if not rpc_post and (set(request.query_params) - query_keys or (
                not has_body and getattr(request.state, "ops_center_has_body", False)
            )):
                return _route_error(400)
            try:
                return await handler(request)
            except RequestValidationError as exc:
                issues = [{"location": list(issue["loc"][:1]), "type": issue["type"]} for issue in exc.errors()]
                return _error(OpsCenterError(*_HTTP_ERRORS[400], {"issues": issues}))
            except OpsCenterError as exc:
                return _error(exc)
            except HTTPException as exc:
                return _route_error(exc.status_code, exc.headers)

        return guarded


def get_ops_center_service():
    return OpsCenterService()


Service = Annotated[OpsCenterService, Depends(get_ops_center_service)]


def get_mcp_server(service: Service):
    return MCPServer(service, credentials=load_callers())


MCP = Annotated[MCPServer, Depends(get_mcp_server)]
_LOCAL_BEARER = HTTPBearer(auto_error=False, scheme_name="OpsCenterLocalBearer")


def _docs(model=None, **headers):
    return {**({"model": model} if model is not None else {}), "headers": {**c.RESPONSE_HEADERS, **headers}}


router = APIRouter(prefix=API_PATH, tags=["ops-center"], route_class=OpsCenterRoute,
                   default_response_class=JSONResponse, redirect_slashes=False, responses={
    200: _docs(),
    405: _docs(c.ErrorResponse, Allow={"schema": {"type": "string"}}),
    409: _docs(c.ErrorResponse, **{"Retry-After": {"schema": {"type": "string"}}}),
    **{status: _docs(c.ErrorResponse) for status in (400, 401, 403, 404, 500, "default")},
})


def _params(model, **options):
    return model.model_dump(mode="json", exclude_none=True, **options)


def _write(response, operation, body, **arguments):
    intent = _params(body, exclude_unset=True, by_alias=True)
    result, response.status_code = operation(**(arguments | intent), include_status=True)
    return result


def _created(model):
    return {200: {**_docs(model), "description": "Saved response on replay or deduplication."}, 201: _docs()}


@router.get("/policy", response_model=c.OpsPolicy)
def get_policy(service: Service):
    return service.get_policy()


@router.patch("/policy", response_model=c.OpsPolicy)
def patch_policy(body: c.OpsPatchPolicy, response: Response, service: Service):
    return _write(response, service.patch_policy, body)


@router.post("/jobs", status_code=201, response_model=c.Job, responses=_created(c.Job))
def create_job(body: c.CreateJob, response: Response, service: Service):
    return _write(response, service.create_job, body)


@router.get("/jobs", response_model=c.Page[c.JobSummary])
def list_jobs(query: Annotated[c.JobQuery, Query()], service: Service):
    return service.list_jobs(**_params(query))


@router.get("/jobs/{job_id}", response_model=c.Job)
def get_job(job_id: c.UUID, query: Annotated[c.ScopeQuery, Query()], service: Service):
    return service.get_job(query.region, job_id, view=query.view)


@router.post("/jobs/{job_id}/transition", response_model=c.Job | c.AdmittedOperation,
             responses={202: _docs(c.AdmittedOperation)})
def transition_job(job_id: c.UUID, body: c.JobTransition, response: Response, service: Service):
    return _write(response, service.transition_job, body, job_id=job_id, region=body.region)


@router.post("/jobs/{job_id}/reconcile", response_model=c.Job | c.AdmittedOperation,
             responses={201: _docs(c.Job), 202: _docs(c.AdmittedOperation)})
def reconcile_job(job_id: c.UUID, body: c.JobReconcile, response: Response, service: Service):
    return _write(response, service.reconcile_job, body, job_id=job_id, region=body.region)


@router.post("/jobs/{job_id}/cancel", response_model=c.Job)
def cancel_job(job_id: c.UUID, body: c.JobCancel, response: Response, service: Service):
    return _write(response, service.cancel_job, body, job_id=job_id, region=body.region)


@router.post("/correlation-queue/enqueue", status_code=201, response_model=c.QueueEnqueueResult,
             responses=_created(c.QueueEnqueueResult))
def enqueue_correlation(body: c.QueueEnqueue, response: Response, service: Service):
    return _write(response, service.enqueue_correlation, body)


@router.get("/correlation-queue", response_model=c.QueuePage)
def list_queue(query: Annotated[c.QueueQuery, Query()], service: Service):
    return service.list_correlation_queue(**_params(query))


@router.get("/correlation-queue/{queue_id}", response_model=c.QueueDetail)
def get_queue_item(queue_id: c.UUID, query: Annotated[c.RegionQuery, Query()], service: Service):
    return service.get_correlation_item(query.region, queue_id)


@router.post("/correlation-queue/claim-next", status_code=202, response_model=c.AdmittedOperation,
             responses={200: _docs(c.AdmittedOperation), 202: _docs()})
def claim_next(body: c.QueueClaim, response: Response, service: Service):
    return _write(response, service.claim_next, body)


@router.post("/correlation-queue/{queue_id}/settle", response_model=c.QueueSettlement)
def settle_queue(queue_id: c.UUID, body: c.QueueSettle, response: Response, service: Service):
    return _write(response, service.settle_queue, body, item_id=queue_id)


@router.post("/overfit/evaluate", status_code=201, response_model=c.OverfitReport, responses=_created(c.OverfitReport))
def evaluate_overfit(body: c.EvaluateOverfit, response: Response, service: Service):
    return _write(response, service.evaluate_overfit, body)


@router.get("/overfit/reports", response_model=c.Page[c.OverfitSummary])
def list_overfit_reports(query: Annotated[c.OverfitQuery, Query()], service: Service):
    return service.list_overfit_reports(**_params(query))


@router.get("/overfit/reports/{report_id}", response_model=c.OverfitReport)
def get_overfit_report(report_id: c.UUID, query: Annotated[c.RegionQuery, Query()], service: Service):
    return service.get_overfit_report(query.region, report_id)


@router.post("/knowledge/distill", status_code=201, response_model=c.DistillResult, responses=_created(c.DistillResult))
def distill(body: c.DistillRequest, response: Response, service: Service):
    return _write(response, service.distill, body)


@router.get("/knowledge/playbook", response_model=c.PlaybookView)
def get_playbook(query: Annotated[c.PlaybookQuery, Query()], service: Service):
    return service.get_playbook(**_params(query))


@router.post("/knowledge/playbook", status_code=201, response_model=c.Playbook, responses=_created(c.Playbook))
def publish_playbook(body: c.Command, response: Response, service: Service):
    return _write(response, service.publish_playbook, body)


@router.get("/knowledge/cost-roi", response_model=c.CostRoi)
def get_cost_roi(query: Annotated[c.PeriodQuery, Query()], service: Service):
    return service.get_cost_roi(**_params(query))


@router.post("/knowledge/cost-roi", status_code=201, response_model=c.RoiSnapshot, responses=_created(c.RoiSnapshot))
def record_cost_roi(body: c.RoiRequest, response: Response, service: Service):
    result, response.status_code = service.record_cost_roi(**_params(body), include_status=True)
    return result


@router.get("/knowledge/snapshots", response_model=c.Page[c.SnapshotDetail])
def list_snapshots(query: Annotated[c.SnapshotPageQuery, Query()], service: Service):
    return service.list_snapshots(**_params(query))


@router.get("/knowledge/snapshots/{snapshot_id}", response_model=c.SnapshotDetail)
def get_snapshot(snapshot_id: c.UUID, query: Annotated[c.SnapshotQuery, Query()], service: Service):
    return service.get_snapshot(snapshot_id, **_params(query))


@router.get("/osmosis-safety/lock-status", response_model=c.LockStatus)
def get_lock_status(query: Annotated[c.OsmosisScope, Query()], service: Service):
    return service.get_lock_status(**_params(query))


@router.post("/osmosis-safety/order-preview", status_code=201, response_model=c.OrderPreview,
             responses=_created(c.OrderPreview))
def create_order_preview(body: c.OrderRequest, response: Response, service: Service):
    return _write(response, service.create_order_preview, body)


@router.get("/osmosis-safety/order-previews", response_model=c.Page[c.OrderPreview])
def list_order_previews(query: Annotated[c.OrderQuery, Query()], service: Service):
    return service.list_order_previews(**_params(query))


@router.get("/osmosis-safety/order-previews/{preview_id}", response_model=c.OrderPreview)
def get_order_preview(preview_id: c.UUID, query: Annotated[c.OsmosisScope, Query()], service: Service):
    return service.get_order_preview(preview_id=preview_id, **_params(query))


@router.post("/osmosis-safety/spc-preview", status_code=201, response_model=c.SpcPreview,
             responses=_created(c.SpcPreview))
def create_spc_preview(body: c.SpcRequest, response: Response, service: Service):
    return _write(response, service.create_spc_preview, body)


@router.get("/osmosis-safety/spc-previews", response_model=c.Page[c.SpcPreview])
def list_spc_previews(query: Annotated[c.SpcQuery, Query()], service: Service):
    return service.list_spc_previews(**_params(query))


@router.get("/osmosis-safety/spc-previews/{preview_id}", response_model=c.SpcPreview)
def get_spc_preview(preview_id: c.UUID, query: Annotated[c.RegionQuery, Query()], service: Service):
    return service.get_spc_preview(query.region, preview_id)


def _rpc_schema():
    # Describe the body without pre-parsing it in FastAPI. The MCP dispatcher handles
    # correlation IDs, protocol errors and strict-parse telemetry from the raw bytes.
    schema = c.RPCRequest.model_json_schema()
    definitions = schema.pop("$defs", {})

    def inline(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return inline(definitions[node["$ref"].rsplit("/", 1)[-1]])
            return {key: inline(value) for key, value in node.items()}
        if isinstance(node, list):
            return [inline(value) for value in node]
        return node

    return inline(schema)


@router.post("/mcp/rpc", response_model=c.RPCSuccess | c.RPCFailure, dependencies=[Depends(_LOCAL_BEARER)],
             responses={202: {**_docs(), "description": "Notification accepted."},
                        400: _docs(c.ErrorResponse | c.RPCFailure), 500: _docs(c.ErrorResponse | c.RPCFailure)},
             openapi_extra={
                 "requestBody": {"required": True, "content": {c.JSON_MEDIA_TYPE: {"schema": _rpc_schema()}}},
                 "parameters": [
                     {"name": "Accept", "in": "header", "required": True, "schema": {"type": "string"},
                      "description": "Advertise application/json and text/event-stream."},
                     {"name": "MCP-Protocol-Version", "in": "header", "schema": {"const": "2025-11-25",
                                                                                "type": "string"}},
                 ],
             })
async def mcp_rpc(request: Request, server: MCP):
    return await handle_http_rpc(server, request)


@router.get("/mcp/rpc", status_code=405, response_model=c.ErrorResponse,
            responses={405: _docs(Allow={"schema": {"type": "string", "const": "POST, OPTIONS"}})})
def mcp_stream_probe():
    return _route_error(405, {"Allow": "POST, OPTIONS"})


@router.get("/mcp/tools", response_model=c.ToolDiscovery, dependencies=[Depends(_LOCAL_BEARER)])
def discover_tools(request: Request, query: Annotated[c.OptionalRegion, Query()], server: MCP):
    return list_tools(server, request)


@router.get("/history", response_model=c.HistoryPage)
def list_history(query: Annotated[c.HistoryQuery, Query()], service: Service):
    return service.list_history(query.region, view=query.view, limit=query.limit, cursor=query.cursor,
                                filters=_history_filters(query))


@router.get("/history/{event_id}", response_model=c.HistoryEvent)
def get_history_event(event_id: c.UUID, query: Annotated[c.ScopeQuery, Query()], service: Service):
    return service.get_history_event(query.region, event_id, view=query.view)


@router.post("/history/{event_id}/corrections", status_code=201, response_model=c.HistoryEvent,
             responses=_created(c.HistoryEvent))
def correct_history(event_id: c.UUID, body: c.OpsCorrection, response: Response, service: Service):
    return _write(response, service.create_correction, body, event_id=event_id, region=body.region)


def _history_filters(query):
    return _params(query, by_alias=True, include={"event_type", "status", "from_ts", "to_ts"})


@router.get("/exports/history", response_model=c.HistoryExport, responses={200: {
    "headers": c.EXPORT_HEADERS,
    "content": {c.CSV_MEDIA_TYPE: {"schema": {"type": "string", "format": "binary"}}},
}})
def export_history(query: Annotated[c.HistoryExportQuery, Query()], service: Service):
    export = service.export_history(query.region, view=query.view, format=query.format,
                                    watermark=query.watermark, filters=_history_filters(query))
    return Response(export["content_bytes"], media_type=export["media_type"], headers=export["headers"])


attach_campaign_routes(router)
