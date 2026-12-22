from __future__ import annotations

import json
import math
import re
from collections import defaultdict

from sqlalchemy import select

from app.db.base import SessionLocal
from app.db import models as M
from app.simulation import service as sim
from app.brain import engine
from . import repository as repo
from . import diagnostics as diag
from . import typed_ir
from . import regimes
from .planner import evidence_debt
from .statistics import block_bootstrap_mean_ci, probabilistic_sharpe, deflated_sharpe


def _loads(text, default):
    try:return json.loads(text or "")
    except Exception:return default


def _candidate_context(fp: str):
    with SessionLocal() as db:
        cand=db.query(M.Candidate).filter_by(fingerprint=fp).one_or_none()
        if not cand:return None
        trials=db.query(M.Trial).filter_by(candidate_fingerprint=fp,status="done").order_by(M.Trial.updated_at.desc()).all()
        best=None
        for t in trials:
            r=_loads(t.result_json,{})
            score=float(r.get("fitness") if r.get("fitness") is not None else -999)
            if best is None or score>best[0]:best=(score,t,r)
        if not best:return {"candidate":cand,"trial":None,"result":{},"config":{}}
        _,trial,result=best;cfg=db.query(M.Configuration).filter_by(fingerprint=trial.configuration_fingerprint).one_or_none()
        return {"candidate":cand,"trial":trial,"result":result,"config":_loads(cfg.payload_json,{}) if cfg else {}}


def _fields(expression: str) -> list[str]:
    with SessionLocal() as db:known={x[0] for x in db.query(M.FieldConcept.field_id).all()}
    return sorted(set(re.findall(r"\b[A-Za-z_]\w*\b",expression or "")) & known)


def _run(expression: str, cfg: dict, *, experiment_id: str="", progress=lambda **k:None,
         should_cancel=lambda:False, overrides: dict|None=None) -> dict:
    c={**cfg,**(overrides or {})}
    thresholds=sim.gate_thresholds(int(c.get("delay",1)))
    out=sim.run_simulation(expressions=[expression],region=c.get("region","USA"),delay=int(c.get("delay",1)),
        instrument=c.get("instrument","EQUITY"),universes=[c.get("universe","TOP3000")],
        neutralizations=[c.get("neutralization","INDUSTRY")],decay=int(c.get("decay",4) or 4),
        truncation=float(c.get("truncation",.08) or .08),test_period=c.get("test_period","P0Y0M0D"),
        pasteurization=c.get("pasteurization") or "ON",unit_handling=c.get("unit_handling") or "VERIFY",
        nan_handling=c.get("nan_handling") or "OFF",max_trade=c.get("max_trade") or "OFF",
        visualization=bool(c.get("visualization",False)),concurrency=1,limit_of_multi=10,max_turnover=.70,
        min_sharpe=thresholds["sharpe"],min_fitness=thresholds["fitness"],max_corr=.70,tag="",winner_tag="",
        winner_color="GREEN",tag_winners_above=999.0,check_submission=bool(c.get("check_submission",False)),
        get_pnl=bool(c.get("get_pnl",False)),get_stats=bool(c.get("get_stats",False)),experiment_id=experiment_id,
        reuse_cache=True, progress=progress,should_cancel=should_cancel,alpha_source="robustness")
    return out



def _lookback_variants(expression: str, limit: int = 6) -> list[dict]:
    """Generate local AST lookback perturbations without changing unrelated numeric constants."""
    try:
        nodes = typed_ir.collect(expression, [], [])
        root = typed_ir.V.parse(expression)
    except Exception:
        return []
    out=[];seen={expression}
    for item in nodes:
        node=item["node"]
        if not isinstance(node, typed_ir.V.Call) or not str(node.name).lower().startswith("ts_"):
            continue
        positional=[(i,a) for i,a in enumerate(node.args) if not isinstance(a,typed_ir.V.KwArg)]
        if len(positional)<2 or not isinstance(positional[1][1],typed_ir.V.Num) or not positional[1][1].is_int:
            continue
        argidx,num=positional[1]; old=int(num.value)
        for new in sorted({max(1,old//2), max(1,old-5), old+5, max(old+1,old*2)}):
            if new==old:continue
            call=typed_ir.copy.deepcopy(node)
            call.args[argidx]=typed_ir.V.Num(str(new))
            expr=typed_ir.serialize(typed_ir.replace(root,item["path"],call))
            if expr in seen:continue
            seen.add(expr);out.append({"expression":expr,"operator":node.name,"path":list(item["path"]),"old":old,"new":new})
            if len(out)>=limit:return out
    return out


def _matrix_row(result: dict, *, axis: str, setting: dict, expression: str, baseline_fitness) -> dict:
    fit=result.get("fitness")
    retention=(float(fit)/float(baseline_fitness)) if fit is not None and baseline_fitness not in (None,0) else None
    return {"axis":axis,"setting":setting,"expression":expression,"alpha_id":result.get("alpha_id"),
            "fitness":fit,"sharpe":result.get("sharpe"),"turnover":result.get("turnover"),
            "returns":result.get("returns"),"passed":result.get("passed"),"tests_failed":result.get("tests_failed"),
            "retention":retention,"cache_hit":bool(result.get("cache_hit"))}


def _latest_evidence(candidate_fp: str, kind: str) -> dict:
    with SessionLocal() as db:
        row=db.query(M.Evidence).filter_by(subject_fingerprint=candidate_fp,kind=kind).order_by(M.Evidence.updated_at.desc()).first()
        if not row:return {}
        return {"status":row.status,"value":_loads(row.value_json,{}),"assumptions":_loads(row.assumptions_json,{}),
                "uncertainty":_loads(row.uncertainty_json,{}),"updated_at":row.updated_at}


def _cached_yearly(alpha_id: str) -> tuple[list[dict], str]:
    if not alpha_id:return [],""
    with SessionLocal() as db:
        row=db.query(M.SimResult).filter_by(alpha_id=alpha_id).order_by(M.SimResult.created_at.desc()).first()
        if not row:return [],""
        evidence=_loads(row.evidence_json,{})
        cache=evidence.get("pnl_cache") or {}
        yearly=cache.get("yearly") or []
        return (yearly if isinstance(yearly,list) else []), ("local" if yearly else "")


def _store_yearly_cache(alpha_id: str, yearly: list[dict]):
    if not alpha_id:return
    with SessionLocal() as db:
        row=db.query(M.SimResult).filter_by(alpha_id=alpha_id).order_by(M.SimResult.created_at.desc()).first()
        if not row:return
        evidence=_loads(row.evidence_json,{})
        cache=evidence.get("pnl_cache") or {}
        cache["yearly"]=yearly
        evidence["pnl_cache"]=cache
        row.evidence_json=json.dumps(evidence,default=str);db.commit()

def _record_unavailable(fp: str, kind: str, reason: str, context=None):
    repo.record_evidence(fp,kind,{"reason":reason},status="unavailable",context=context or {},
                         assumptions={"prerequisite_missing":True})
    return {"kind":kind,"status":"unavailable","reason":reason,"fresh_calls":0,"cache_hits":0}


def execute_action(candidate_fp: str, kind: str, *, experiment_id: str="", max_fresh: int=999,
                   progress=lambda **k:None, should_cancel=lambda:False) -> dict:
    ctx=_candidate_context(candidate_fp)
    if not ctx or not ctx.get("trial"):
        return _record_unavailable(candidate_fp,kind,"candidate has no completed baseline trial")
    expression=ctx["candidate"].expression;cfg=ctx["config"];base=ctx["result"]
    exp_id=experiment_id or ctx["trial"].experiment_id
    if kind=="baseline":
        repo.record_evidence(candidate_fp,"baseline",base,trial_fp=ctx["trial"].fingerprint,status="available",context=cfg)
        return {"kind":kind,"status":"available","fresh_calls":0,"cache_hits":1,"value":base}
    if max_fresh<=0:return {"kind":kind,"status":"budget_exhausted","fresh_calls":0,"cache_hits":0}
    if kind=="ablation":
        with SessionLocal() as db:
            link=db.query(M.CandidateLineage).filter_by(child_fingerprint=candidate_fp).order_by(M.CandidateLineage.created_at.desc()).first()
            parent=db.query(M.Candidate).filter_by(fingerprint=link.parent_fingerprint).one_or_none() if link and link.parent_fingerprint else None
        if not parent:return _record_unavailable(candidate_fp,kind,"no direct parent is recorded",cfg)
        out=_run(parent.expression,cfg,experiment_id=exp_id,progress=progress,should_cancel=should_cancel)
        rows=out.get("results") or []
        if not rows:return _record_unavailable(candidate_fp,kind,"parent evaluation did not produce a result",cfg)
        p=rows[0];delta=(float(base.get("fitness") or 0)-float(p.get("fitness") or 0))
        value={"parent_fingerprint":link.parent_fingerprint,"parent":p,"child_fitness":base.get("fitness"),"fitness_delta":delta}
        repo.record_evidence(candidate_fp,kind,value,trial_fp=ctx["trial"].fingerprint,context=cfg)
        return {"kind":kind,"status":"available","fresh_calls":out.get("fresh_calls",0),"cache_hits":out.get("cache_hits",0),"value":value}
    if kind=="settings_sensitivity":
        variants=[]
        d=int(cfg.get("decay",4) or 4);t=float(cfg.get("truncation",.08) or .08)
        for o in ({"decay":max(0,d//2)},{"decay":max(d+1,d*2)},{"truncation":max(.01,round(t*.5,4))},{"truncation":min(.5,round(t*1.5,4))}):
            if len(variants)>=max_fresh:break
            out=_run(expression,cfg,experiment_id=exp_id,progress=progress,should_cancel=should_cancel,overrides=o)
            variants.extend([{**r,"variation":o,"fresh_calls":out.get("fresh_calls",0),"cache_hits":out.get("cache_hits",0)} for r in out.get("results",[])])
        if not variants:return _record_unavailable(candidate_fp,kind,"no sensitivity variant completed",cfg)
        fits=[float(x["fitness"]) for x in variants if x.get("fitness") is not None]
        base_fit=float(base.get("fitness") or 0);ret=[x/base_fit if base_fit else None for x in fits]
        value={"baseline_fitness":base.get("fitness"),"variants":variants,"fitness_min":min(fits) if fits else None,
               "fitness_max":max(fits) if fits else None,"fitness_mean":sum(fits)/len(fits) if fits else None,
               "retention_mean":sum(x for x in ret if x is not None)/len([x for x in ret if x is not None]) if any(x is not None for x in ret) else None}
        repo.record_evidence(candidate_fp,kind,value,context=cfg,uncertainty={"n":len(fits)})
        return {"kind":kind,"status":"available","fresh_calls":sum(x["fresh_calls"] for x in variants),"cache_hits":sum(x["cache_hits"] for x in variants),"value":value}
    if kind=="sensitivity_matrix":
        base_fit=base.get("fitness"); rows=[_matrix_row(base,axis="baseline",setting={"baseline":True},expression=expression,baseline_fitness=base_fit)]
        fresh=0;cache_hits=0;attempts=0
        d=max(0,int(cfg.get("decay",4) or 4));t=float(cfg.get("truncation",.08) or .08)
        decays=sorted({max(0,d//2),d,max(d+1,d*2)})
        truncs=sorted({max(.001,round(t*.5,4)),round(t,4),min(.5,round(t*1.5,4))})
        def evaluate(expr,axis,setting,overrides=None):
            nonlocal fresh,cache_hits,attempts
            if fresh>=max_fresh or attempts>=40 or should_cancel():return False
            attempts+=1
            out=_run(expr,cfg,experiment_id=exp_id,progress=progress,should_cancel=should_cancel,overrides=overrides or {})
            fresh+=int(out.get("fresh_calls",0));cache_hits+=int(out.get("cache_hits",0))
            for r in out.get("results",[])[:1]:rows.append(_matrix_row(r,axis=axis,setting=setting,expression=expr,baseline_fitness=base_fit))
            return True
        for dv in decays:
            for tv in truncs:
                if dv==d and abs(tv-t)<1e-12:continue
                if not evaluate(expression,"decay_truncation",{"decay":dv,"truncation":tv},{"decay":dv,"truncation":tv}):break
            if fresh>=max_fresh:break
        # Market axes are one-factor-at-a-time so the grid does not explode combinatorially.
        instrument=cfg.get("instrument") or "EQUITY";region=cfg.get("region") or "USA";delay=int(cfg.get("delay",1))
        try:universes=engine.valid_universes(instrument,region,delay)
        except Exception:universes=[]
        try:neuts=sorted(engine.valid_neutralizations(instrument,region,delay))
        except Exception:neuts=[]
        for universe in [x for x in universes if x!=cfg.get("universe")][:3]:
            if not evaluate(expression,"universe",{"universe":universe},{"universe":universe}):break
        for neutralization in [x for x in neuts if x!=cfg.get("neutralization")][:3]:
            if not evaluate(expression,"neutralization",{"neutralization":neutralization},{"neutralization":neutralization}):break
        for variant in _lookback_variants(expression,limit=4):
            if not evaluate(variant["expression"],"lookback",{"operator":variant["operator"],"path":variant["path"],"old":variant["old"],"new":variant["new"]}):break
        axes={}
        for row in rows:axes.setdefault(row["axis"],[]).append(row)
        measured=[x for x in rows if x.get("fitness") is not None]
        value={"baseline_fitness":base_fit,"baseline_configuration":cfg,"axes":axes,"cells":rows,
               "fitness_min":min((float(x["fitness"]) for x in measured),default=None),
               "fitness_max":max((float(x["fitness"]) for x in measured),default=None),
               "methodology":"local decay×truncation grid plus one-factor universe/neutralization/lookback perturbations; cache hits are free and fresh simulations obey the requested budget"}
        repo.record_evidence(candidate_fp,kind,value,trial_fp=ctx["trial"].fingerprint,context=cfg,uncertainty={"cells":len(rows),"fresh_calls":fresh})
        return {"kind":kind,"status":"available","fresh_calls":fresh,"cache_hits":cache_hits,"value":value}
    if kind=="market_regime_analysis":
        alpha_id=str(base.get("alpha_id") or ctx["trial"].alpha_id or "")
        if not alpha_id:return _record_unavailable(candidate_fp,kind,"baseline trial has no BRAIN alpha id",cfg)
        active=regimes.active_series(region=str(cfg.get("region") or ""),instrument=str(cfg.get("instrument") or "EQUITY"))
        if not active:return _record_unavailable(candidate_fp,kind,"no active independent market-regime benchmark is configured for this region",cfg)
        if max_fresh<=0:return {"kind":kind,"status":"budget_exhausted","fresh_calls":0,"cache_hits":0}
        value=regimes.analyze_alpha(alpha_id,region=str(cfg.get("region") or ""),instrument=str(cfg.get("instrument") or "EQUITY"),series_id=str(active.get("id") or ""),progress=progress)
        if value.get("status")!="available":return _record_unavailable(candidate_fp,kind,str(value.get("reason") or "independent market-regime analysis unavailable"),cfg)
        repo.record_evidence(candidate_fp,kind,value,trial_fp=ctx["trial"].fingerprint,context=cfg,
                             assumptions={"market_regime_labels":True,"independent_benchmark":True,"series_fingerprint":active.get("fingerprint"),"methodology_version":active.get("methodology_version")},
                             uncertainty={"overlap_observations":value.get("overlap_observations",0),"benchmark_id":active.get("benchmark_id")})
        return {"kind":kind,"status":"available","fresh_calls":1,"cache_hits":0,"value":value}
    if kind=="regime_analysis":
        alpha_id=str(base.get("alpha_id") or ctx["trial"].alpha_id or "")
        if not alpha_id:return _record_unavailable(candidate_fp,kind,"baseline trial has no BRAIN alpha id",cfg)
        yearly,source=_cached_yearly(alpha_id);fresh=0
        if not yearly and max_fresh>0:
            yearly=engine.alpha_yearly(alpha_id);source="brain";fresh=1
            if yearly:_store_yearly_cache(alpha_id,yearly)
        if not yearly:return _record_unavailable(candidate_fp,kind,"BRAIN yearly statistics are unavailable for this alpha",cfg)
        value=diag.temporal_regime_summary(yearly);value.update({"alpha_id":alpha_id,"source":source})
        repo.record_evidence(candidate_fp,kind,value,trial_fp=ctx["trial"].fingerprint,context=cfg,
                             assumptions={"market_regime_labels":False,"source":"BRAIN yearly alpha statistics"},uncertainty={"years":len(yearly)})
        return {"kind":kind,"status":"available","fresh_calls":fresh,"cache_hits":0 if fresh else 1,"value":value}
    if kind=="expression_debugger":
        structure=diag.expression_structure(candidate_fp)
        if not structure or structure.get("status")!="available":return _record_unavailable(candidate_fp,kind,"expression could not be parsed into the typed AST",cfg)
        evaluations=[{"path_text":"root","text":expression,"type":"SCALAR","source":"baseline","fitness":base.get("fitness"),"sharpe":base.get("sharpe"),"turnover":base.get("turnover"),"returns":base.get("returns"),"passed":base.get("passed")}]
        fresh=0;cache_hits=0;seen={expression}
        for node in structure.get("nodes",[]):
            text=str(node.get("text") or "")
            if not node.get("is_evaluable_subexpression") or not text or text in seen:continue
            if fresh>=max_fresh or should_cancel():break
            seen.add(text);out=_run(text,cfg,experiment_id=exp_id,progress=progress,should_cancel=should_cancel)
            fresh+=int(out.get("fresh_calls",0));cache_hits+=int(out.get("cache_hits",0))
            for r in out.get("results",[])[:1]:
                evaluations.append({"path_text":node.get("path_text"),"text":text,"type":node.get("type"),"source":"subexpression_simulation",
                                    "fitness":r.get("fitness"),"sharpe":r.get("sharpe"),"turnover":r.get("turnover"),"returns":r.get("returns"),"passed":r.get("passed"),"cache_hit":bool(r.get("cache_hit"))})
        value={"structure":structure,"evaluations":evaluations,
               "methodology":"typed AST plus standalone BRAIN simulations for eligible scalar subexpressions; these are not direct observations of hidden intermediate node values"}
        repo.record_evidence(candidate_fp,kind,value,trial_fp=ctx["trial"].fingerprint,context=cfg,uncertainty={"evaluated_nodes":len(evaluations)})
        return {"kind":kind,"status":"available","fresh_calls":fresh,"cache_hits":cache_hits,"value":value}
    if kind=="temporal_holdout":
        periods=["P1Y0M0D","P2Y0M0D"]
        variants=[]
        for period in periods[:max_fresh]:
            out=_run(expression,cfg,experiment_id=exp_id,progress=progress,should_cancel=should_cancel,overrides={"test_period":period})
            variants.extend([{**r,"test_period":period,"fresh_calls":out.get("fresh_calls",0),"cache_hits":out.get("cache_hits",0)} for r in out.get("results",[])])
        if not variants:return _record_unavailable(candidate_fp,kind,"no temporal holdout result completed",cfg)
        value={"baseline":base,"holdouts":variants}
        repo.record_evidence(candidate_fp,kind,value,context=cfg,uncertainty={"n":len(variants)})
        return {"kind":kind,"status":"available","fresh_calls":sum(x["fresh_calls"] for x in variants),"cache_hits":sum(x["cache_hits"] for x in variants),"value":value}
    if kind in {"delay_transfer","region_transfer"}:
        fids=_fields(expression)
        if not fids:return _record_unavailable(candidate_fp,kind,"candidate fields are not present in the local catalog",cfg)
        with SessionLocal() as db:
            rows=db.scalars(select(M.FieldAvailability).where(M.FieldAvailability.field_id.in_(fids),M.FieldAvailability.available==True)).all()  # noqa:E712
        counts=defaultdict(set)
        for x in rows:
            if x.instrument!=(cfg.get("instrument") or "EQUITY"):continue
            counts[(x.region,x.delay,x.universe)].add(x.field_id)
        targets=[]
        for (region,delay,universe),present in counts.items():
            if set(fids)-present:continue
            if kind=="delay_transfer" and region==cfg.get("region") and int(delay)!=int(cfg.get("delay",1)):
                targets.append({"region":region,"delay":delay,"universe":universe})
            if kind=="region_transfer" and region!=cfg.get("region") and int(delay)==int(cfg.get("delay",1)):
                targets.append({"region":region,"delay":delay,"universe":universe})
        if not targets:return _record_unavailable(candidate_fp,kind,"no catalog context contains every required field",cfg)
        variants=[]
        for target in targets[:max_fresh]:
            out=_run(expression,cfg,experiment_id=exp_id,progress=progress,should_cancel=should_cancel,overrides=target)
            variants.extend([{**r,"target":target,"fresh_calls":out.get("fresh_calls",0),"cache_hits":out.get("cache_hits",0)} for r in out.get("results",[])])
        if not variants:return _record_unavailable(candidate_fp,kind,"transfer evaluations produced no result",cfg)
        value={"baseline":base,"transfers":variants}
        repo.record_evidence(candidate_fp,kind,value,context=cfg,uncertainty={"n":len(variants)})
        return {"kind":kind,"status":"available","fresh_calls":sum(x["fresh_calls"] for x in variants),"cache_hits":sum(x["cache_hits"] for x in variants),"value":value}
    if kind=="correlation":
        out=_run(expression,cfg,experiment_id=exp_id,progress=progress,should_cancel=should_cancel,overrides={"check_submission":True})
        rows=out.get("results") or []
        if not rows:return _record_unavailable(candidate_fp,kind,"submission/correlation evidence unavailable",cfg)
        r=rows[0];value={k:r.get(k) for k in ("self_corr","prod_corr","powerpool_corr","tests_failed","passed")}
        repo.record_evidence(candidate_fp,kind,value,context=cfg)
        return {"kind":kind,"status":"available","fresh_calls":out.get("fresh_calls",0),"cache_hits":out.get("cache_hits",0),"value":value}
    if kind=="pnl_statistics":
        # Scalar annual return is not a return history; never manufacture PSR/DSR/PBO from it.
        series=base.get("return_series") or base.get("pnl_series") or []
        if not isinstance(series,list) or len(series)<3:
            return _record_unavailable(candidate_fp,kind,"a time-series return/PnL history is required; scalar return is insufficient",cfg)
        sr=base.get("sharpe")
        value={"bootstrap":block_bootstrap_mean_ci(series),
               "probabilistic_sharpe":probabilistic_sharpe(sr,n=len(series)) if sr is not None else {"available":False,"reason":"no Sharpe"},
               "deflated_sharpe":deflated_sharpe(sr,n=len(series),trials=max(1,len(series))) if sr is not None else {"available":False,"reason":"no Sharpe"}}
        repo.record_evidence(candidate_fp,kind,value,context=cfg,assumptions={"series_source":"stored trial result"})
        return {"kind":kind,"status":"available","fresh_calls":0,"cache_hits":0,"value":value}
    return _record_unavailable(candidate_fp,kind,"unknown evidence kind",cfg)


def execute_plan(candidate_fp: str, *, fresh_budget: int=8, experiment_id: str="", progress=lambda **k:None,
                 should_cancel=lambda:False) -> dict:
    """Re-plan after every action; new evidence changes the next experiment. Cache hits are free."""
    budget=max(0,int(fresh_budget));spent=0;actions=[];guard=0
    while guard<32 and not should_cancel():
        guard+=1;debt=evidence_debt(candidate_fp)
        if not debt:break
        action=debt[0]
        # Do not start an action whose nominal fresh cost cannot fit, unless it is zero-cost.
        nominal=int(action.get("cost",0))
        if nominal>0 and spent>=budget:break
        remaining=max(0,budget-spent)
        result=execute_action(candidate_fp,action["kind"],experiment_id=experiment_id,max_fresh=remaining,
                              progress=progress,should_cancel=should_cancel)
        actions.append(result);spent+=int(result.get("fresh_calls",0))
        progress(total=budget,done=spent,message=f"robustness: {action['kind']} · {spent}/{budget} fresh calls")
        # unavailable evidence is terminal for that kind because evidence_debt only counts available; avoid retry loop.
        if result.get("status")=="unavailable":
            # planner should not repeatedly request a known unavailable prerequisite in this execution
            break
        if spent>=budget:break
    return {"candidate_fingerprint":candidate_fp,"fresh_budget":budget,"fresh_calls":spent,
            "cache_hits":sum(int(x.get("cache_hits",0)) for x in actions),"actions":actions,
            "remaining_evidence_debt":evidence_debt(candidate_fp),"cancelled":should_cancel()}

# ── Research OS P6 foundation: decomposed diagnostics ──────────────────────────────

def diagnostic_summary(candidate_fp: str) -> dict | None:
    """Return a decomposed robustness/failure view without manufacturing a single score.

    Missing evidence remains missing; API/runtime failures remain distinct from explicit BRAIN gate
    failures; sensitivity observations are reported as measurements rather than labeled success/fail
    unless BRAIN itself supplied that verdict.
    """
    ctx=_candidate_context(candidate_fp)
    if not ctx:return None
    with SessionLocal() as db:
        trials=db.query(M.Trial).filter_by(candidate_fingerprint=candidate_fp).order_by(M.Trial.updated_at.desc()).all()
        ev=db.query(M.Evidence).filter_by(subject_fingerprint=candidate_fp).order_by(M.Evidence.updated_at.desc()).all()
        from .result_evidence import project_correlations
        ev=project_correlations(db, trials, ev)
    evidence={}
    for row in ev:
        evidence.setdefault(row.kind,[]).append({
            "status":row.status,"value":_loads(row.value_json,{}),"assumptions":_loads(row.assumptions_json,{}),
            "uncertainty":_loads(row.uncertainty_json,{}),"trial_fingerprint":row.trial_fingerprint,
            "context_fingerprint":row.context_fingerprint,"updated_at":row.updated_at,
        })
    latest=ctx.get("result") or {}
    explicit_gate=[]
    raw=latest.get("gate_reasons") or latest.get("tests_failed") or []
    if isinstance(raw,str):
        explicit_gate=[raw] if raw else []
    elif isinstance(raw,list): explicit_gate=[str(x) for x in raw]
    elif isinstance(raw,(int,float)) and raw:
        explicit_gate=[f"BRAIN reported {int(raw)} failed gate check(s); names unavailable in normalized result"]
    runtime=[]
    for t in trials:
        if t.status=="done":continue
        runtime.append({"trial_fingerprint":t.fingerprint,"status":t.status,"error_class":t.error_class,"error":t.error})
    required=["baseline","settings_sensitivity","temporal_holdout","correlation","ablation","delay_transfer","region_transfer","pnl_statistics"]
    matrix=[]
    for kind in required:
        rows=evidence.get(kind,[])
        if not rows:
            matrix.append({"kind":kind,"status":"missing","observations":[]})
        else:
            matrix.append({"kind":kind,"status":rows[0]["status"],"observations":rows})
    observations=[]
    sens=(evidence.get("settings_sensitivity") or [{}])[0].get("value",{}) if evidence.get("settings_sensitivity") else {}
    if sens:
        observations.append({"kind":"parameter_sensitivity","baseline_fitness":sens.get("baseline_fitness"),
                             "fitness_min":sens.get("fitness_min"),"fitness_mean":sens.get("fitness_mean"),
                             "fitness_max":sens.get("fitness_max"),"retention_mean":sens.get("retention_mean")})
    corr=(evidence.get("correlation") or [{}])[0].get("value",{}) if evidence.get("correlation") else {}
    if corr:
        observations.append({"kind":"correlation","self_corr":corr.get("self_corr"),"prod_corr":corr.get("prod_corr"),
                             "powerpool_corr":corr.get("powerpool_corr"),"tests_failed":corr.get("tests_failed"),"passed":corr.get("passed")})
    summary={
        "candidate_fingerprint":candidate_fp,
        "expression":ctx["candidate"].expression,
        "baseline":{"trial_fingerprint":ctx["trial"].fingerprint if ctx.get("trial") else "","result":latest,"configuration":ctx.get("config") or {}},
        "explicit_gate_failures":explicit_gate,
        "runtime_failures":runtime,
        "robustness_matrix":matrix,
        "observations":observations,
        "missing_evidence":[x["kind"] for x in matrix if x["status"]=="missing"],
        "evidence_debt":evidence_debt(candidate_fp),
        "interpretation_policy":"decomposed evidence only; missing evidence is not scored as zero and no aggregate robustness score is inferred",
    }
    sens=_latest_evidence(candidate_fp,"sensitivity_matrix")
    regime=_latest_evidence(candidate_fp,"regime_analysis")
    market_regime=_latest_evidence(candidate_fp,"market_regime_analysis")
    debugger=_latest_evidence(candidate_fp,"expression_debugger")
    summary["sensitivity_matrix"]={"status":sens.get("status"),**(sens.get("value") or {})} if sens else {}
    summary["regime_analysis"]={"status":regime.get("status"),**(regime.get("value") or {})} if regime else {}
    summary["market_regime_analysis"]={"status":market_regime.get("status"),**(market_regime.get("value") or {})} if market_regime else {}
    structural=diag.expression_structure(candidate_fp) or {}
    if debugger:
        summary["expression_debugger"]={"status":debugger.get("status"),**(debugger.get("value") or {})}
    else:
        summary["expression_debugger"]={"status":structural.get("status","missing"),"structure":structural,"evaluations":[]}
    summary["failure_analysis"]=diag.failure_analysis(summary)
    summary["decomposed_robustness"]=diag.robustness_matrix(summary)
    return summary
