from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.account import service
from app.brain import engine
from app.core.jobs import jobs

PREFIX = "/api/my-alphas"
router = APIRouter()


class MyAlphasSyncReq(BaseModel):
    mode: str = "all"


@router.get("")
def all_alphas():
    return service.all_alphas_report()


@router.get("/metrics")
def account_metrics():
    return service.account_metrics_snapshot()


@router.post("/sync")
def sync(req: MyAlphasSyncReq):
    if str(req.mode or "all").lower() != "all":
        raise HTTPException(400, "My Alphas currently synchronizes the complete submitted-alpha history.")
    state = engine.ui_session_status()
    if not state.get("ok") or state.get("state") != "valid":
        raise HTTPException(409, "My Alphas waits until the BRAIN session is confirmed valid.")
    def task(progress, should_cancel):
        return service.sync_all_alphas(progress, should_cancel)
    return {"job_id": jobs.submit("my-alphas-sync", task)}
