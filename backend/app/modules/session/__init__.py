"""Session module — live BRAIN session status, soft restart, and explicit sign-out.

The engine never logs in from here (headless-safe).  ``/logout`` is destructive to
local authentication state: it removes the persisted BRAIN session and requires the
user to authenticate again before research APIs unlock.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.brain import engine

PREFIX = "/api/session"
router = APIRouter()


@router.get("/status")
def status():
    state = engine.ui_session_status()
    if not state.get("ok") or 0 < int(state.get("remaining") or 0) < 600:
        from app.memetic.runtime import expire_regular
        expire_regular()
        if not state.get("ok"):
            from app.core.jobs import jobs
            jobs.cancel_kinds({"super-adaptive"}, "Session expired")
    if state.get("ok"):
        state.update(engine.cached_user_profile())
        state["generation"] = engine.get_session_generation()
    if state.get("ok") and 0 < int(state.get("remaining") or 0) < 600:
        from app.core.jobs import jobs
        state["cancelled_jobs"] = jobs.cancel_kinds(
            {"simulate", "batch-queue", "cross-region-sweep", "walk-forward", "evolution-study", "super-adaptive"},
            "Stopped safely: BRAIN session has less than 10 minutes remaining. Log in again.")
        state["renew_required"] = True
    return state


@router.get("/telegram/status")
def telegram_status(request: Request):
    from app.modules.memetic import guard_request
    from app.memetic.studio_telegram import get_service

    blocked = guard_request(request)
    if blocked is not None:
        return blocked
    service = get_service()
    return {"available": bool(service and service.bot.status()["linked"])}


@router.post("/telegram/renew")
def telegram_renew(request: Request):
    from app.modules.memetic import guard_request
    from app.memetic.studio_telegram import get_service

    blocked = guard_request(request)
    if blocked is not None:
        return blocked
    service = get_service()
    return service.offer() if service else {"state": "unavailable"}


@router.get("/profile")
def profile():
    generation = engine.get_session_generation()
    identity = engine.user_profile()
    if generation != engine.get_session_generation():
        return JSONResponse({"error": "Phiên BRAIN vừa thay đổi."}, status_code=409)
    return {**identity, "generation": generation}


@router.post("/restart")
def restart():
    return engine.session_restart()


@router.post("/logout")
def logout():
    return engine.session_logout()
