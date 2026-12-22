"""Research OS P5 — revisioned hypothesis studio and durable research notebook.

This module deliberately separates three things:
1. speculative hypotheses suggested from field metadata,
2. implementation families that make those ideas executable, and
3. measured evidence from normalized ACE trials.

A hypothesis can evolve through revisions without rewriting old reasoning or presenting historical
association as proof of mechanism.
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter
from typing import Any

from sqlalchemy import func, select

from app.db.base import SessionLocal
from app.db import models as M
from app.experiment_core.design import experiment_design


def _loads(text: str, default):
    try:
        return json.loads(text or "")
    except Exception:
        return default


def _unique(values):
    return list(dict.fromkeys(x for x in values if x not in (None, "")))


def _context_field_ids(context: dict) -> list[str]:
    rows = context.get("fields") or context.get("field_ids") or []
    out=[]
    for x in rows:
        out.append(str(x.get("id") or x.get("field_id") or "") if isinstance(x,dict) else str(x or ""))
    return _unique(out)


def _context_dataset_ids(context: dict) -> list[str]:
    rows=context.get("dataset_ids") or context.get("datasets") or context.get("dataset_names") or []
    return _unique(str(x.get("id") or x.get("dataset_id") or "") if isinstance(x,dict) else str(x or "") for x in rows)


def _field_metadata(fields: list[dict] | list[str]) -> list[dict]:
    supplied={}
    ids=[]
    for f in fields or []:
        if isinstance(f,dict):
            fid=str(f.get("id") or f.get("field_id") or "").strip();
            if fid: supplied[fid]=f; ids.append(fid)
        else:
            fid=str(f or "").strip();
            if fid: ids.append(fid)
    ids=_unique(ids)
    if not ids:return []
    with SessionLocal() as db:
        concepts={x.field_id:x for x in db.scalars(select(M.FieldConcept).where(M.FieldConcept.field_id.in_(ids))).all()}
    out=[]
    for fid in ids:
        s=supplied.get(fid,{}) ; c=concepts.get(fid)
        out.append({
            "id":fid,
            "dataset_id":str(s.get("dataset_id") or (c.dataset_id if c else "")),
            "type":str(s.get("type") or (c.type if c else "MATRIX") or "MATRIX").upper(),
            "description":str(s.get("description") or (c.description if c else "")),
            "nature":str(s.get("nature") or (c.nature if c else "")),
            "prefix":str(s.get("prefix") or (c.prefix if c else "")),
        })
    return out


def _available_operators() -> set[str]:
    with SessionLocal() as db:
        rows=db.scalars(select(M.OperatorRef.name).where(M.OperatorRef.scope=="REGULAR")).all()
    return {str(x) for x in rows}


def _operator(preferred: str, fallback: str, available: set[str]) -> str:
    if not available:return preferred
    if preferred in available:return preferred
    return fallback if fallback in available else preferred


def implementation_families(hypothesis: dict, context: dict | None = None) -> list[dict]:
    """Create typed implementation *families*, not alleged winning expressions.

    Families preserve the hypothesis revision id upstream and give Generation a constrained design
    space. The skeletons are illustrative and still pass through Generation/validation before use.
    """
    context=context or {}
    fields=_field_metadata(context.get("fields") or _context_field_ids(context))
    available=_available_operators()
    horizon=max(2, min(252, int(next(iter(re.findall(r"\d+",str(hypothesis.get("horizon") or "20"))),"20"))))
    short=max(2,min(20,horizon//2 or 5)); long=max(short+1,min(252,horizon))
    rank=_operator("rank","zscore",available); tsrank=_operator("ts_rank","ts_zscore",available)
    delta=_operator("ts_delta","ts_mean",available); decay=_operator("ts_decay_linear","ts_mean",available)
    neutral=_operator("group_neutralize","group_rank",available)
    fam=[]
    for f in fields[:8]:
        fid=f["id"]; typ=f["type"]
        reducer=""
        if typ=="VECTOR": reducer=_operator("vec_avg","vec_sum",available)
        base=f"{reducer}({{{fid}}})" if reducer else f"{{{fid}}}"
        fam.extend([
            {"family":"level","label":f"Peer-relative level · {fid}","field_slots":[{"field_id":fid,"type":typ}],
             "operators":[reducer,rank],"windows":[],"skeleton":f"{rank}({base})",
             "rationale":"Tests whether the contemporaneous field level carries cross-sectional information.","status":"speculative"},
            {"family":"change","label":f"Recent change · {fid}","field_slots":[{"field_id":fid,"type":typ}],
             "operators":[reducer,delta,rank],"windows":[short,long],"skeleton":f"{rank}({delta}({base}, {short}))",
             "rationale":"Tests whether recent movement in the field matters more than its absolute level.","status":"speculative"},
            {"family":"persistence","label":f"Persistent state · {fid}","field_slots":[{"field_id":fid,"type":typ}],
             "operators":[reducer,decay,tsrank],"windows":[short,long],"skeleton":f"{tsrank}({decay}({base}, {long}), {long})",
             "rationale":"Tests whether persistent rather than one-day information is associated with the expected effect.","status":"speculative"},
            {"family":"peer_relative","label":f"Neutralized peer-relative · {fid}","field_slots":[{"field_id":fid,"type":typ}],
             "operators":[reducer,rank,neutral],"windows":[],"skeleton":f"{neutral}({rank}({base}), {{group}})",
             "rationale":"Tests whether the effect survives an economically justified peer comparison.","status":"speculative"},
        ])
    if len(fields)>=2:
        a,b=fields[0],fields[1]
        ra=_operator("vec_avg","vec_sum",available) if a["type"]=="VECTOR" else ""
        rb=_operator("vec_avg","vec_sum",available) if b["type"]=="VECTOR" else ""
        aa=f"{ra}({{{a['id']}}})" if ra else f"{{{a['id']}}}"; bb=f"{rb}({{{b['id']}}})" if rb else f"{{{b['id']}}}"
        subtract=_operator("subtract","add",available)
        add=_operator("add","subtract",available)
        multiply=_operator("multiply","add",available)
        fam.extend([
            {"family":"interaction","label":f"Cross-field contrast · {a['id']} × {b['id']}",
             "field_slots":[{"field_id":a["id"],"type":a["type"]},{"field_id":b["id"],"type":b["type"]}],
             "operators":[x for x in (ra,rb,rank,subtract) if x],"windows":[],
             "skeleton":f"{subtract}({rank}({aa}), {rank}({bb}))",
             "rationale":"Tests whether disagreement between the two selected inputs carries information beyond either one-field level.","status":"speculative"},
            {"family":"joint_state","label":f"Joint ranked state · {a['id']} + {b['id']}",
             "field_slots":[{"field_id":a["id"],"type":a["type"]},{"field_id":b["id"],"type":b["type"]}],
             "operators":[x for x in (ra,rb,rank,add) if x],"windows":[],
             "skeleton":f"{rank}({add}({rank}({aa}), {rank}({bb})))",
             "rationale":"Tests whether both inputs being jointly extreme defines a distinct cross-sectional state.","status":"speculative"},
            {"family":"relative_change","label":f"Relative recent change · {a['id']} × {b['id']}",
             "field_slots":[{"field_id":a["id"],"type":a["type"]},{"field_id":b["id"],"type":b["type"]}],
             "operators":[x for x in (ra,rb,delta,rank,subtract) if x],"windows":[short],
             "skeleton":f"{subtract}({rank}({delta}({aa}, {short})), {rank}({delta}({bb}, {short})))",
             "rationale":"Tests whether divergence in newly arriving information is more useful than a static level contrast.","status":"speculative"},
            {"family":"co_extreme","label":f"Co-extreme interaction · {a['id']} × {b['id']}",
             "field_slots":[{"field_id":a["id"],"type":a["type"]},{"field_id":b["id"],"type":b["type"]}],
             "operators":[x for x in (ra,rb,rank,multiply) if x],"windows":[],
             "skeleton":f"{rank}({multiply}({rank}({aa}), {rank}({bb})))",
             "rationale":"Tests whether simultaneous extremes in both inputs identify an interaction state rather than a simple additive effect.","status":"speculative"},
        ])
    if len(fields)>=3:
        selected=fields[:4]
        add=_operator("add","subtract",available); multiply=_operator("multiply","add",available)
        ranked=[]; changed=[]; reducers=[]
        slots=[]
        for f in selected:
            reducer=_operator("vec_avg","vec_sum",available) if f["type"]=="VECTOR" else ""
            base=f"{reducer}({{{f['id']}}})" if reducer else f"{{{f['id']}}}"
            ranked.append(f"{rank}({base})")
            changed.append(f"{rank}({delta}({base}, {short}))")
            reducers.append(reducer)
            slots.append({"field_id":f["id"],"type":f["type"]})
        def fold(op:str, values:list[str])->str:
            expr=values[0]
            for v in values[1:]: expr=f"{op}({expr}, {v})"
            return expr
        joint=fold(add,ranked); interaction=fold(multiply,ranked); change_joint=fold(add,changed)
        ids=" × ".join(f["id"] for f in selected)
        fam.extend([
            {"family":"higher_order_consensus","label":f"Higher-order consensus · {ids}","field_slots":slots,
             "operators":[x for x in reducers+[rank,add] if x],"windows":[],"skeleton":f"{rank}({joint})",
             "rationale":"Tests whether all selected inputs jointly define a cross-sectional state; every selected field is used explicitly.","status":"speculative"},
            {"family":"higher_order_interaction","label":f"Higher-order interaction · {ids}","field_slots":slots,
             "operators":[x for x in reducers+[rank,multiply] if x],"windows":[],"skeleton":f"{rank}({interaction})",
             "rationale":"Tests a genuine multi-way interaction among all selected inputs rather than a pairwise proxy.","status":"speculative"},
            {"family":"higher_order_change_consensus","label":f"Higher-order change consensus · {ids}","field_slots":slots,
             "operators":[x for x in reducers+[delta,rank,add] if x],"windows":[short],"skeleton":f"{rank}({change_joint})",
             "rationale":"Tests whether recent changes across every selected input jointly identify a distinct information state.","status":"speculative"},
        ])
    seen=set(); out=[]
    for x in fam:
        key=(x["family"],tuple(s["field_id"] for s in x["field_slots"]))
        if key in seen:continue
        seen.add(key); x["operators"]=[v for v in x["operators"] if v];out.append(x)
    return out[:24]


def suggest_hypotheses(fields: list[dict], context: dict | None = None, limit: int = 8) -> list[dict]:
    """Metadata-grounded, deterministic hypotheses. These are explicitly speculative."""
    context=context or {}; meta=_field_metadata(fields); out=[]
    for f in meta:
        label=(f.get("description") or f["id"]).strip().rstrip(".")
        if len(label)>180:label=label[:177]+"..."
        typ=f["type"]
        common={"source_fields":[f["id"]],"source_datasets":[f["dataset_id"]] if f["dataset_id"] else [],
                "evidence_status":"speculative_metadata_only","grounding":{"field_id":f["id"],"type":typ,"description":f.get("description","")}}
        if typ=="VECTOR":
            out.append({**common,"idea":f"Cross-sectional dispersion or concentration inside {label} may identify unusual positioning or heterogeneous underlying activity.",
                        "mechanism":"Vector-valued observations can contain information in their within-key distribution that is lost by a simple level aggregate.",
                        "sign":"unknown","horizon":"20","confidence":2,
                        "falsification":"Reject if multiple valid vector reducers and nearby horizons do not produce a stable directional relationship."})
        out.append({**common,"idea":f"Recent changes in {label} may contain incremental information about subsequent relative returns.",
                    "mechanism":"The change component can differ economically from the absolute level and may capture revisions, acceleration, or newly arriving information.",
                    "sign":"unknown","horizon":"20","confidence":2,
                    "falsification":"Reject if the effect disappears under nearby change windows, simple level baselines, or peer-relative controls."})
        out.append({**common,"idea":f"Persistent extreme values of {label} relative to comparable securities may be associated with future cross-sectional returns.",
                    "mechanism":"Persistence and peer-relative extremeness test whether the field reflects a durable state rather than a transient observation.",
                    "sign":"unknown","horizon":"40","confidence":2,
                    "falsification":"Reject if the relationship is isolated to one window, one neutralization choice, or one narrow period."})
    if len(meta)>=2:
        a,b=meta[0],meta[1]
        cross_dataset=bool(a.get("dataset_id") and b.get("dataset_id") and a.get("dataset_id")!=b.get("dataset_id"))
        pair_grounding={"field_ids":[a["id"],b["id"]],"dataset_ids":_unique([a.get("dataset_id"),b.get("dataset_id")]),
                        "relationship":"cross_dataset" if cross_dataset else "same_dataset"}
        out.append({"idea":f"The relative movement between {a['description'] or a['id']} and {b['description'] or b['id']} may be more informative than either input alone.",
                    "mechanism":"A cross-field contrast tests whether disagreement between separately observed information sources identifies a distinct economic state.",
                    "sign":"unknown","horizon":"20","confidence":1,
                    "falsification":"Reject if multi-field contrast families fail to add stability or separation versus both one-field baselines across nearby settings.",
                    "source_fields":[a["id"],b["id"]],"source_datasets":_unique([a["dataset_id"],b["dataset_id"]]),
                    "hypothesis_kind":"cross_dataset_interaction" if cross_dataset else "multi_field_interaction",
                    "evidence_status":"speculative_metadata_only","grounding":pair_grounding})
        out.append({"idea":f"A joint extreme state in {a['description'] or a['id']} and {b['description'] or b['id']} may identify securities where the two information sources reinforce or contradict one another.",
                    "mechanism":"Joint-state and relative-change implementations test complementarity without assuming either source is independently causal.",
                    "sign":"unknown","horizon":"40","confidence":1,
                    "falsification":"Reject if joint-state, co-extreme, and relative-change implementations do not retain evidence beyond the stronger one-field baseline.",
                    "source_fields":[a["id"],b["id"]],"source_datasets":_unique([a["dataset_id"],b["dataset_id"]]),
                    "hypothesis_kind":"cross_dataset_joint_state" if cross_dataset else "multi_field_joint_state",
                    "evidence_status":"speculative_metadata_only","grounding":pair_grounding})
    if len(meta)>=3:
        chosen=meta[:4]
        ids=[x["id"] for x in chosen]; datasets=_unique([x.get("dataset_id") for x in chosen])
        out.append({"idea":f"A joint higher-order state across {', '.join(ids)} may contain information that is not captured by any one-field or pairwise implementation.",
                    "mechanism":"The gated higher-order family requires every selected input to participate in the expression and tests whether multi-way agreement or interaction contains incremental cross-sectional information.",
                    "sign":"unknown","horizon":"40","confidence":1,
                    "falsification":"Reject if genuine all-field consensus/interaction/change families fail to improve stability or distinctiveness versus lower-order baselines across nearby settings.",
                    "source_fields":ids,"source_datasets":datasets,"hypothesis_kind":"higher_order_interaction",
                    "evidence_status":"speculative_metadata_only","grounding":{"field_ids":ids,"dataset_ids":datasets,"relationship":"higher_order_evidence_gated"}})
    return out[:max(1,min(int(limit),24))]


def _trial_evidence(field_ids: list[str], context: dict, limit: int = 250) -> dict:
    if not field_ids:return {"matched_trials":0,"explicit_passes":0,"explicit_failures":0,"recent":[]}
    region=str(context.get("region") or ""); delay=context.get("delay")
    with SessionLocal() as db:
        q=select(M.SimResult)
        if region:q=q.where(M.SimResult.region==region)
        if delay not in (None,""):q=q.where(M.SimResult.delay==int(delay))
        rows=db.scalars(q.order_by(M.SimResult.created_at.desc()).limit(5000)).all()
    matched=[]
    for row in rows:
        expr=row.expression or ""
        present=[fid for fid in field_ids if re.search(rf"(?<![A-Za-z0-9_]){re.escape(fid)}(?![A-Za-z0-9_])",expr)]
        if not present:continue
        matched.append({"expression":expr,"fields":present,"region":row.region,"delay":row.delay,"universe":row.universe,
                        "sharpe":row.sharpe,"fitness":row.fitness,"turnover":row.turnover,"passed_gate":bool(row.passed_gate),
                        "created_at":row.created_at})
        if len(matched)>=limit:break
    return {"matched_trials":len(matched),"explicit_passes":sum(1 for x in matched if x["passed_gate"]),
            "explicit_failures":sum(1 for x in matched if not x["passed_gate"]),"recent":matched[:20],
            "interpretation":"descriptive historical association only; not evidence that the stated mechanism caused performance"}


def create_revision(hypothesis_id: int, hypothesis: dict, context: dict | None = None, *, note: str = "", status: str = "draft") -> dict:
    context=context or {}
    fields=_context_field_ids(context) or [str(x) for x in hypothesis.get("source_fields",[]) if x]
    datasets=_context_dataset_ids(context) or [str(x) for x in hypothesis.get("source_datasets",[]) if x]
    if not fields and context.get("fields"):
        fields=_context_field_ids(context)
    families=implementation_families(hypothesis,{**context,"fields":context.get("fields") or fields})
    evidence=_trial_evidence(fields,context)
    assumptions=hypothesis.get("assumptions") or []
    if isinstance(assumptions,str):assumptions=[assumptions]
    with SessionLocal() as db:
        h=db.get(M.SavedHypothesis,int(hypothesis_id))
        if not h:raise ValueError("Unknown saved hypothesis")
        rev=(db.scalar(select(func.max(M.HypothesisRevision.revision)).where(M.HypothesisRevision.hypothesis_id==h.id)) or 0)+1
        row=M.HypothesisRevision(hypothesis_id=h.id,revision=rev,status=status or "draft",payload_json=json.dumps(hypothesis),
            statement=str(hypothesis.get("idea") or hypothesis.get("statement") or h.title),
            rationale=str(hypothesis.get("mechanism") or hypothesis.get("rationale") or ""),
            falsification=str(hypothesis.get("falsification") or ""),assumptions_json=json.dumps(assumptions),
            source_fields_json=json.dumps(fields),source_datasets_json=json.dumps(datasets),context_json=json.dumps(context),
            implementation_families_json="[]",evidence_json=json.dumps(evidence),note=note or "")
        db.add(row);db.flush()
        linked_families=[{**f,"hypothesis_id":h.id,"hypothesis_revision_id":row.id,"hypothesis_revision":rev} for f in families]
        row.implementation_families_json=json.dumps(linked_families)
        h.updated_at=time.time();db.commit();db.refresh(row)
        entry=M.NotebookEntry(kind="hypothesis_revision",title=f"Hypothesis #{h.id} · revision {rev}",body=row.statement,
                              hypothesis_id=h.id,hypothesis_revision_id=row.id,tags_json=json.dumps(["hypothesis","revision"]),context_json=json.dumps(context))
        db.add(entry);db.commit()
    return revision_dict(row)


def ensure_initial_revision(hypothesis_id: int, hypothesis: dict, context: dict | None = None) -> dict:
    with SessionLocal() as db:
        row=db.scalar(select(M.HypothesisRevision).where(M.HypothesisRevision.hypothesis_id==hypothesis_id).order_by(M.HypothesisRevision.revision.asc()).limit(1))
        if row:return revision_dict(row)
    return create_revision(hypothesis_id,hypothesis,context,status="active")


def revision_dict(r: M.HypothesisRevision) -> dict:
    return {"id":r.id,"hypothesis_id":r.hypothesis_id,"revision":r.revision,"created_at":r.created_at,"status":r.status,
            "hypothesis":_loads(r.payload_json,{}),"statement":r.statement,"rationale":r.rationale,"falsification":r.falsification,
            "assumptions":_loads(r.assumptions_json,[]),"source_fields":_loads(r.source_fields_json,[]),
            "source_datasets":_loads(r.source_datasets_json,[]),"context":_loads(r.context_json,{}),
            "implementation_families":_loads(r.implementation_families_json,[]),"evidence":_loads(r.evidence_json,{}),"note":r.note}


def list_revisions(hypothesis_id: int) -> list[dict]:
    with SessionLocal() as db:
        rows=db.scalars(select(M.HypothesisRevision).where(M.HypothesisRevision.hypothesis_id==hypothesis_id).order_by(M.HypothesisRevision.revision.desc())).all()
    return [revision_dict(x) for x in rows]


def refresh_revision_evidence(revision_id: int) -> dict:
    with SessionLocal() as db:
        row=db.get(M.HypothesisRevision,revision_id)
        if not row:raise ValueError("Unknown hypothesis revision")
        evidence=_trial_evidence(_loads(row.source_fields_json,[]),_loads(row.context_json,{}))
        row.evidence_json=json.dumps(evidence);db.commit();db.refresh(row)
        return revision_dict(row)


def create_notebook_entry(payload: dict) -> dict:
    title=str(payload.get("title") or "Research note").strip()[:500]
    body=str(payload.get("body") or "").strip()
    if not body:raise ValueError("Notebook entry body is required")
    tags=payload.get("tags") or []
    if isinstance(tags,str):tags=[x.strip() for x in tags.split(",") if x.strip()]
    context=dict(payload.get("context") or {})
    attachments=payload.get("attachments") or []
    links=payload.get("links") or []
    if not isinstance(attachments,list) or len(attachments)>20:raise ValueError("attachments must be a list of at most 20 references")
    if not isinstance(links,list) or len(links)>20:raise ValueError("links must be a list of at most 20 references")
    def clean_refs(rows):
        out=[]
        for item in rows:
            if not isinstance(item,dict):continue
            uri=str(item.get("uri") or item.get("ref") or "").strip()
            if not uri:continue
            out.append({"label":str(item.get("label") or item.get("name") or uri)[:500],"uri":uri[:4000],
                        "kind":str(item.get("kind") or "reference")[:100]})
        return out
    context["attachments"]=clean_refs(attachments);context["links"]=clean_refs(links)
    with SessionLocal() as db:
        row=M.NotebookEntry(kind=str(payload.get("kind") or "note"),title=title,body=body,
            hypothesis_id=int(payload.get("hypothesis_id") or 0),hypothesis_revision_id=int(payload.get("hypothesis_revision_id") or 0),
            experiment_id=str(payload.get("experiment_id") or ""),candidate_fingerprint=str(payload.get("candidate_fingerprint") or ""),
            evolution_run_id=int(payload.get("evolution_run_id") or 0),tags_json=json.dumps(tags),context_json=json.dumps(context))
        db.add(row);db.commit();db.refresh(row)
        return notebook_dict(row)


def notebook_dict(r: M.NotebookEntry) -> dict:
    context=_loads(r.context_json,{})
    return {"id":r.id,"created_at":r.created_at,"updated_at":r.updated_at,"kind":r.kind,"title":r.title,"body":r.body,
            "hypothesis_id":r.hypothesis_id,"hypothesis_revision_id":r.hypothesis_revision_id,"experiment_id":r.experiment_id,
            "candidate_fingerprint":r.candidate_fingerprint,"evolution_run_id":r.evolution_run_id,
            "tags":_loads(r.tags_json,[]),"context":context,"attachments":context.get("attachments",[]),"links":context.get("links",[])}


def list_notebook(*, limit: int=100, hypothesis_id: int=0, experiment_id: str="", candidate_fingerprint: str="") -> list[dict]:
    with SessionLocal() as db:
        q=select(M.NotebookEntry)
        if hypothesis_id:q=q.where(M.NotebookEntry.hypothesis_id==int(hypothesis_id))
        if experiment_id:q=q.where(M.NotebookEntry.experiment_id==experiment_id)
        if candidate_fingerprint:q=q.where(M.NotebookEntry.candidate_fingerprint==candidate_fingerprint)
        rows=db.scalars(q.order_by(M.NotebookEntry.created_at.desc()).limit(max(1,min(int(limit),1000)))).all()
    return [notebook_dict(x) for x in rows]


def delete_notebook_entry(entry_id: int) -> bool:
    with SessionLocal() as db:
        row=db.get(M.NotebookEntry,int(entry_id))
        if not row:return False
        db.delete(row);db.commit();return True


def studio_snapshot(hypothesis_id: int) -> dict:
    with SessionLocal() as db:
        h=db.get(M.SavedHypothesis,int(hypothesis_id))
        if not h:raise ValueError("Unknown saved hypothesis")
        hypothesis=_loads(h.payload_json,{}) ; context=_loads(h.context_json,{})
    revs=list_revisions(hypothesis_id)
    if not revs:revs=[ensure_initial_revision(hypothesis_id,hypothesis,context)]
    active_hypothesis=(revs[0].get("hypothesis") or hypothesis) if revs else hypothesis
    return {"hypothesis_id":hypothesis_id,"hypothesis":active_hypothesis,"saved_hypothesis":hypothesis,"context":context,"revisions":revs,
            "notebook":list_notebook(limit=100,hypothesis_id=hypothesis_id)}


def revision_decision_support(revision_id: int) -> dict:
    """Evidence-grounded decision support for one immutable hypothesis revision.

    This never rewrites the thesis or claims causality. It summarizes whether the currently linked
    measured trials justify collecting more evidence, retaining/refining the idea, or considering
    retirement. Thresholds are intentionally conservative and the raw basis is returned.
    """
    with SessionLocal() as db:
        row=db.get(M.HypothesisRevision,int(revision_id))
        if not row:raise ValueError("Unknown hypothesis revision")
        fields=_loads(row.source_fields_json,[]);context=_loads(row.context_json,{})
    evidence=_trial_evidence(fields,context,limit=500)
    recent=evidence.get("recent") or []
    passes=int(evidence.get("explicit_passes") or 0);fails=int(evidence.get("explicit_failures") or 0);explicit=passes+fails
    pass_rate=(passes/explicit) if explicit else None
    def mean_metric(name):
        vals=[]
        for x in recent:
            try:
                v=float(x.get(name))
                if v==v and abs(v)!=float("inf"):vals.append(v)
            except Exception:pass
        return sum(vals)/len(vals) if vals else None
    mean_fit=mean_metric("fitness");mean_sharpe=mean_metric("sharpe")
    universes=sorted({str(x.get("universe") or "") for x in recent if x.get("universe")})
    neutralizations=sorted({str(x.get("neutralization") or "") for x in recent if x.get("neutralization")})
    if explicit < 3:
        decision="collect_evidence"; confidence="low"
        rationale="Fewer than three explicit gate outcomes are linked to this revision."
    elif pass_rate is not None and pass_rate >= .60 and (mean_fit is None or mean_fit > 0):
        decision="retain_and_refine"; confidence="moderate" if explicit < 8 else "higher"
        rationale="The measured linked trials show repeated explicit gate retention; refine robustness rather than rewriting the mechanism."
    elif pass_rate is not None and pass_rate <= .20 and (mean_fit is None or mean_fit <= .5):
        decision="revise_or_retire"; confidence="moderate" if explicit < 8 else "higher"
        rationale="Repeated explicit gate failures provide evidence against the current implementation family in this context, not proof against the economic mechanism itself."
    else:
        decision="inconclusive"; confidence="low" if explicit < 6 else "moderate"
        rationale="Measured outcomes are mixed; the evidence does not support a decisive revision yet."
    next_actions=[]
    if explicit < 3:next_actions.append("Acquire at least three explicit measured outcomes before a strong decision.")
    if len(universes)<2:next_actions.append("Test a compatible neighboring universe if the hypothesis is intended to generalize beyond one universe.")
    if len(neutralizations)<2:next_actions.append("Test at least one nearby valid neutralization to separate peer-structure dependence from the core signal.")
    if decision in {"retain_and_refine","inconclusive"}:next_actions.append("Acquire decomposed sensitivity/robustness evidence for the strongest measured candidate family.")
    if decision=="revise_or_retire":next_actions.append("Compare one-field/alternative-family baselines before retiring the economic mechanism.")
    return {"revision_id":int(revision_id),"hypothesis_id":row.hypothesis_id,"decision":decision,"confidence":confidence,
            "rationale":rationale,"basis":{"matched_trials":int(evidence.get("matched_trials") or 0),"explicit_outcomes":explicit,
                "explicit_pass_rate":pass_rate,"mean_fitness_recent":mean_fit,"mean_sharpe_recent":mean_sharpe,
                "universes":universes,"neutralizations":neutralizations,"source_fields":fields,"context":context},
            "next_actions":next_actions,"policy":"Decision support is descriptive. ACE never rewrites speculative mechanism text into empirical fact and never auto-retires a hypothesis."}


def create_evidence_guided_revision(revision_id: int, *, decision: str, note: str = "") -> dict:
    """Create a user-authorized immutable status revision based on decision support.

    The hypothesis payload is copied unchanged. This records the research decision without allowing
    ACE to silently alter the thesis/rationale; users can edit the new revision separately if desired.
    """
    support=revision_decision_support(revision_id)
    allowed={"continue":"active","refine":"needs_revision","retire":"retired","inconclusive":"draft"}
    choice=str(decision or "").lower().strip()
    if choice not in allowed:raise ValueError("decision must be continue, refine, retire, or inconclusive")
    with SessionLocal() as db:
        row=db.get(M.HypothesisRevision,int(revision_id))
        if not row:raise ValueError("Unknown hypothesis revision")
        hypothesis=_loads(row.payload_json,{}) ; context=_loads(row.context_json,{})
    decision_note=(note.strip()+"\n" if note.strip() else "")+f"Evidence-guided decision: {choice}. Support state: {support['decision']} ({support['confidence']})."
    out=create_revision(support["hypothesis_id"],hypothesis,context,note=decision_note,status=allowed[choice])
    create_notebook_entry({"kind":"decision","title":f"Hypothesis #{support['hypothesis_id']} · {choice}",
                           "body":decision_note,"hypothesis_id":support["hypothesis_id"],"hypothesis_revision_id":out["id"],
                           "tags":["decision","evidence-guided"],"context":{"decision_support":support}})
    return {**out,"decision_support":support,"authorized_decision":choice}
