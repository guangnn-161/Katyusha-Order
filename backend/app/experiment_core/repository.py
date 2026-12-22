from __future__ import annotations

import json
import math
import re
import time
import uuid
from typing import Any

from sqlalchemy import desc

from app.db import models as M
from app.db.base import SessionLocal
from .identity import (candidate_fingerprint, canonical_expression, configuration_fingerprint,
                       stable_json, trial_fingerprint)
from .dna import DNA_VERSION, build_alpha_dna


def _loads(text: str, default):
    try: return json.loads(text or "")
    except Exception: return default


def audit(event_type: str, *, experiment_id: str = "", candidate: str = "", trial: str = "",
          trace_id: str = "", payload: dict | None = None, actor: str = "system") -> str:
    event_id=uuid.uuid4().hex
    with SessionLocal() as db:
        db.add(M.AuditEvent(event_id=event_id, trace_id=trace_id, experiment_id=experiment_id,
                            candidate_fingerprint=candidate, trial_fingerprint=trial,
                            actor=actor, event_type=event_type,
                            payload_json=stable_json(payload or {})))
        # mirror to the legacy audit table so old analytics sees new provenance too
        db.add(M.ResearchAudit(stage=event_type, experiment_id=experiment_id, fingerprint=candidate or trial,
                               payload_json=stable_json(payload or {}), request_count=0))
        db.commit()
    return event_id


def create_experiment(kind="research", title="", goal="", policy="balanced", budget=None, context=None) -> str:
    public_id=f"exp_{uuid.uuid4().hex[:16]}"
    with SessionLocal() as db:
        db.add(M.Experiment(public_id=public_id,kind=kind,title=title,goal=goal,policy=policy,
                            budget_json=stable_json(budget or {}),context_json=stable_json(context or {})))
        db.commit()
    audit("experiment.created",experiment_id=public_id,payload={"kind":kind,"policy":policy,"title":title})
    return public_id


def upsert_candidate(expression: str, *, grammar="regular-v1", semantic=None) -> tuple[str,str]:
    canonical=canonical_expression(expression); fp=candidate_fingerprint(expression,grammar=grammar); now=time.time()
    with SessionLocal() as db:
        row=db.query(M.Candidate).filter_by(fingerprint=fp).one_or_none()
        if row: row.last_seen=now; row.expression=expression
        else: db.add(M.Candidate(fingerprint=fp,grammar=grammar,canonical_expression=canonical,
                                 expression=expression,semantic_json=stable_json(semantic or {}),created_at=now,last_seen=now))
        db.commit()
    ensure_features(fp,canonical)
    ensure_alpha_dna(fp, expression, grammar=grammar)
    return fp,canonical


def structural_features(expression: str) -> tuple[dict,list[float]]:
    # Deliberately parser-agnostic features; canonical expression is used as stable input.
    ops=re.findall(r"\b([A-Za-z_]\w*)\s*\(",expression)
    fields=[x for x in re.findall(r"\b([A-Za-z_]\w*)\b",expression)
            if x not in ops and not x.lower() in {"true","false","nan","inf"} and not x in {"industry","subindustry","sector","market"}]
    ts=sum(1 for x in ops if x.startswith("ts_")); group=sum(1 for x in ops if x.startswith("group_")); vec=sum(1 for x in ops if x.startswith("vec_"))
    nums=[float(x) for x in re.findall(r"(?<![A-Za-z_])-?\d+(?:\.\d+)?",expression)]
    feat={"operator_count":len(ops),"unique_operators":len(set(ops)),"field_tokens":len(set(fields)),
          "ts_operators":ts,"group_operators":group,"vector_operators":vec,
          "numeric_literals":len(nums),"mean_abs_literal":sum(abs(x) for x in nums)/len(nums) if nums else 0.0,
          "length":len(expression),"negated":int(expression.lstrip().startswith("-"))}
    vector=[float(feat[k]) for k in ["operator_count","unique_operators","field_tokens","ts_operators","group_operators","vector_operators","numeric_literals","mean_abs_literal","length","negated"]]
    # rough scale normalization for distance models
    scales=[10,10,5,8,5,5,8,252,400,1]
    return feat,[min(5.0,v/s) for v,s in zip(vector,scales)]


def ensure_features(candidate_fp: str, canonical: str) -> None:
    feat,vec=structural_features(canonical)
    with SessionLocal() as db:
        if not db.query(M.CandidateFeature).filter_by(candidate_fingerprint=candidate_fp,version="structural-v1").first():
            db.add(M.CandidateFeature(candidate_fingerprint=candidate_fp,version="structural-v1",
                                      payload_json=stable_json(feat),vector_json=stable_json(vec)))
            db.commit()


def ensure_alpha_dna(candidate_fp: str, expression: str, *, grammar: str = "regular-v1") -> dict:
    payload, vector = build_alpha_dna(expression, grammar=grammar)
    with SessionLocal() as db:
        row = db.query(M.CandidateFeature).filter_by(candidate_fingerprint=candidate_fp, version=DNA_VERSION).one_or_none()
        if row is None:
            db.add(M.CandidateFeature(candidate_fingerprint=candidate_fp, version=DNA_VERSION,
                                      payload_json=stable_json(payload), vector_json=stable_json(vector)))
            db.commit()
        else:
            # DNA is derived from immutable canonical structure.  Do not rewrite the same payload on
            # every lookup; only repair a genuinely empty/partial legacy row.
            if not (row.payload_json or "").strip() or row.payload_json in {"{}", "null"}:
                row.payload_json = stable_json(payload)
                row.vector_json = stable_json(vector)
                db.commit()
    return {"payload": payload, "vector": vector}


def candidate_dna(fp: str) -> dict | None:
    with SessionLocal() as db:
        c = db.query(M.Candidate).filter_by(fingerprint=fp).one_or_none()
        if not c:
            return None
        row = db.query(M.CandidateFeature).filter_by(candidate_fingerprint=fp, version=DNA_VERSION).one_or_none()
        if row:
            return {"version": DNA_VERSION, "payload": _loads(row.payload_json, {}), "vector": _loads(row.vector_json, [])}
        expression, grammar = c.expression, c.grammar
    return {"version": DNA_VERSION, **ensure_alpha_dna(fp, expression, grammar=grammar)}


def lineage_graph(fp: str, *, depth: int = 3, direction: str = "both") -> dict | None:
    depth = max(0, min(int(depth), 12))
    direction = direction if direction in {"ancestors", "descendants", "both"} else "both"
    with SessionLocal() as db:
        root = db.query(M.Candidate).filter_by(fingerprint=fp).one_or_none()
        if not root:
            return None
        frontier = {fp}; seen = {fp}; edges = []
        for _ in range(depth):
            if not frontier:
                break
            conditions = []
            if direction in {"ancestors", "both"}:
                conditions.append(M.CandidateLineage.child_fingerprint.in_(frontier))
            if direction in {"descendants", "both"}:
                conditions.append(M.CandidateLineage.parent_fingerprint.in_(frontier))
            query = db.query(M.CandidateLineage)
            if len(conditions) == 2:
                from sqlalchemy import or_
                query = query.filter(or_(*conditions))
            elif conditions:
                query = query.filter(conditions[0])
            else:
                break
            rows = query.all()
            next_frontier = set()
            for row in rows:
                edge = {"parent": row.parent_fingerprint, "child": row.child_fingerprint, "strategy": row.strategy,
                        "operation": row.operation, "experiment_id": row.experiment_id,
                        "payload": _loads(row.payload_json, {}), "created_at": row.created_at}
                key = (edge["parent"], edge["child"], row.event_fingerprint)
                if not any(x.get("_key") == key for x in edges):
                    edge["_key"] = key; edges.append(edge)
                for node_fp in (row.parent_fingerprint, row.child_fingerprint):
                    if node_fp and node_fp not in seen:
                        seen.add(node_fp); next_frontier.add(node_fp)
            frontier = next_frontier
        candidates = db.query(M.Candidate).filter(M.Candidate.fingerprint.in_(seen)).all() if seen else []
    for edge in edges:
        edge.pop("_key", None)
    nodes = []
    for c in candidates:
        dna = candidate_dna(c.fingerprint) or {}
        payload = dna.get("payload") or {}
        nodes.append({"fingerprint": c.fingerprint, "expression": c.expression, "grammar": c.grammar,
                      "family_fingerprint": payload.get("family_fingerprint", ""),
                      "operators": payload.get("operators", []), "fields": payload.get("fields", [])})
    return {"root": fp, "direction": direction, "depth": depth, "nodes": nodes, "edges": edges}


def family_peers(fp: str, *, limit: int = 100) -> dict | None:
    dna = candidate_dna(fp)
    if not dna:
        return None
    family = (dna.get("payload") or {}).get("family_fingerprint")
    if not family:
        return {"family_fingerprint": "", "peers": []}
    with SessionLocal() as db:
        candidates = db.query(M.Candidate).order_by(M.Candidate.last_seen.desc()).all()
    peers = []
    for c in candidates:
        item = candidate_dna(c.fingerprint)
        payload = (item or {}).get("payload") or {}
        if payload.get("family_fingerprint") == family:
            peers.append({"fingerprint": c.fingerprint, "expression": c.expression,
                          "fields": payload.get("fields", []), "likely_windows": payload.get("likely_windows", [])})
            if len(peers) >= max(1, min(int(limit), 1000)):
                break
    return {"family_fingerprint": family, "family_signature": (dna.get("payload") or {}).get("family_signature", ""), "peers": peers}


def record_model_run(kind:str, *, version:str="1", training_fingerprint:str="", calibration:dict|None=None, state:dict|None=None)->str:
    public_id=f"model_{uuid.uuid4().hex[:16]}"
    with SessionLocal() as db:
        db.add(M.ModelRun(public_id=public_id,kind=kind,version=version,training_fingerprint=training_fingerprint,
                          calibration_json=stable_json(calibration or {}),state_json=stable_json(state or {})))
        db.commit()
    audit("model.trained",payload={"model_run_id":public_id,"kind":kind,"version":version,
                                  "training_fingerprint":training_fingerprint,"calibration":calibration or {}})
    return public_id


def model_runs(limit:int=100)->list[dict]:
    with SessionLocal() as db:
        rows=db.query(M.ModelRun).order_by(M.ModelRun.created_at.desc()).limit(max(1,min(1000,int(limit)))).all()
    return [{"id":r.public_id,"kind":r.kind,"version":r.version,"training_fingerprint":r.training_fingerprint,
             "calibration":_loads(r.calibration_json,{}),"state":_loads(r.state_json,{}),"created_at":r.created_at} for r in rows]

def upsert_configuration(payload: dict) -> str:
    fp=configuration_fingerprint(payload)
    with SessionLocal() as db:
        if not db.query(M.Configuration).filter_by(fingerprint=fp).first():
            db.add(M.Configuration(fingerprint=fp,payload_json=stable_json(payload))); db.commit()
    return fp


def cached_trial(expression: str, configuration: dict) -> dict | None:
    fp=trial_fingerprint(expression,configuration)
    with SessionLocal() as db:
        row=db.query(M.Trial).filter_by(fingerprint=fp,status="done").one_or_none()
        if not row:return None
        out=_loads(row.result_json,{})
        return {**out,"trial_fingerprint":fp,"cache_hit":True,"alpha_id":row.alpha_id}


def cached_trials(items: list[tuple[str, dict]]) -> dict[str, dict]:
    """Bulk exact-cache lookup for simulation hot paths.

    The previous implementation opened one SQLAlchemy session/query per configuration.  Large
    simulation grids could therefore spend noticeable time doing local cache checks before BRAIN
    work even started.  Fingerprints are computed once, then looked up in bounded IN() chunks.
    """
    fingerprints=[trial_fingerprint(expr,cfg) for expr,cfg in items]
    if not fingerprints:
        return {}
    out: dict[str,dict] = {}
    with SessionLocal() as db:
        # Stay below conservative SQLite bind-variable limits on older runtimes.
        for start in range(0,len(fingerprints),500):
            chunk=fingerprints[start:start+500]
            rows=db.query(M.Trial).filter(M.Trial.fingerprint.in_(chunk),M.Trial.status=="done").all()
            for row in rows:
                result=_loads(row.result_json,{})
                out[row.fingerprint]={**result,"trial_fingerprint":row.fingerprint,"cache_hit":True,"alpha_id":row.alpha_id}
    return out


def record_trial(expression: str, configuration: dict, result: dict, *, experiment_id="", source="brain",
                 cache_hit=False, status="done", error_class="", error="", cost=1.0) -> str:
    """Persist one normalized trial in a single SQLite transaction.

    Older ACE versions opened/committed separate sessions for candidate, structural features, DNA,
    configuration, trial metrics and audit rows.  That multiplied writer lock traffic during large
    simulation batches.  The durable records are identical; they are now committed atomically.
    """
    grammar="regular-v1"
    canonical=canonical_expression(expression)
    cand=candidate_fingerprint(expression,grammar=grammar)
    cfg=configuration_fingerprint(configuration)
    fp=trial_fingerprint(expression,configuration)
    now=time.time()
    feature_payload,feature_vector=structural_features(canonical)
    dna_payload,dna_vector=build_alpha_dna(expression,grammar=grammar)
    audit_payload=stable_json({"source":source,"cache_hit":cache_hit,"cost":cost,"error_class":error_class})
    with SessionLocal() as db:
        candidate=db.query(M.Candidate).filter_by(fingerprint=cand).one_or_none()
        if candidate:
            candidate.last_seen=now;candidate.expression=expression
        else:
            db.add(M.Candidate(fingerprint=cand,grammar=grammar,canonical_expression=canonical,
                               expression=expression,semantic_json="{}",created_at=now,last_seen=now))
        config=db.query(M.Configuration).filter_by(fingerprint=cfg).one_or_none()
        if config is None:
            db.add(M.Configuration(fingerprint=cfg,payload_json=stable_json(configuration),created_at=now))

        existing_features={x.version:x for x in db.query(M.CandidateFeature).filter_by(candidate_fingerprint=cand).all()}
        if "structural-v1" not in existing_features:
            db.add(M.CandidateFeature(candidate_fingerprint=cand,version="structural-v1",
                                      payload_json=stable_json(feature_payload),vector_json=stable_json(feature_vector)))
        dna_row=existing_features.get(DNA_VERSION)
        if dna_row is None:
            db.add(M.CandidateFeature(candidate_fingerprint=cand,version=DNA_VERSION,
                                      payload_json=stable_json(dna_payload),vector_json=stable_json(dna_vector)))
        elif not (dna_row.payload_json or "").strip() or dna_row.payload_json in {"{}","null"}:
            dna_row.payload_json=stable_json(dna_payload);dna_row.vector_json=stable_json(dna_vector)

        row=db.query(M.Trial).filter_by(fingerprint=fp).one_or_none()
        if row:
            row.experiment_id=experiment_id or row.experiment_id;row.status=status
            row.alpha_id=str(result.get("alpha_id") or row.alpha_id or "")
            row.source=source;row.cache_hit=bool(cache_hit);row.cost=float(cost)
            row.error_class=error_class;row.error=error;row.result_json=stable_json(result);row.updated_at=now
        else:
            db.add(M.Trial(fingerprint=fp,experiment_id=experiment_id,candidate_fingerprint=cand,
                           configuration_fingerprint=cfg,status=status,alpha_id=str(result.get("alpha_id") or ""),
                           source=source,cache_hit=bool(cache_hit),cost=float(cost),error_class=error_class,error=error,
                           result_json=stable_json(result),created_at=now,updated_at=now))

        metric_values={k:result.get(k) for k in ["sharpe","fitness","turnover","returns","margin","drawdown","self_corr","prod_corr","powerpool_corr"]}
        wanted=[name for name,value in metric_values.items() if value is not None]
        existing_metrics={m.name:m for m in db.query(M.Metric).filter(
            M.Metric.trial_fingerprint==fp,M.Metric.source==source,M.Metric.name.in_(wanted or ["__none__"])).all()}
        for name in wanted:
            value=float(metric_values[name])
            metric=existing_metrics.get(name)
            if metric:metric.value=value
            else:db.add(M.Metric(trial_fingerprint=fp,name=name,value=value,source=source))

        event_type="trial.completed" if status=="done" else "trial.failed"
        event_id=uuid.uuid4().hex
        db.add(M.AuditEvent(event_id=event_id,experiment_id=experiment_id,candidate_fingerprint=cand,
                            trial_fingerprint=fp,actor="system",event_type=event_type,payload_json=audit_payload))
        db.add(M.ResearchAudit(stage=event_type,experiment_id=experiment_id,fingerprint=cand or fp,
                               payload_json=audit_payload,request_count=0))
        db.commit()
    return fp

def record_evidence(subject_fp:str,kind:str,value:dict,*,trial_fp="",status="available",context=None,assumptions=None,uncertainty=None):
    ctx=configuration_fingerprint(context or {}) if context else "global"; now=time.time()
    with SessionLocal() as db:
        row=db.query(M.Evidence).filter_by(subject_fingerprint=subject_fp,kind=kind,context_fingerprint=ctx).one_or_none()
        if row:
            row.status=status;row.value_json=stable_json(value);row.assumptions_json=stable_json(assumptions or {});row.uncertainty_json=stable_json(uncertainty or {});row.updated_at=now;row.trial_fingerprint=trial_fp or row.trial_fingerprint
        else:
            db.add(M.Evidence(subject_fingerprint=subject_fp,trial_fingerprint=trial_fp,kind=kind,status=status,
                              context_fingerprint=ctx,value_json=stable_json(value),assumptions_json=stable_json(assumptions or {}),
                              uncertainty_json=stable_json(uncertainty or {}),created_at=now,updated_at=now))
        db.commit()
    audit("evidence.recorded",candidate=subject_fp,trial=trial_fp,payload={"kind":kind,"status":status})


def lineage(child_expression:str,parent_expression:str="",*,experiment_id="",strategy="",operation="",payload=None):
    child,_=upsert_candidate(child_expression); parent=""
    if parent_expression: parent,_=upsert_candidate(parent_expression)
    event_fp=__import__('hashlib').sha256(stable_json({"child":child,"parent":parent,"strategy":strategy,"operation":operation,"payload":payload or {}}).encode()).hexdigest()
    with SessionLocal() as db:
        if not db.query(M.CandidateLineage).filter_by(parent_fingerprint=parent,child_fingerprint=child,event_fingerprint=event_fp).first():
            db.add(M.CandidateLineage(experiment_id=experiment_id,parent_fingerprint=parent,child_fingerprint=child,
                                      strategy=strategy,operation=operation,event_fingerprint=event_fp,payload_json=stable_json(payload or {})))
            db.commit()
    audit("candidate.proposed",experiment_id=experiment_id,candidate=child,payload={"parent":parent,"strategy":strategy,"operation":operation})
    return child


def proposal(expression:str|None,*,include_id=False,experiment_id="",strategy="",accepted=False,reason="",payload=None,prompt_revision_id=0,provider="",model=""):
    fp=""
    if expression:
        try:fp,_=upsert_candidate(expression)
        except Exception:fp=""
    with SessionLocal() as db:
        event = M.ProposalEvent(experiment_id=experiment_id,candidate_fingerprint=fp,strategy=strategy,
                               prompt_revision_id=int(prompt_revision_id or 0),provider=provider,model=model,
                               accepted=bool(accepted),reason=reason,payload_json=stable_json(payload or {}))
        db.add(event)
        db.flush()
        proposal_id = event.id
        db.commit()
    audit("proposal.accepted" if accepted else "proposal.rejected",experiment_id=experiment_id,candidate=fp,
          payload={"strategy":strategy,"reason":reason})
    return (fp, proposal_id) if include_id else fp


def overview() -> dict:
    with SessionLocal() as db:
        counts={name:db.query(model).count() for name,model in {
            "experiments":M.Experiment,"candidates":M.Candidate,"trials":M.Trial,"evidence":M.Evidence,
            "proposals":M.ProposalEvent,"audit_events":M.AuditEvent,"jobs":M.JobRun,"optimizer_runs":M.OptimizerRun,
            "brain_calls":M.BrainCall}.items()}
        cache_hits=db.query(M.Trial).filter_by(cache_hit=True).count(); completed=db.query(M.Trial).filter_by(status="done").count()
        strategies={}
        for r in db.query(M.ProposalEvent.strategy,M.ProposalEvent.accepted).all():
            s=r[0] or "unknown"; d=strategies.setdefault(s,{"proposals":0,"accepted":0});d["proposals"]+=1;d["accepted"]+=int(bool(r[1]))
        for d in strategies.values():d["acceptance_rate"]=d["accepted"]/d["proposals"] if d["proposals"] else 0
        call_status={}
        for status,count in db.query(M.BrainCall.status,func.count(M.BrainCall.id)).group_by(M.BrainCall.status).all():call_status[status or "unknown"]=int(count)
        call_failures={}
        for klass,count in db.query(M.BrainCall.error_class,func.count(M.BrainCall.id)).filter(M.BrainCall.error_class!="").group_by(M.BrainCall.error_class).all():call_failures[klass]=int(count)
        return {**counts,"cache_hits":cache_hits,"completed_trials":completed,"cache_hit_rate":cache_hits/completed if completed else 0.0,
                "strategies":strategies,"brain_call_status":call_status,"brain_failure_classes":call_failures}


def candidate_dossier(fp:str)->dict|None:
    from .result_evidence import project_correlations
    with SessionLocal() as db:
        c=db.query(M.Candidate).filter_by(fingerprint=fp).one_or_none()
        if not c:return None
        trials=db.query(M.Trial).filter_by(candidate_fingerprint=fp).order_by(desc(M.Trial.created_at)).all()
        evidence=db.query(M.Evidence).filter_by(subject_fingerprint=fp).order_by(desc(M.Evidence.created_at)).all()
        evidence=project_correlations(db, trials, evidence)
        lineage_rows=db.query(M.CandidateLineage).filter((M.CandidateLineage.child_fingerprint==fp)|(M.CandidateLineage.parent_fingerprint==fp)).all()
        features=db.query(M.CandidateFeature).filter_by(candidate_fingerprint=fp).all()
        return {"fingerprint":fp,"expression":c.expression,"canonical_expression":c.canonical_expression,
                "semantic":_loads(c.semantic_json,{}),
                "trials":[{"fingerprint":x.fingerprint,"status":x.status,"alpha_id":x.alpha_id,"cache_hit":x.cache_hit,"cost":x.cost,"result":_loads(x.result_json,{})} for x in trials],
                "evidence":[{"kind":x.kind,"status":x.status,"value":_loads(x.value_json,{}),"uncertainty":_loads(x.uncertainty_json,{}),
                             "context_fingerprint":x.context_fingerprint,"trial_fingerprint":x.trial_fingerprint,
                             "updated_at":x.updated_at} for x in evidence],
                "lineage":[{"parent":x.parent_fingerprint,"child":x.child_fingerprint,"strategy":x.strategy,"operation":x.operation} for x in lineage_rows],
                "features":[{"version":x.version,"payload":_loads(x.payload_json,{}),"vector":_loads(x.vector_json,[])} for x in features]}



def trial_reproducibility(trial_fp:str)->dict|None:
    """Immutable reproduction capsule for one normalized trial.

    The capsule is descriptive and reconstructs a compatible request without mutating or re-running
    the original experiment.  Exact candidate/configuration/trial fingerprints remain the identity.
    """
    from app.core.config import get_settings
    with SessionLocal() as db:
        t=db.query(M.Trial).filter_by(fingerprint=str(trial_fp)).one_or_none()
        if not t:return None
        c=db.query(M.Candidate).filter_by(fingerprint=t.candidate_fingerprint).one_or_none()
        cfg=db.query(M.Configuration).filter_by(fingerprint=t.configuration_fingerprint).one_or_none()
        exp=db.query(M.Experiment).filter_by(public_id=t.experiment_id).one_or_none() if t.experiment_id else None
        metrics=db.query(M.Metric).filter_by(trial_fingerprint=t.fingerprint).all()
    configuration=_loads(cfg.payload_json,{}) if cfg else {}
    dna=candidate_dna(t.candidate_fingerprint) or {}
    result=_loads(t.result_json,{})
    return {"trial_fingerprint":t.fingerprint,"candidate_fingerprint":t.candidate_fingerprint,
            "configuration_fingerprint":t.configuration_fingerprint,"expression":c.expression if c else "",
            "grammar":c.grammar if c else "regular-v1","configuration":configuration,"status":t.status,
            "alpha_id":t.alpha_id,"source":t.source,"cache_hit":bool(t.cache_hit),"cost":t.cost,
            "result":result,"metrics":{x.name:x.value for x in metrics},"dna":dna.get("payload",{}),
            "experiment":{"id":t.experiment_id,"kind":exp.kind if exp else "","title":exp.title if exp else "","policy":exp.policy if exp else ""},
            "ace_version":get_settings().version,"created_at":t.created_at,"updated_at":t.updated_at,
            "reproduction_request":{"expression":c.expression if c else "","configuration":configuration,
                                    "cache_policy":"fresh","expected_trial_fingerprint":t.fingerprint},
            "note":"Reproduction capsule reconstructs the exact normalized expression/configuration identity. A fresh rerun can differ if the external BRAIN data/service state changed."}

def acquire_lease(fingerprint: str, owner: str, ttl_seconds: int = 900) -> bool:
    """Acquire a cross-job evaluation lease. Expired leases are reclaimed atomically enough for SQLite's single-writer model."""
    now=time.time(); expires=now+max(30,int(ttl_seconds))
    from sqlalchemy.exc import IntegrityError
    with SessionLocal() as db:
        row=db.query(M.EvaluationLease).filter_by(fingerprint=fingerprint).one_or_none()
        if row:
            # Leases are owned by the durable job trace id. If the owning job is no longer
            # active (error/done/interrupted/backend restart), reclaim immediately instead of
            # making a new simulation look stuck behind dead work. Legacy random owners have no
            # matching JobRun and are therefore safely treated as stale.
            owner_active=True
            owner_key=str(row.owner_job_id or "")
            # New simulation owners are durable 16-hex trace IDs. Legacy sim_* owners came from
            # older releases and cannot correspond to a live durable job after upgrade. Other
            # arbitrary owner strings retain the old TTL-only semantics (useful to external callers).
            is_trace=bool(re.fullmatch(r"[0-9a-f]{16}",owner_key))
            if is_trace:
                live=db.query(M.JobRun).filter_by(trace_id=owner_key).order_by(M.JobRun.created_at.desc()).first()
                owner_active=bool(live and live.status in {"queued","running","cancelling"})
            elif owner_key.startswith("sim_"):
                owner_active=False
            if float(row.expires_at or 0) <= now or row.owner_job_id == owner or not owner_active:
                row.owner_job_id=owner;row.acquired_at=now;row.expires_at=expires;db.commit();return True
            return False
        try:
            db.add(M.EvaluationLease(fingerprint=fingerprint,owner_job_id=owner,acquired_at=now,expires_at=expires));db.commit();return True
        except IntegrityError:
            db.rollback();return False


def release_lease(fingerprint: str, owner: str) -> None:
    with SessionLocal() as db:
        db.query(M.EvaluationLease).filter_by(fingerprint=fingerprint,owner_job_id=owner).delete();db.commit()


def prune_expired_leases() -> int:
    with SessionLocal() as db:
        n=int(db.query(M.EvaluationLease).filter(M.EvaluationLease.expires_at < time.time()).delete() or 0);db.commit();return n


def upsert_external_candidate(text: str, *, grammar: str, semantic: dict | None = None) -> tuple[str,str]:
    """Register a non-FastExpr research object (e.g. SuperAlpha selection+combo) in the same lineage kernel."""
    import hashlib
    canonical=" ".join(str(text or "").split())
    fp=hashlib.sha256((grammar+"\0"+canonical).encode("utf-8")).hexdigest(); now=time.time()
    with SessionLocal() as db:
        row=db.query(M.Candidate).filter_by(fingerprint=fp).one_or_none()
        if row: row.last_seen=now;row.expression=text
        else: db.add(M.Candidate(fingerprint=fp,grammar=grammar,canonical_expression=canonical,expression=text,
                                 semantic_json=stable_json(semantic or {}),created_at=now,last_seen=now))
        db.commit()
    return fp,canonical


def cached_external_trial(text: str, configuration: dict, *, grammar: str) -> dict | None:
    import hashlib
    cand,_=upsert_external_candidate(text,grammar=grammar); cfg=upsert_configuration(configuration)
    fp=hashlib.sha256((grammar+"\0"+cand+"\0"+cfg).encode()).hexdigest()
    with SessionLocal() as db:
        row=db.query(M.Trial).filter_by(fingerprint=fp,status="done").one_or_none()
        if not row:return None
        return {**_loads(row.result_json,{}),"trial_fingerprint":fp,"cache_hit":True,"alpha_id":row.alpha_id}


def record_external_trial(text: str, configuration: dict, result: dict, *, grammar: str, experiment_id="",
                          source="brain", cache_hit=False, status="done", cost=1.0) -> str:
    import hashlib
    cand,_=upsert_external_candidate(text,grammar=grammar); cfg=upsert_configuration(configuration)
    fp=hashlib.sha256((grammar+"\0"+cand+"\0"+cfg).encode()).hexdigest();now=time.time()
    with SessionLocal() as db:
        row=db.query(M.Trial).filter_by(fingerprint=fp).one_or_none()
        if not row:
            row=M.Trial(fingerprint=fp,experiment_id=experiment_id,candidate_fingerprint=cand,
                        configuration_fingerprint=cfg,status=status,source=source,created_at=now,updated_at=now)
            db.add(row)
        row.experiment_id=experiment_id or row.experiment_id;row.status=status;row.alpha_id=str(result.get("alpha_id") or row.alpha_id or "")
        row.cache_hit=bool(cache_hit);row.cost=float(cost);row.result_json=stable_json(result);row.updated_at=now
        for name in ("sharpe","fitness","turnover","self_corr","prod_corr","powerpool_corr"):
            value=result.get(name)
            if value is None:continue
            m=db.query(M.Metric).filter_by(trial_fingerprint=fp,name=name,source=source).one_or_none()
            if m:m.value=float(value)
            else:db.add(M.Metric(trial_fingerprint=fp,name=name,value=float(value),source=source))
        db.commit()
    audit("trial.completed" if status=="done" else "trial.failed",experiment_id=experiment_id,candidate=cand,trial=fp,
          payload={"source":source,"cache_hit":cache_hit,"cost":cost,"grammar":grammar})
    return fp


def regular_evidence(db, owner, grammar, expression, settings):
    """Only consume a completed, measured evaluation of this exact Regular payload."""
    from .identity import regular_identity
    key = regular_identity(owner, expression, grammar, settings)
    rows = db.query(M.SearchTrial).filter_by(owner=owner, fingerprint=key, status="done",
                                            source="brain").order_by(M.SearchTrial.id.desc())
    for row in rows:
        data = _loads(row.data_json, {})
        score = data.get("fitness")
        if (row.receipt and data.get("alpha_id") and type(score) in (int, float)
                and math.isfinite(score) and data.get("settings") == settings
                and data.get("grammar") == grammar and not data.get("error")
                and canonical_expression(data["expression"]) == canonical_expression(expression)):
            return data
    return None


def regular_lease(db, owner, fingerprint, run_id):
    """Caller holds BEGIN IMMEDIATE. An unresolved POST outlives worker/lease timeout."""
    return db.query(M.SearchTrial.id).filter(
        M.SearchTrial.owner == owner, M.SearchTrial.fingerprint == fingerprint,
        M.SearchTrial.run_id != run_id,
        M.SearchTrial.status.in_(("reserved", "sending", "pending", "unknown"))
    ).first() is None


# Native SuperAlpha evidence is private to SearchRun. Never read legacy ownerless Trial rows.
SUPER_KIND = "super-adaptive"
SUPER_GRAMMAR = "katyusha-super-v2"
SUPER_PENDING = {"sending", "accepted", "unknown"}


def super_identity(owner, selection, combo, settings):
    if not owner or not owner.strip() or not selection or not combo or not settings:
        raise ValueError("Incomplete SuperAlpha identity")
    # Preserve literals and boundaries between the two programs. The wire settings
    # include both selection controls and the optional correlation check.
    return configuration_fingerprint(
        dict(
            owner=owner,
            kind=SUPER_KIND,
            grammar=SUPER_GRAMMAR,
            selection=canonical_expression(selection),
            combo=canonical_expression(combo),
            settings=settings,
        )
    )


def super_trials(db, owner):
    if not owner:
        raise ValueError("Unknown SuperAlpha owner")
    return (
        db.query(M.SearchTrial)
        .join(M.SearchRun, M.SearchRun.run_id == M.SearchTrial.run_id)
        .filter(
            M.SearchTrial.owner == owner,
            M.SearchRun.owner == owner,
            M.SearchRun.kind == SUPER_KIND,
            M.SearchTrial.phase == SUPER_KIND,
        )
    )


def super_evidence(trial, owner):
    """Only a receipt and a complete native result may become a cache source."""
    data = _loads(trial.data_json, {})
    if (
        not owner
        or trial.owner != owner
        or trial.source != "brain"
        or trial.status != "done"
        or not trial.receipt
        or not data.get("alpha_id")
        or data.get("error")
        or not {"tests_failed", "self_corr", "prod_corr", "powerpool_corr"}.issubset(
            data
        )
        or data.get("grammar") != SUPER_GRAMMAR
        or not data.get("selection")
        or not data.get("combo")
        or not data.get("settings")
        or not all(
            type(data.get(k)) in (int, float) and math.isfinite(data[k])
            for k in ("fitness", "turnover", "sharpe")
        )
    ):
        return None
    if (
        super_identity(owner, data["selection"], data["combo"], data["settings"])
        == trial.fingerprint
    ):
        return data
    return None


def super_lease(db, owner, fingerprint):
    """Called inside BEGIN IMMEDIATE, in the same transaction as the intent."""
    trials = super_trials(db, owner).filter(M.SearchTrial.fingerprint == fingerprint)
    if trials.filter(M.SearchTrial.status.in_(SUPER_PENDING)).first():
        return "pending", None
    for trial in trials.filter(
        M.SearchTrial.status == "done", M.SearchTrial.source == "brain"
    ).order_by(M.SearchTrial.id.desc()):
        if super_evidence(trial, owner):
            return "cache", trial
    return "brain", None
