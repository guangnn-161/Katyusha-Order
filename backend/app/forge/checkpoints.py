"""AutoPilot checkpoints reuse the durable optimizer-run store in both editions."""
import json
import time
import uuid
from sqlalchemy import select, func
from app.db.base import SessionLocal
from app.db.models import OptimizerRun


def create(request):
    identity = "ap_" + uuid.uuid4().hex
    save(identity, {"request": request, "status": "ready", "rows": [], "stages": {}, "spent": 0})
    return identity


def save(identity, state):
    payload = json.dumps(state, default=str, allow_nan=False)
    with SessionLocal() as db:
        row = db.scalar(select(OptimizerRun).where(OptimizerRun.public_id == identity))
        if row is None:
            row = OptimizerRun(public_id=identity, strategy="autopilot", version="2")
            db.add(row)
        row.state_json = payload
        row.status = state.get("status", "running")
        row.seed = state.get("request", {}).get("seed", 731)
        row.budget = state.get("configuration_budget", 0)
        row.spent = state.get("spent", 0)
        row.updated_at = time.time()
        db.commit()


def load(identity):
    with SessionLocal() as db:
        payload = db.scalar(select(OptimizerRun.state_json).where(OptimizerRun.public_id == identity,
                                                 OptimizerRun.strategy == "autopilot"))
    if payload is None:
        raise ValueError("AutoPilot experiment not found")
    return json.loads(payload)


def result_snapshot(identity):
    with SessionLocal() as db:
        row = db.execute(select(OptimizerRun.status,
            func.json_extract(OptimizerRun.state_json, "$.result")).where(
            OptimizerRun.public_id == identity, OptimizerRun.strategy == "autopilot")).first()
    if row is None:
        raise ValueError("AutoPilot experiment not found")
    return {"status": row[0], "result": json.loads(row[1]) if row[1] else None}


def recent(limit=20):
    # History needs request metadata, not all candidates, evidence and PnL blobs.
    with SessionLocal() as db:
        rows = db.execute(select(OptimizerRun.public_id.label("id"), OptimizerRun.status,
            OptimizerRun.spent, OptimizerRun.budget, OptimizerRun.seed, OptimizerRun.updated_at,
            func.json_extract(OptimizerRun.state_json, "$.request").label("request"))
            .where(OptimizerRun.strategy == "autopilot")
            .order_by(OptimizerRun.id.desc()).limit(max(1, min(100, limit)))).mappings().all()
    return [{**r, "request": json.loads(r["request"] or "{}")} for r in rows]


def priors(arms, scope):
    priors = {a: {"success": 1., "failure": 1., "pulls": 0} for a in arms}
    with SessionLocal() as db:
        runs = db.scalars(select(OptimizerRun.state_json).where(OptimizerRun.strategy == "autopilot",
                    OptimizerRun.status == "done").order_by(OptimizerRun.id.desc()).limit(40)).all()
    for payload in runs:
        s = json.loads(payload)
        if s.get("scope") != scope:
            continue
        # Baseline-only outcomes: alternative settings must not bias generator priors.
        for row in s.get("rows", []):
            arm = s.get("sources", {}).get(row.get("expr"))
            if row.get("stage") != "baseline" or arm not in priors:
                continue
            p = priors[arm]; p["pulls"] += 1
            p["success" if row.get("passed") else "failure"] += 1
    return priors
