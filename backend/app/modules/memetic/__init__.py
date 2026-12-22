"""Local-only Regular search. All owners and session epochs are server-derived."""
from . import contracts
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response
from typing import Annotated
from fastapi.routing import APIRoute
from fastapi.exceptions import RequestValidationError
from uuid import uuid4
import re

from app.core.config import get_settings
from app.memetic.runtime import current_runtime, grand_order
from app.memetic.launch import Launches, Conflict, checked

class SafeRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def safe(request):
            blocked = guard_request(request)
            if blocked is not None:
                return blocked
            try:
                response = await handler(request)
            except RequestValidationError:
                return error(422, "invalid_request", "Dữ liệu yêu cầu không hợp lệ.")
            response.headers["Cache-Control"] = "no-store"
            return response
        return safe


router = APIRouter(route_class=SafeRoute, responses=contracts.ERRORS)


def error(status, code, message):
    return JSONResponse({"code": code, "message": message, "request_id": uuid4().hex}, status_code=status)


def guard_request(request):
    origin = request.headers.get("origin")
    allowed = {str(request.base_url).rstrip("/"), get_settings().frontend_dev_origin}
    if (request.url.hostname not in ("localhost", "127.0.0.1", "::1")
            or (origin is not None and origin not in allowed)
            or (request.method in ("POST","PATCH") and (not origin or request.headers.get("x-memetic-request") != "1"
                or request.headers.get("content-type", "").split(";")[0] != "application/json"))):
        return error(403, "forbidden", "Yêu cầu phải đến từ giao diện Katyusha trên máy này.")


def endpoint(request, action, *, progress=False):
    try:
        from app.memetic.runtime import recheck_runtime
        runtime = getattr(request.app.state, "memetic_runtime", None)
        if runtime is None:
            runtime = recheck_runtime() if progress else current_runtime()
        runtime.verify()
        result = action(runtime)
        runtime.verify()
        return result
    except Conflict as issue:
        blocked = {
            "session_required": (401, "Cần xác minh lại phiên Katyusha."),
            "forbidden": (403, "Tài khoản không có quyền thực hiện thao tác này."),
            "rate_limited": (429, "Đã chạm hạn mức. Chờ trước khi thử lại."),
            "bot_unavailable": (503, "Telegram chưa sẵn sàng. Có thể tiếp tục trên web."),
        }
        if str(issue) in blocked:
            status, message = blocked[str(issue)]
            return error(status, str(issue), message)
        messages = {"expired": "Dự toán đã hết hạn. Hãy xem trước lại.",
                    "changed": "Dữ liệu đã đổi. Tải lại danh mục và xem trước.",
                    "no_probe_seeds": "Profile này chưa có term probe đủ Sharpe, Fitness, turnover và PnL đã lưu.",
                    "probe_required": "Evolution nhận term probe đời đầu từ Memetic. Mở alpha con trong Simulation.",
                    "checkpoint": "Profile còn vòng dở. Cần xử lý ca đã lưu.",
                    "runner_busy": "Tài khoản còn ca hoạt động. Hãy kết thúc ca trước khi dừng runner Grand Order.",
                    "confirming": "Đang xác nhận ca. Kiểm tra lại trạng thái."}
        return error(409, "conflict", messages.get(str(issue), "Ca đang bận hoặc còn nhóm cần đối soát."))
    except PermissionError:
        return error(401, "session_required", "Cần phiên Katyusha đã xác minh.")
    except LookupError:
        return error(404, "not_found", "Không tìm thấy bản ghi trong phiên này.")
    except (ValueError, TypeError):
        return error(422, "invalid_config", "Kiểm tra cấu hình, danh mục và giới hạn tìm kiếm.")
    except Exception:
        return error(503, "runner_unavailable", "Không xác nhận được runner. Kiểm tra trạng thái ca đã lưu.")


@router.get("/jobs", responses={200: {"model": contracts.RegularJobs}})
def jobs(request: Request):
    from app.memetic.runtime import regular_job
    try:
        return {"run":regular_job(getattr(request.app.state, "memetic_runtime", None))}
    except Exception:
        return {"run":None}


@router.get("/capabilities", responses={200: {"model": contracts.RegularCapabilities}})
def capabilities(request: Request):
    return endpoint(request, lambda rt: rt.capabilities())



@router.post("/runner/grand-order", response_model=contracts.GrandOrderRunnerState)
def grand_order_runner(request: Request, command: contracts.GrandOrderRunnerCommand):
    return endpoint(request, lambda rt: rt.set_grand_order_runner(
        owner_key=command["owner"], paused=command["action"] == "pause"))


@router.get("/catalog", responses={200: {"model": contracts.RegularCatalog}})
def catalog(request: Request, region: str | None = None, universe: str | None = None,
            delay: str | None = None, datasets: str = "", refresh: str = ""):
    def read(rt):
        if set(request.query_params) - {"region", "universe", "delay", "datasets", "refresh"}:
            raise ValueError
        if not rt.enabled:
            raise ConnectionError
        return checked(rt.call("catalog", dict(region=region, universe=universe,
                       delay=int(delay) if delay is not None else None,
                       datasets=datasets.split(",") if datasets else [])))
    return endpoint(request, read)


@router.post("/previews", responses={200: {"model": contracts.RegularPreview}})
def previews(request: Request, body: contracts.RegularConfig):
    return endpoint(request, lambda rt: Launches(rt).preview(body))


@router.post("/runs", responses={200: {"model": contracts.RegularAdmission}})
def runs(request: Request, body: contracts.RegularLaunch):
    return endpoint(request, lambda rt: Launches(rt).confirm(body))


@router.get("/runs", responses={200: {"model": contracts.RegularHistory}})
def list_runs(request: Request, cursor: int = 0, limit: int = 20, state: str | None = None):
    def read(rt):
        if not 1 <= limit <= 50 or cursor < 0 or set(request.query_params) - {"cursor", "limit", "state"}:
            raise ValueError
        return grand_order().history(rt.root, rt.scope.account, cursor=cursor, limit=limit, state=state)
    return endpoint(request, read)


@router.post("/runs/{run_id}/commands", responses={200: {"model": contracts.RegularCommandReceipt}})
def command(request: Request, run_id: str, body: contracts.RegularCommand):
    def send(rt):
        action, revision, key = body.get("action"), body.get("control_revision"), body.get("command_id")
        if (action not in ("pause", "resume", "stop_new", "stop_after_round", "handoff")
                or set(body) - {"command_id", "action", "control_revision", "confirmed"}
                or type(revision) is not int or revision < 0 or not isinstance(key, str)
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", key)
                or body.get("confirmed", False) is not (action == "handoff")):
            raise ValueError
        if not rt.snapshot(run_id):
            raise LookupError
        return checked(rt.call("control", dict(run_id=run_id, command_id=key, expected_revision=revision,
                                               action=action, confirmed=action == "handoff")))
    return endpoint(request, send)


@router.get("/runs/{run_id}", responses={200: {"model": contracts.RegularRun}})
def run_status(request: Request, run_id: str):
    def read(rt):
        run = rt.snapshot(run_id)
        if run is None:
            raise LookupError
        if rt.enabled:
            run = checked(rt.call("status", {"run_id":run_id}))["run"]
            if not run:
                raise LookupError
        return run
    return endpoint(request, read)

@router.post("/drafts", responses={200: {"model": contracts.RegularDraft}})
def create_draft(request: Request,body: contracts.RegularDraftInput):
    from app.memetic.drafts import Drafts
    return endpoint(request,lambda rt: Drafts(rt).create(body))


@router.get("/drafts/{draft_id}", responses={200: {"model": contracts.RegularDraft}})
def read_draft(request: Request,draft_id: str):
    from app.memetic.drafts import Drafts
    return endpoint(request,lambda rt: Drafts(rt).read(draft_id))


@router.get("/library", responses={
    200: {"model": contracts.AlphaLibraryPage, "content": {"text/csv": {"schema": {"type": "string"}}}},
})
def alpha_library(request: Request, query: Annotated[contracts.AlphaLibraryQuery, Query()]):
    from app.analytics.alpha_library import csv_export, library

    def read(rt):
        expected_account = request.headers.get("X-ACE-Library-Account")
        if expected_account is not None and expected_account != rt.scope.account:
            raise Conflict("forbidden")
        filters = query.model_dump(exclude={"offset", "limit", "format"})
        rows = library(rt, filters)
        if query.format == "csv":
            return Response(csv_export(rows), media_type="text/csv; charset=utf-8",
                            headers={"Content-Disposition": 'attachment; filename="katyusha-alphas.csv"'})
        if query.format == "json":
            return JSONResponse({"total": len(rows), "items": rows},
                                headers={"Content-Disposition": 'attachment; filename="katyusha-alphas.json"'})
        end = query.offset + query.limit
        return dict(items=rows[query.offset:end], total=len(rows), next_offset=end if end < len(rows) else None)

    return endpoint(request, read)


@router.get("/results", responses={200: {"model": contracts.RegularResults}})
def results(request: Request, cursor: int=0, limit: int=25):
    def read(rt):
        if len(request.query_params.multi_items())!=len(request.query_params):
            raise ValueError
        filters={k:v for k,v in request.query_params.items() if k not in ("limit","cursor")}
        return checked(rt.call("results",dict(filters=filters,cursor=cursor,limit=limit)))
    return endpoint(request,read)


@router.get("/results/{key}", responses={200: {"model": contracts.RegularResult}})
def result(request: Request,key: str):
    def read(rt):
        item=checked(rt.call("results",{"key":key}))["item"]
        if not item:
            raise LookupError
        return item
    return endpoint(request,read)


@router.post("/rechecks/preview", responses={200: {"model": contracts.RegularRecheckPreview}})
def preview_checks(request: Request,body: contracts.RegularFilters):
    def prepare(rt):
        if set(body)!={"filters"} or not isinstance(body["filters"],dict):
            raise ValueError
        return checked(rt.call("rechecks",dict(operation="preview",filters=body["filters"])))
    return endpoint(request,prepare)


@router.post("/rechecks", responses={200: {"model": contracts.RegularRecheck}})
def confirm_checks(request: Request,body: contracts.RegularSeal):
    def start(rt):
        if (set(body)!={"preview_id","digest"} or not all(isinstance(v,str) and re.fullmatch("[0-9a-f]{32,64}",v)
                                                          for v in body.values())):
            raise ValueError
        return checked(rt.call("rechecks",dict(operation="confirm",**body)))
    return endpoint(request,start)


@router.get("/rechecks/{plan_id}", responses={200: {"model": contracts.RegularRecheck}})
def check_progress(request: Request,plan_id: str):
    return endpoint(request,lambda rt:checked(rt.call("rechecks",dict(operation="status",id=plan_id))),progress=True)


@router.post("/rechecks/{plan_id}/commands", responses={200: {"model": contracts.RegularRecheck}})
def check_action(request: Request,plan_id: str,body: contracts.RegularRecheckCommand):
    def send(rt):
        if (set(body)!={"command_id","action"} or body["action"] not in ("pause","resume")
                or not isinstance(body["command_id"],str) or not re.fullmatch("[a-zA-Z0-9_-]{1,100}",body["command_id"])):
            raise ValueError
        return checked(rt.call("rechecks",dict(operation="command",id=plan_id,**body)))
    return endpoint(request,send)


from . import telegram  # noqa: E402,F401  Register guarded Settings routes.
