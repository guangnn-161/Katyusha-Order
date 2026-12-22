"""ACE Studio v2 — FastAPI application factory.

Responsibilities kept deliberately thin:
  - build the app, apply CORS for the Vite dev server,
  - mount every enabled feature module (see app.modules.ENABLED),
  - in production, serve the built React frontend (frontend/dist) with no-store so the
    single-page app is never cached stale.

Run (dev):   uvicorn app.main:app --app-dir backend --reload --port 8765
Run (prod):  build the frontend, then the same command serves it at /.
"""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
import asyncio
import traceback
import uuid
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.core.config import get_settings
from app.core.module import register_modules
from app.experiment_core.errors import ACEError
from app.modules import ENABLED

settings = get_settings()


class SafeJSONResponse(JSONResponse):
    """JSON responses that never fail on NaN/Infinity.

    BRAIN tables arrive through pandas, where a missing value is NaN; strict JSON rejects it and a
    single stored NaN made a whole page (e.g. Results) return HTTP 500. Non-finite numbers become null.
    """

    def render(self, content) -> bytes:
        from app.brain.engine import _json_safe
        return super().render(_json_safe(content))


@asynccontextmanager
async def lifespan(app):
    async with AsyncExitStack() as stack:
        if settings.telegram_enabled or settings.memetic_enabled:
            from app.memetic.studio_telegram import supervise

            stack.callback(supervise())
        service = getattr(app.state, "campaign_service", None)
        if service and service.durable_transport is not None:
            from app.regular_campaigns.worker import Worker

            stop = asyncio.Event()
            worker = Worker(service, service.durable_transport)

            async def loop():
                while not stop.is_set():
                    try:
                        await asyncio.to_thread(worker.sweep)
                    except Exception:
                        import logging
                        logging.getLogger(__name__).exception("Campaign worker tick failed")
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=1.0)
                    except TimeoutError:
                        pass

            task = asyncio.create_task(loop())

            async def close_campaign_worker():
                stop.set()
                await task

            stack.push_async_callback(close_campaign_worker)
        yield


app = FastAPI(title=settings.app_name, version=settings.version, default_response_class=SafeJSONResponse,
              lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.frontend_dev_origin],
    allow_methods=["*"],
    allow_headers=["*"],
)



_PUBLIC_UNAUTHENTICATED_API_PATHS = {
    # Runtime liveness is deliberately independent of authentication.  Source launchers and
    # service supervisors must be able to prove that FastAPI is alive on a first run where no
    # session.pkl exists.  This endpoint exposes no research or account state and never touches
    # the BRAIN session engine.
    "/api/healthz",
    # These four endpoints are the explicit user-initiated authentication handshake.
    "/api/session/status",
    "/api/session/telegram/status",
    "/api/session/telegram/renew",
    "/api/settings/login/status",
    "/api/settings/login/begin",
    "/api/settings/login/complete",
}


@app.middleware("http")
async def _trace_requests(request: Request, call_next):
    trace_id = request.headers.get("x-trace-id") or uuid.uuid4().hex[:16]
    request.state.trace_id = trace_id
    path = request.url.path
    if path == "/api/ops-center" or path.startswith("/api/ops-center/"):
        from app.modules.ops_center import handle_prefix_request

        response = await handle_prefix_request(request, call_next)
        response.headers["X-Trace-Id"] = trace_id
        return response
    if path == "/api/quality-guards" or path.startswith("/api/quality-guards/"):
        from app.modules.quality_guards import handle_prefix_request

        response = await handle_prefix_request(request, call_next)
        response.headers["X-Trace-Id"] = trace_id
        return response
    if path == "/api/rescue-tuner" or path.startswith("/api/rescue-tuner/"):
        from app.modules.rescue_tuner import handle_prefix_request

        response = await handle_prefix_request(request, call_next)
        response.headers["X-Trace-Id"] = trace_id
        return response
    if path == "/api/submission-hub" or path.startswith("/api/submission-hub/"):
        from app.modules.submission_hub import NO_STORE, error_response, require_local_request
        from app.submission_hub.service import SubmissionHubError

        request.state.submission_hub_request = True
        try:
            require_local_request(request)
        except SubmissionHubError as exc:
            response = error_response(exc)
        else:
            response = await call_next(request)
            if request.method != "OPTIONS" and not getattr(request.state, "submission_hub_routed", False):
                response = error_response(SubmissionHubError("NOT_FOUND", "Submission Hub route was not found."))
        response.headers.update(NO_STORE)
        response.headers["X-Trace-Id"] = trace_id
        return response
    if path == "/api/osmosis" or path.startswith("/api/osmosis/"):
        # Osmosis authenticates its own local and live routes without the global BRAIN session gate.
        request.state.osmosis_request = True
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Trace-Id"] = trace_id
        return response
    if path.startswith(("/api/memetic", "/api/session/telegram/")) and request.method != "OPTIONS":
        from app.modules.memetic import guard_request
        blocked = guard_request(request)
        if blocked is not None:
            return blocked

    # Health checks must never import/consult the BRAIN session adapter.  In particular, a missing
    # session.pkl is a normal signed-out state, not a backend-startup failure.
    if request.method != "OPTIONS" and path == "/api/healthz":
        response = await call_next(request)
        response.headers["X-Trace-Id"] = trace_id
        return response

    try:
        from app.brain import engine as brain_engine
        brain_engine.set_trace_id(trace_id)
    except Exception:
        brain_engine = None
    try:
        # Session gate: all research APIs stay locked until a BRAIN session is active.  Merely
        # starting ACE Studio never begins login; login only starts when the user calls /login/begin.
        if request.method != "OPTIONS" and path.startswith("/api") and path not in _PUBLIC_UNAUTHENTICATED_API_PATHS:
            if brain_engine is None:
                state = {"ok": False}
            elif path.startswith(("/api/simulate/", "/api/meta/jobs")):
                # Local cache, estimates, job polling and receipt views must never trigger a refresh.
                state = brain_engine.ui_session_status(allow_refresh=False)
            else:
                state = brain_engine.ui_session_status()
            if not state.get("ok"):
                response = JSONResponse(
                    status_code=401,
                    content={
                        "error": "ACE Studio is locked until a BRAIN session is active.",
                        "code": "SESSION_REQUIRED",
                        "trace_id": trace_id,
                    },
                )
                response.headers["X-Trace-Id"] = trace_id
                return response
        response = await call_next(request)
        response.headers["X-Trace-Id"] = trace_id
        return response
    finally:
        if brain_engine is not None:
            brain_engine.set_trace_id("")


@app.exception_handler(ACEError)
async def _ace_errors(request: Request, exc: ACEError):
    return JSONResponse(status_code=exc.status_code, content={
        "error": str(exc), "code": exc.code, "retryable": exc.retryable,
        "details": exc.details, "trace_id": getattr(request.state, "trace_id", ""),
    })

@app.exception_handler(Exception)
async def _json_errors(request: Request, exc: Exception):
    """Always return JSON so the frontend can humanise the message — never an HTML 500."""
    traceback.print_exc()
    if getattr(request.state, "submission_hub_request", False):
        from app.modules.submission_hub import error_response
        from app.submission_hub.service import SubmissionHubError

        response = error_response(SubmissionHubError(
            "INTERNAL_ERROR", "Submission Hub could not complete the request.", status_code=500,
        ))
        response.headers["X-Trace-Id"] = request.state.trace_id
        return response
    if getattr(request.state, "osmosis_request", False):
        return JSONResponse(
            status_code=500,
            content={"error_code": "INTERNAL_ERROR", "detail": "Osmosis could not complete the request.",
                     "diagnostics": None},
            headers={"Cache-Control": "no-store", "X-Trace-Id": request.state.trace_id},
        )
    from app.core.redaction import redact_text
    # Keep enough context to debug locally without reflecting secrets, URLs or user payloads.
    safe = redact_text(str(exc))[:400]
    return JSONResponse(status_code=500, content={"error": f"{type(exc).__name__}: {safe}", "trace_id": getattr(request.state, "trace_id", "")})


_loaded = register_modules(app, ENABLED)
print(f"[ace] mounted modules: {', '.join(_loaded) or '(none)'}")


# ── production: serve the built frontend (if present) ────────────────────────────────
_DIST = settings.repo_root / "frontend" / "dist"
_NO_STORE = {"Cache-Control": "no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"}


@app.get("/api/healthz")
def runtime_health():
    """Process liveness only; intentionally independent of BRAIN authentication."""
    return {"ok": True, "app": settings.app_name, "version": settings.version}


@app.get("/api")
def api_root():
    return {"app": settings.app_name, "version": settings.version, "modules": _loaded}


if _DIST.is_dir() and (_DIST / "assets").is_dir() and (_DIST / "index.html").is_file():
    # Hash-named assets can cache forever; index.html must not (SPA freshness).
    app.mount("/assets", StaticFiles(directory=_DIST / "assets"), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa(full_path: str):
        candidate = _DIST / full_path
        if full_path and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(_DIST / "index.html", headers=_NO_STORE)
else:
    @app.get("/", include_in_schema=False)
    def _dev_notice():
        return {"message": "Backend up. In dev, open the Vite server at "
                           f"{settings.frontend_dev_origin}. In prod, build the frontend first."}
