"""Persistent local background job controller.

The worker still uses lightweight local daemon threads, but job identity, progress, events,
heartbeats, results and failures are persisted in SQLite. A process restart therefore no longer
erases research history; interrupted jobs are marked recoverable and feature-specific resume
endpoints can restart them from their own checkpoints.
"""
from __future__ import annotations

import json
import threading
import time
import traceback
import uuid

_MEMORY_JOB_LIMIT = 64
_SUPER_KINDS = {"super", "super-adaptive", "super_suggest", "selection"}
_PROTECTED_KINDS = {"simulate", "batch-queue", "cross-region-sweep", "walk-forward", "evolution-study", "robustness-plan",
                    "super-adaptive", "research-controller", "catalog-sync", "catalog-global-category", "autopilot"}


class _KeepAwake:
    """Ask Windows not to sleep while long BRAIN work runs (overnight simulations used to stop
    when the PC slept). The display may still turn off. Released when the last such job ends."""

    def __init__(self) -> None:
        self._count = 0; self._lock = threading.Lock(); self._thread = None

    def _loop(self) -> None:
        # The execution-state flag belongs to the calling thread, so one helper thread resets the
        # system idle timer for as long as any protected job is active.
        import ctypes, sys
        ES_SYSTEM_REQUIRED = 0x00000001
        while True:
            with self._lock:
                if self._count <= 0:
                    self._thread = None
                    return
            try:
                if sys.platform == "win32":
                    ctypes.windll.kernel32.SetThreadExecutionState(ES_SYSTEM_REQUIRED)
            except Exception:
                pass
            time.sleep(30)

    def acquire(self) -> None:
        with self._lock:
            self._count += 1
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, daemon=True, name="ace-keep-awake")
                self._thread.start()

    def release(self) -> None:
        with self._lock:
            self._count = max(0, self._count - 1)

    @property
    def active(self) -> bool:
        return self._count > 0


_keep_awake = _KeepAwake()
_LOG_LIMIT = 100
_SNAPSHOT_INTERVAL = 1.5
_EVENT_INTERVAL = 5.0


class JobManager:
    def __init__(self) -> None:
        self._jobs: dict[str,dict] = {}; self._cancels: dict[str,threading.Event] = {}; self._lock=threading.Lock(); self._ready=False

    def _db_ready(self):
        if self._ready:return
        try:
            from app.db.base import init_db, SessionLocal
            from app.db import models as M
            init_db()
            now=time.time()
            with SessionLocal() as db:
                for row in db.query(M.JobRun).filter(M.JobRun.status.in_(["queued","running","cancelling"])).all():
                    row.status="interrupted"
                    resumable = row.kind != "super-adaptive"
                    if not resumable:
                        from app.db.models import SearchRun
                        run=db.query(SearchRun).filter_by(kind=row.kind,job_id=row.id,status="running").first()
                        if run:
                            run.status="interrupted"
                            run.checkpoint_json=json.dumps({"reason":"interrupted"})
                            run.updated_at=now
                    row.message=(
                        "Backend restarted; resume this AutoPilot experiment from its saved checkpoint."
                        if row.kind == "autopilot"
                        else "Adaptive Search interrupted. Inspect saved receipts before a new search."
                        if not resumable else "Backend restarted; this job can be resumed by its feature."
                    )
                    row.updated_at=now
                    db.add(M.JobEvent(job_id=row.id,seq=self._next_seq(db,M,row.id),level="warning",event_type="interrupted",
                                      payload_json=json.dumps({"reason":"process_restart","recoverable":resumable})))
                db.commit()
            self._ready=True
        except Exception:
            # Persistence must never prevent the application from starting.
            pass

    @staticmethod
    def _next_seq(db,M,jid):
        row=db.query(M.JobEvent).filter_by(job_id=jid).order_by(M.JobEvent.seq.desc()).first(); return int(row.seq+1 if row else 1)

    def _persist(self,jid:str,*,event_type:str|None=None,level="info",payload:dict|None=None,**fields):
        self._db_ready()
        try:
            from app.db.base import SessionLocal
            from app.db import models as M
            with SessionLocal() as db:
                row=db.get(M.JobRun,jid)
                if row:
                    for k,v in fields.items():
                        if hasattr(row,k):setattr(row,k,v)
                    row.updated_at=time.time();row.heartbeat_at=time.time()
                if event_type:
                    db.add(M.JobEvent(job_id=jid,seq=self._next_seq(db,M,jid),level=level,event_type=event_type,
                                      payload_json=json.dumps(payload or {},default=str)))
                db.commit()
        except Exception:
            pass

    def submit(self, kind: str, fn, *, checkpoint:dict|None=None, trace_id:str|None=None, job_id:str|None=None, local_only:bool=False) -> str:
        self._db_ready(); jid=job_id or uuid.uuid4().hex[:12]; trace_id=trace_id or uuid.uuid4().hex[:16]; ev=threading.Event(); now=time.time()
        job={"id":jid,"trace_id":trace_id,"kind":kind,"status":"running","message":"","total":0,"done":0,"result":None,"error":None,"trace":None,"created":now,"log":[]}
        if kind in _SUPER_KINDS:
            job["_super_owner"]=(checkpoint or {}).get("super_owner")
        # Capture identity before starting the thread. Never attribute delayed work
        # to whoever happens to be signed in when the job finishes.
        notification_owner = job.get("_super_owner")
        if kind not in _SUPER_KINDS:
            try:
                from app.brain.engine import cached_user_profile
                notification_owner = cached_user_profile().get("user_id")
            except Exception:
                notification_owner = None
        with self._lock:self._jobs[jid]=job;self._cancels[jid]=ev
        try:
            from app.db.base import SessionLocal
            from app.db import models as M
            with SessionLocal() as db:
                db.add(M.JobRun(id=jid,trace_id=trace_id,kind=kind,status="running",checkpoint_json=json.dumps(checkpoint or {}),created_at=now,updated_at=now,heartbeat_at=now));db.commit()
        except Exception:pass

        last_snapshot=[0.0]; last_event=[0.0]; last_phase=[""]
        def progress(message=None, log=None, total=None, done=None, checkpoint=None, **details):
            # UI progress is always updated in memory immediately. Durable SQLite writes are
            # deliberately coalesced so a fast simulation worker is never throttled by hundreds
            # of tiny progress transactions.
            with self._lock:
                if message is not None:job["message"]=message
                if total is not None:job["total"]=int(total)
                if done is not None:job["done"]=int(done)
                for key,value in details.items():
                    if key in {"generation","generation_total","target_candidates","generated_candidates","rejected_candidates","simulated_candidates","accepted_candidates","strategy","phase","category",
                                "batch_total","batch_complete","batch_active","batch_queued","batch_failed","longest_active_seconds",
                                "inflight_configs","queued_configs","worker_total","worker_active","configs_succeeded","configs_failed","configs_retried","configs_recovered",
                                "throughput_per_min","avg_batch_seconds","effective_batch_size","effective_concurrency","resource_profile","throttle_events","wave_count","retry_limit",
                                "run_id","configuration_budget","configurations_reserved","autopilot_stage","sample","sample_candidates","strategy_allocation","proposal_count","validated_count","survivor_count"}:job[key]=value
                if log is not None:
                    job["log"].append({"t":time.time(),"msg":str(log)[:500]});job["log"][:]=job["log"][-_LOG_LIMIT:]
                snapshot={"message":job.get("message", ""),"total":job.get("total",0),"done":job.get("done",0),"status":job.get("status","running")}
            now2=time.time(); phase=str(details.get("phase") or "")
            phase_changed=bool(phase and phase!=last_phase[0])
            need_snapshot=(now2-last_snapshot[0]>=_SNAPSHOT_INTERVAL) or phase_changed or checkpoint is not None
            need_event=phase_changed or (log is not None and now2-last_event[0]>=_EVENT_INTERVAL)
            if not need_snapshot and not need_event:
                return
            last_snapshot[0]=now2
            if checkpoint is not None:snapshot["checkpoint_json"]=json.dumps(checkpoint,default=str)
            event_type="progress" if need_event else None
            payload={"message":message,"log":str(log)[:500] if (log is not None and need_event) else None,"done":done,"total":total,**details}
            self._persist(jid,event_type=event_type,payload=payload,**snapshot)
            if need_event:last_event[0]=now2
            if phase_changed:last_phase[0]=phase

        held_awake=[False]
        def run():
            try:
                # Propagate the durable job trace into every BRAIN call made on this worker thread.
                try:
                    from app.brain import engine as _brain_engine
                    _brain_engine.set_trace_id(trace_id)
                except Exception:
                    pass
                last_session_check=[0.0]; protected=kind in _PROTECTED_KINDS and not local_only
                if protected:
                    _keep_awake.acquire(); held_awake[0]=True
                def guarded_cancel():
                    if protected and not ev.is_set() and time.time()-last_session_check[0]>=15:
                        last_session_check[0]=time.time()
                        try:
                            from app.brain.engine import session_status
                            state=session_status()
                            if not state.get("ok") or int(state.get("remaining") or 0)<600:
                                stamp=time.strftime("%H:%M")
                                with self._lock:job["stop_reason"]="session";job["stopped_at"]=time.time()
                                ev.set();progress(message=f"Paused at {stamp}: the BRAIN session expired or has under 10 minutes left. Log in, then Resume to finish the remaining work.",
                                                  log="session guard stopped this job below the 10-minute reserve")
                        except Exception:pass
                    return ev.is_set()
                res=fn(progress,guarded_cancel)
                if job.get("stop_reason") and isinstance(res,dict):
                    res={**res,"stopped_reason":job["stop_reason"],"stopped_at":job.get("stopped_at")}
                with self._lock:job["status"]="cancelled" if ev.is_set() else "done";job["result"]=res
                self._persist(jid,event_type=job["status"],payload={"result":res},status=job["status"],result_json=json.dumps(res,default=str))
            except Exception as e:
                tr=traceback.format_exc()
                with self._lock:job["status"]="error";job["error"]=str(e) or e.__class__.__name__;job["trace"]=tr
                self._persist(jid,event_type="error",level="error",payload={"error":job["error"]},status="error",error=job["error"])
            finally:
                if held_awake[0]:
                    _keep_awake.release()
                try:
                    from app.brain import engine as _brain_engine
                    _brain_engine.set_trace_id("")
                except Exception:
                    pass
                if notification_owner:
                    try:
                        from app.memetic.studio_telegram import notify_finished
                        state = job["status"]
                        result = job.get("result")
                        if state == "done" and isinstance(result,dict):
                            rows = result.get("batches")
                            parts = [result] + (rows if isinstance(rows,list) else [])
                            if any(isinstance(part,dict) and any(part.get(key) for key in (
                                "errors","error","failure_summary","reconcile_required","not_started","cancelled"
                            )) for part in parts):
                                state = "partial"
                        notify_finished(notification_owner,kind,jid,state,job["done"],job["total"])
                    except Exception:
                        import logging
                        logging.getLogger(__name__).warning("Job notification unavailable")
                self._prune_memory()
        threading.Thread(target=run,daemon=True,name=f"ace-job-{jid}").start();return jid

    def _prune_memory(self) -> None:
        """Keep only a small hot working set; durable history lives in SQLite."""
        with self._lock:
            terminal=[j for j in self._jobs.values() if j.get("status") not in {"running","queued","cancelling"}]
            terminal.sort(key=lambda x:float(x.get("created") or 0),reverse=True)
            keep={j.get("id") for j in terminal[:_MEMORY_JOB_LIMIT]}
            for old_id in [jid for jid,j in self._jobs.items() if j.get("status") not in {"running","queued","cancelling"} and jid not in keep]:
                self._jobs.pop(old_id,None);self._cancels.pop(old_id,None)

    def get(self,jid:str,*,super_owner=None)->dict:
        with self._lock:
            j=self._jobs.get(jid)
            if j:
                if j["kind"] in _SUPER_KINDS and (not super_owner or super_owner!=j.get("_super_owner")):
                    return {}
                d=dict(j);d.pop("_super_owner",None);d["log"]=list(j.get("log",[]));return d
        self._db_ready()
        try:
            from app.db.base import SessionLocal
            from app.db import models as M
            with SessionLocal() as db:
                row=db.get(M.JobRun,jid)
                if not row:return {}
                if row.kind in _SUPER_KINDS and (not super_owner or super_owner!=json.loads(row.checkpoint_json).get("super_owner")):
                    return {}
                events=db.query(M.JobEvent).filter_by(job_id=jid).order_by(M.JobEvent.seq.desc()).limit(_LOG_LIMIT).all()[::-1]
                try:result=json.loads(row.result_json or "null")
                except Exception:result=None
                return {"id":row.id,"trace_id":row.trace_id,"kind":row.kind,"status":row.status,"message":row.message,"total":row.total,"done":row.done,"result":result,"error":row.error or None,"created":row.created_at,"log":[{"t":e.created_at,"msg":(json.loads(e.payload_json or "{}").get("log") or json.loads(e.payload_json or "{}").get("message") or e.event_type)} for e in events]}
        except Exception:return {}


    def is_active(self,jid:str)->bool:
        """Return True only when this process still owns a live in-memory worker for the job."""
        with self._lock:
            job=self._jobs.get(jid)
            return bool(job and job.get("status") in {"running","cancelling"} and jid in self._cancels)

    def events(self,jid:str,after:int=0,limit:int=200)->list[dict]:
        self._db_ready()
        try:
            from app.db.base import SessionLocal
            from app.db import models as M
            with SessionLocal() as db:
                job=db.get(M.JobRun,jid)
                if not job or job.kind in _SUPER_KINDS:return []
                rows=db.query(M.JobEvent).filter(M.JobEvent.job_id==jid,M.JobEvent.seq>after).order_by(M.JobEvent.seq.asc()).limit(limit).all()
                out=[]
                for e in rows:
                    try:p=json.loads(e.payload_json or "{}")
                    except Exception:p={}
                    out.append({"seq":e.seq,"time":e.created_at,"level":e.level,"type":e.event_type,"payload":p})
                return out
        except Exception:return []

    def busy_for_login(self):
        """Authentication swaps the process-wide session, including SuperAlpha."""
        with self._lock:
            return any(jid in self._cancels and job["status"] in ("queued","running","cancelling")
                       for jid,job in self._jobs.items())

    def active_counts(self, owner: str) -> dict[tuple[str, str], int]:
        """Summarize this process's active work without returning job payloads."""
        counts: dict[tuple[str, str], int] = {}
        with self._lock:
            for jid, job in self._jobs.items():
                kind, state = job["kind"], job["status"]
                if jid not in self._cancels or state not in ("running", "cancelling"):
                    continue
                if kind in _SUPER_KINDS and (not owner or job.get("_super_owner") != owner):
                    continue
                key = (kind, state)
                counts[key] = counts.get(key, 0) + 1
        return counts

    def list_recent(self,limit:int=40)->list:
        self._db_ready(); items=[]
        try:
            from app.db.base import SessionLocal
            from app.db import models as M
            with SessionLocal() as db:
                rows=db.query(M.JobRun).order_by(M.JobRun.created_at.desc()).limit(max(limit*2,80)).all()
                items=[{"id":r.id,"trace_id":r.trace_id,"kind":r.kind,"status":r.status,"message":r.message,"total":r.total,"done":r.done,"created":r.created_at} for r in rows]
        except Exception:
            with self._lock:items=[{"id":j["id"],"kind":j["kind"],"status":j["status"],"message":j.get("message",""),"total":j.get("total",0),"done":j.get("done",0),"created":j.get("created",0)} for j in self._jobs.values()]
        items=[j for j in items if j["kind"] not in _SUPER_KINDS]
        items.sort(key=lambda j:(j["status"] not in {"running","queued"},-j["created"]));return items[:limit]

    def cancel(self,jid:str,*,super_owner=None,super_kind=None)->bool:
        with self._lock:
            ev=self._cancels.get(jid);job=self._jobs.get(jid)
            if not ev or not job or job["status"]!="running":return False
            if job["kind"] in _SUPER_KINDS and (not super_owner or super_owner!=job.get("_super_owner") or super_kind!=job["kind"]):return False
            ev.set();job["message"]="cancelling…";job["status"]="cancelling"
        self._persist(jid,event_type="cancelling",status="cancelling",message="cancelling…");return True

    def cancel_kinds(self,kinds:set[str],message:str)->list[str]:
        cancelled=[]
        with self._lock:
            for jid,job in self._jobs.items():
                if job.get("status")=="running" and job.get("kind") in kinds:
                    ev=self._cancels.get(jid)
                    if ev:ev.set();job["message"]=message;job["status"]="cancelling";cancelled.append(jid)
        for jid in cancelled:self._persist(jid,event_type="cancelling",status="cancelling",message=message)
        return cancelled

jobs=JobManager()
