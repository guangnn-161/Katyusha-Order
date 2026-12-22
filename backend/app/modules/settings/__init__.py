"""Settings module — API keys, LLM provider/model choice + live key test, and BRAIN login.

Reuses the studio key store (keys) and session manager (session_manager) via the brain
adapter, so v2 shares the exact same secrets file and session the user already has.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask
from pathlib import Path
import json
import time
import platform
from pydantic import BaseModel

from app.brain import engine  # noqa: F401 — loads the vendored engine + keys into env

import keys as keymgr          # noqa: E402
import session_manager as sm   # noqa: E402
import llm_providers as L      # noqa: E402

PREFIX = "/api/settings"
router = APIRouter()


def _storage_groups():
    from app.db import models as M
    return {
        "results": [M.SimResult, M.TransferCandidate, M.TransferStudy],
        "catalog": [M.CatalogSnapshot, M.CatalogSyncTask, M.CatalogSyncRun, M.FieldAvailability, M.FieldConcept,
                    M.DatasetAvailability, M.DatasetConcept, M.Field, M.Dataset],
        "research": [M.NotebookEntry, M.HypothesisRevision, M.SavedHypothesis, M.ResearchSession, M.ResearchCollection, M.ResearchDocument, M.ResearchChunk],
        "prompts": [M.PromptRevision, M.Prompt],
        "templates": [M.TemplateRevision, M.TemplateAsset],
        "evolution": [M.EvolutionIndividual, M.EvolutionRun],
        "account_footprint": [M.AccountAlphaSnapshot, M.AccountResearchSync],
        "experiment_kernel": [M.Experiment, M.CandidateLineage, M.Configuration, M.Trial, M.Metric, M.Evidence,
                              M.OptimizerRun, M.ProposalEvent, M.CandidateFeature, M.ModelRun, M.AuditEvent,
                              M.JobRun, M.JobEvent, M.EvaluationLease, M.BrainCall, M.Candidate],
        "usage_and_audit": [M.ResearchAudit, M.Usage],
        "operator_edits": [M.OperatorRef],
    }


@router.get("/storage")
def storage_inventory():
    from app.db.base import SessionLocal
    from app.core.config import get_settings
    db_path=Path(get_settings().db_path)
    with SessionLocal() as db:
        return {"groups": {name: sum(db.query(model).count() for model in models)
                           for name, models in _storage_groups().items()},
                "database_bytes":db_path.stat().st_size if db_path.exists() else 0}


@router.get("/storage/backup")
def storage_backup():
    """Create a transactionally consistent SQLite snapshot for download.

    Copying the live DB file directly can miss WAL state. SQLite's online backup API produces a
    self-contained snapshot while the app remains readable/writable. The temporary snapshot is
    removed after the response is sent.
    """
    import sqlite3, tempfile, os
    from app.core.config import get_settings
    path=Path(get_settings().db_path)
    if not path.exists(): raise HTTPException(404,"Local database does not exist.")
    fd,tmp=tempfile.mkstemp(prefix="ace-studio-backup-",suffix=".db")
    os.close(fd)
    try:
        src=sqlite3.connect(str(path),timeout=30)
        dst=sqlite3.connect(tmp)
        with dst: src.backup(dst)
        check=dst.execute("PRAGMA integrity_check").fetchone()
        dst.close();src.close()
        if not check or str(check[0]).lower()!="ok": raise RuntimeError("backup integrity check failed")
    except Exception:
        try: os.unlink(tmp)
        except OSError: pass
        raise
    return FileResponse(tmp,filename=f"ace-studio-backup-{int(time.time())}.db",background=BackgroundTask(lambda: Path(tmp).unlink(missing_ok=True)))


@router.post("/storage/maintain")
def storage_maintain():
    from app.db.base import engine as db_engine
    with db_engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA optimize")
        conn.exec_driver_sql("VACUUM")
    return {"optimized":True}


@router.delete("/storage/{group}")
def storage_clear(group: str):
    from app.db.base import SessionLocal
    models = _storage_groups().get(group)
    if not models: raise HTTPException(404, "Unknown local data group.")
    with SessionLocal() as db:
        deleted = sum(int(db.query(model).delete() or 0) for model in models)
        db.commit()
    return {"group": group, "deleted": deleted}


# ── research policy / privacy / retention / export ──────────────────────────────────

@router.get("/research-policy")
def research_policy():
    from app.core.research_policy import get_policy, presets
    return {"policy":get_policy(),"presets":presets()}


class PolicyReq(BaseModel):
    updates: dict = {}
    preset: str = ""


@router.post("/research-policy")
def set_research_policy(req: PolicyReq):
    from app.core.research_policy import set_policy, apply_preset
    try:
        policy=apply_preset(req.preset) if req.preset else set_policy(req.updates)
        if req.preset and req.updates: policy=set_policy(req.updates)
        return {"policy":policy}
    except ValueError as e: raise HTTPException(400,str(e))


@router.get("/data-classification")
def data_classification():
    return {"classes":{
        "credentials":{"sensitivity":"secret","storage":"external key/session stores","exported":False},
        "research_results":{"sensitivity":"private","storage":"SQLite","exported":True},
        "research_documents":{"sensitivity":"private","storage":"SQLite chunks","exported":True},
        "catalog_metadata":{"sensitivity":"local metadata","storage":"SQLite","exported":True},
        "audit_and_jobs":{"sensitivity":"private operational metadata","storage":"SQLite","exported":True},
        "brain_call_observability":{"sensitivity":"operational metadata only","storage":"SQLite without request/response payloads","exported":True},
        "logs":{"sensitivity":"potentially sensitive","storage":"local files","exported":"redacted only"},
    },"principle":"credentials/private signing material are never included in research exports or diagnostic bundles"}


def _model_rows(db, model, limit=200000):
    rows=db.query(model).limit(limit).all();out=[]
    for row in rows:
        item={}
        for c in row.__table__.columns:
            v=getattr(row,c.name)
            item[c.name]=v
        out.append(item)
    return out


@router.get("/export/research")
def export_research():
    from app.db.base import SessionLocal
    from app.db import models as M
    models=[M.Experiment,M.Candidate,M.CandidateLineage,M.Configuration,M.Trial,M.Metric,M.Evidence,M.OptimizerRun,
            M.ProposalEvent,M.CandidateFeature,M.ResearchSession,M.SavedHypothesis,M.HypothesisRevision,M.NotebookEntry,M.ResearchDocument,M.ResearchChunk,
            M.SimResult,M.TransferStudy,M.TransferCandidate]
    with SessionLocal() as db:
        payload={m.__tablename__:_model_rows(db,m) for m in models}
    return JSONResponse(payload,headers={"Content-Disposition":f'attachment; filename="ace-research-{int(time.time())}.json"'})


@router.get("/export/models")
def export_models():
    from app.db.base import SessionLocal
    from app.db import models as M
    with SessionLocal() as db:
        payload={"optimizer_runs":_model_rows(db,M.OptimizerRun),"model_runs":_model_rows(db,M.ModelRun),
                 "candidate_features":_model_rows(db,M.CandidateFeature),"proposal_events":_model_rows(db,M.ProposalEvent)}
    return JSONResponse(payload,headers={"Content-Disposition":f'attachment; filename="ace-model-state-{int(time.time())}.json"'})


@router.post("/retention/run")
def run_retention():
    from app.core.research_policy import get_policy
    from app.db.base import SessionLocal
    from app.db import models as M
    policy=get_policy();days=policy.get("retention_days",{});now=time.time();deleted={}
    groups={"jobs":[M.JobEvent,M.JobRun],"audit":[M.AuditEvent,M.ResearchAudit],
            "research":[M.NotebookEntry,M.HypothesisRevision,M.ResearchSession,M.SavedHypothesis,M.ResearchCollection],
            "results":[M.SimResult],"documents":[M.ResearchChunk,M.ResearchDocument]}
    with SessionLocal() as db:
        for name,models in groups.items():
            d=int(days.get(name,0) or 0)
            if d<=0:continue
            cutoff=now-d*86400;count=0
            for model in models:
                col=getattr(model,"created_at",None)
                if col is not None:count+=int(db.query(model).filter(col<cutoff).delete(synchronize_session=False) or 0)
            deleted[name]=count
        db.commit()
    return {"deleted":deleted,"policy_days":days,"note":"0 days means retain indefinitely; exact completed trials are preserved unless results retention is explicitly enabled"}


@router.get("/diagnostics")
def diagnostics():
    from app.core.redaction import redact_value, redact_text
    from app.core.research_policy import get_policy
    from app.experiment_core import repository
    from app.core.jobs import jobs
    from app.core.config import get_settings
    st=get_settings();payload={"app":{"name":st.app_name,"version":st.version},
        "runtime":{"python":platform.python_version(),"os":platform.platform()},
        "policy":get_policy(),"experiment_overview":repository.overview(),"jobs":jobs.list_recent(50),
        "storage":storage_inventory()}
    return redact_value(payload)


# ── API keys ─────────────────────────────────────────────────────────────────────────

def _public_key_status(status):
    return {name: {"set": entry.get("set") is True} for name, entry in status.items()}


@router.get("/keys")
def get_keys():
    return {"status": _public_key_status(keymgr.status())}


class KeysReq(BaseModel):
    updates: dict


@router.post("/keys")
def set_keys(req: KeysReq):
    return {"status": _public_key_status(keymgr.set_keys(req.updates))}


@router.post("/keys/clear")
def clear_keys():
    cleared = keymgr.set_keys({name: keymgr.CLEAR for name in {**keymgr.PROVIDERS, **keymgr.EXTRA}})
    return {"status": _public_key_status(cleared)}


@router.post("/keys/{provider}/delete")
def delete_key(provider: str):
    """Delete a single provider's stored API key."""
    return {"status": _public_key_status(keymgr.set_keys({provider: keymgr.CLEAR}))}


# ── providers / models ───────────────────────────────────────────────────────────────

@router.get("/providers")
def providers():
    pref = keymgr.get_preferred()
    return {"available": [p.name for p in L.all_available()], "preferred": pref,
            "used": [p.name for p in L.default_chain(pref)]}


class PreferReq(BaseModel):
    preferred: str = ""


@router.post("/providers")
def set_provider(req: PreferReq):
    keymgr.set_preferred(req.preferred)
    pref = keymgr.get_preferred()
    return {"available": [p.name for p in L.all_available()], "preferred": pref,
            "used": [p.name for p in L.default_chain(pref)]}


@router.get("/providers/{provider}/models")
def provider_models(provider: str, live: bool = True):
    if provider not in L.PROVIDER_KEY_ENV:
        raise HTTPException(404, f"unknown provider {provider!r}")
    current = L.provider_model(provider)
    default = L.provider_default(provider)
    models = L.list_models(provider) if live else list(dict.fromkeys(filter(None, (
        current, default, *L.PROVIDER_KNOWN_MODELS.get(provider, ()),
    ))))
    return {"provider": provider, "models": models, "current": current, "default": default}


class ModelReq(BaseModel):
    model: str = ""


@router.post("/providers/{provider}/model")
def set_provider_model(provider: str, req: ModelReq):
    if provider not in L.PROVIDER_KEY_ENV:
        raise HTTPException(404, f"unknown provider {provider!r}")
    model = req.model.strip()
    if provider == "openrouter" and model and not L.is_openrouter_free_model(model):
        raise HTTPException(422, "Choose OpenRouter Free Models Router or a :free model.")
    keymgr.set_provider_model(provider, model)
    return {"provider": provider, "current": L.provider_model(provider)}


@router.post("/providers/{provider}/test")
def provider_test(provider: str):
    tested = L.test_provider(provider)
    if tested.get("ok") is True:
        return {"ok": True, "provider": provider, "model": L.provider_model(provider)}
    return {"ok": False, "provider": provider, "error": "Không xác minh được kết nối provider."}


# ── BRAIN login (biometrics, two steps) ──────────────────────────────────────────────

class LoginReq(BaseModel):
    email: str | None = None
    password: str | None = None
    force: bool = False


@router.get("/login/status")
def login_status():
    return {"credentials_saved": sm.credentials_available()}


@router.post("/login/begin")
def login_begin(req: LoginReq):
    from app.memetic.runtime import regular_running
    # Guard against the classic footgun: re-logging in gives you a NEW BRAIN session and CANCELS the
    # current one, so any running simulation instantly starts failing with 401 "Incorrect
    # authentication credentials". Refuse while a task is running unless the caller forces it.
    if not req.force:
        from app.core.jobs import jobs
        running = [j for j in jobs.list_recent(200) if j.get("status") == "running"]
        if regular_running():
            running.append({"kind": "Memetic Regular"})
        if running:
            kinds = ", ".join(sorted({str(j.get("kind", "task")) for j in running}))
            return {"error": f"A background task is running ({len(running)}: {kinds}). Re-logging in now "
                             "starts a fresh BRAIN session and cancels this one, so the running task would "
                             "fail with authentication errors. Wait for it to finish (or stop it), then log "
                             "in. Use “Log in anyway” only if you accept losing the running task.",
                    "job_running": len(running)}
    from app.memetic.auth import web_login
    return web_login("begin",req.email,req.password)


@router.post("/login/complete")
def login_complete():
    from app.memetic.auth import web_login
    return web_login("verify")
