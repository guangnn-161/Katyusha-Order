from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.core.jobs import jobs
from app.forge import service, checkpoints
from threading import Lock
import secrets
from fastapi.responses import JSONResponse

_resume_lock = Lock()
_active_runs = {}

PREFIX = "/api/forge"
router = APIRouter()


class ForgeReq(BaseModel):
    dataset_ids: list[str]
    region: str = "USA"
    delay: int = 1
    universe: str = "TOP3000"
    instrument: str = "EQUITY"
    mode: str = "single"
    field_ids: list[str] = []
    candidate_budget: int = Field(120, ge=12, le=1000)
    concurrency: int = Field(3, ge=3, le=8)
    max_operators: int = Field(6, ge=1, le=20)
    seed: int = Field(default_factory=lambda: secrets.randbits(31), ge=0, le=2147483647)
    configuration_budget: int = Field(0, ge=0, le=10000)
    holdout_years: int = Field(3, ge=0, le=6)
    verify_finalists: bool = False
    ai_review: bool = False


@router.post("/preview")
def preview(req: ForgeReq):
    try:
        return service.preview(dataset_ids=req.dataset_ids, region=req.region, delay=req.delay,
                               universe=req.universe, instrument=req.instrument, mode=req.mode,
                               field_ids=req.field_ids)
    except Exception as exc:
        raise HTTPException(400, str(exc))


def _submit(run_id):
    with _resume_lock:
        active = _active_runs.get(run_id)
        if active and jobs.is_active(active):
            return {"job_id":active,"run_id":run_id}
        state = checkpoints.load(run_id)
        if state.get("status") == "done":
            raise HTTPException(409,"Experiment already complete; start a new run to repeat it.")
        req = ForgeReq(**state["request"])
        def task(progress, should_cancel):
            return service.run(**req.model_dump(),run_id=run_id,progress=progress,should_cancel=should_cancel)
        jid = jobs.submit("autopilot",task,checkpoint={"run_id":run_id})
        _active_runs[run_id]=jid
        return {"job_id":jid,"run_id":run_id}


@router.post("/run")
def run(req: ForgeReq):
    required=req.candidate_budget+(1 if req.holdout_years or req.verify_finalists else 0)
    if req.configuration_budget and req.configuration_budget < required:
        raise HTTPException(400,f"Configuration budget needs at least {required} slots for baseline and selected finalist validation.")
    return _submit(checkpoints.create(req.model_dump()))


@router.get("/runs")
def runs():
    return {"runs":checkpoints.recent()}


@router.post("/runs/{run_id}/resume")
def resume(run_id: str):
    try:
        return _submit(run_id)
    except ValueError as exc:
        raise HTTPException(404,str(exc))


@router.get("/runs/{run_id}/ledger")
def ledger(run_id: str, offset: int=0, limit: int=50):
    try:
        state=checkpoints.load(run_id)
    except ValueError as exc:
        raise HTTPException(404,str(exc))
    items=state.get("ledger",[])
    start=max(0,offset)
    return {"total":len(items),"items":[dict(x, evidence=[r for r in state.get("rows",[]) if r.get("expr")==x.get("expr")], source=x.get("source") or state.get("sources",{}).get(x.get("expr"),"local")) for x in items[start:start+max(1,min(limit,100))]],
            "status":state.get("status"),"spent":state.get("spent",0)}

@router.get("/runs/{run_id}/result")
def result(run_id: str):
    try:
        return checkpoints.result_snapshot(run_id)
    except ValueError as exc:
        raise HTTPException(404,str(exc))


@router.get("/runs/{run_id}/bundle")
def bundle(run_id: str):
    try:
        state=checkpoints.load(run_id)
    except ValueError as exc:
        raise HTTPException(404,str(exc))
    return JSONResponse({"format":"ace-autopilot-v2","run_id":run_id,**state},
        headers={"Content-Disposition":'attachment; filename="autopilot-experiment.json"'})


@router.get("/jobs/{jid}")
def job(jid: str):
    row = jobs.get(jid)
    if not row:
        raise HTTPException(404, "no such AutoPilot job")
    # JobManager progress is intentionally flat because Simulation/Evolution share it.
    # AutoPilot exposes a stable nested view as well so the UI never has to guess where
    # live phase/sample/worker telemetry lives. Keep the flat fields for compatibility.
    status = str(row.get("status") or "")
    active = bool(jobs.is_active(jid)) and status in {"running", "cancelling"}
    if status in {"queued", "running", "cancelling"} and not active:
        # Defensive reconciliation: persisted job rows are history, not proof that a worker
        # still exists in this backend process. Resume uses the separate durable run checkpoint.
        status = "interrupted"
        row["status"] = status
        row["message"] = "This AutoPilot run is no longer active. Resume its saved experiment."
    row["active"] = active
    row["recoverable"] = False
    from app.db.models import JobRun
    import json
    with checkpoints.SessionLocal() as db:
        saved = db.get(JobRun,jid)
        checkpoint = json.loads(saved.checkpoint_json or "{}") if saved else {}
    row["run_id"] = row.get("run_id") or checkpoint.get("run_id")
    row["recoverable"] = bool(row["run_id"] and not active and status != "done")
    high_level = row.get("autopilot_stage") or row.get("phase") or ("planning" if active else "complete")
    row["progress"] = {
        "message": row.get("message") or "",
        "phase": high_level,
        "engine_phase": row.get("phase") or "planning",
        "done": int(row.get("done") or 0),
        "total": int(row.get("total") or 0),
        "sample": row.get("sample") or [],
        "sample_candidates": row.get("sample_candidates") or [],
        "strategy_allocation": row.get("strategy_allocation") or {},
        "proposal_count": int(row.get("proposal_count") or 0),
        "validated_count": int(row.get("validated_count") or 0),
        "survivor_count": int(row.get("survivor_count") or 0),
        "worker_total": int(row.get("worker_total") or 0),
        "worker_active": int(row.get("worker_active") or 0),
        "queued_configs": int(row.get("queued_configs") or 0),
        "inflight_configs": int(row.get("inflight_configs") or 0),
        "configs_succeeded": int(row.get("configs_succeeded") or 0),
        "configs_failed": int(row.get("configs_failed") or 0),
        "throughput_per_min": row.get("throughput_per_min"),
        "context_pairs_used": int(row.get("context_pairs_used") or 0),
        "context_pairs_available": int(row.get("context_pairs_available") or 0),
    }
    return row


@router.post("/jobs/{jid}/cancel")
def cancel(jid: str):
    return {"cancelled": jobs.cancel(jid)}
