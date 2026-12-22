from __future__ import annotations

import json
from app.db import models as M
from app.db.base import SessionLocal
from .repository import candidate_dossier

EVIDENCE_LADDER = ["baseline","ablation","settings_sensitivity","sensitivity_matrix","temporal_holdout","delay_transfer","region_transfer","correlation","regime_analysis","market_regime_analysis","expression_debugger","pnl_statistics"]


def _candidate_latest_market(candidate_fp:str)->dict:
    with SessionLocal() as db:
        trial=db.query(M.Trial).filter_by(candidate_fingerprint=candidate_fp,status="done").order_by(M.Trial.updated_at.desc()).first()
        if not trial:return {}
        cfg=db.query(M.Configuration).filter_by(fingerprint=trial.configuration_fingerprint).one_or_none()
        return _safe_load(cfg.payload_json,{}) if cfg else {}


def evidence_debt(candidate_fp:str)->list[dict]:
    dossier=candidate_dossier(candidate_fp)
    if not dossier:return []
    have={e["kind"]:e for e in dossier["evidence"] if e.get("status")=="available"}
    trials=dossier["trials"]
    actions=[]
    if trials and "baseline" not in have: actions.append({"kind":"baseline","cost":0,"reason":"A completed trial can be promoted to baseline evidence."})
    if "ablation" not in have:actions.append({"kind":"ablation","cost":1,"reason":"Compare the candidate with its direct parent under identical settings."})
    if "settings_sensitivity" not in have and "sensitivity_matrix" not in have:actions.append({"kind":"settings_sensitivity","cost":3,"reason":"Test nearby decay/truncation settings."})
    if "sensitivity_matrix" not in have:actions.append({"kind":"sensitivity_matrix","cost":8,"reason":"Map a local decay/truncation grid plus nearby market and lookback settings."})
    if "temporal_holdout" not in have:actions.append({"kind":"temporal_holdout","cost":2,"reason":"Acquire independent temporal evidence."})
    if "delay_transfer" not in have:actions.append({"kind":"delay_transfer","cost":1,"reason":"Check D0/D1 retention where the market supports both."})
    if "region_transfer" not in have:actions.append({"kind":"region_transfer","cost":2,"reason":"Test mechanism transfer rather than one-market fit."})
    if "correlation" not in have:actions.append({"kind":"correlation","cost":1,"reason":"Measure redundancy against self/production/power-pool comparators."})
    if "regime_analysis" not in have:actions.append({"kind":"regime_analysis","cost":1,"reason":"Measure year-by-year temporal stability without inventing market-regime labels."})
    if "market_regime_analysis" not in have:
        cfg=_candidate_latest_market(candidate_fp)
        if cfg:
            try:
                from . import regimes
                src=regimes.active_series(region=str(cfg.get("region") or ""),instrument=str(cfg.get("instrument") or "EQUITY"))
            except Exception:src=None
            if src:actions.append({"kind":"market_regime_analysis","cost":1,"reason":"Measure alpha behavior against independently benchmarked market regimes using the active region source."})
    if "expression_debugger" not in have:actions.append({"kind":"expression_debugger","cost":4,"reason":"Evaluate eligible scalar AST subexpressions as standalone alphas to localize where signal quality enters or disappears."})
    if "pnl_statistics" not in have:actions.append({"kind":"pnl_statistics","cost":0,"reason":"Compute uncertainty statistics if a return/PnL history is available."})
    # Highest information per expected fresh call first.
    priority={"baseline":100,"ablation":95,"settings_sensitivity":85,"sensitivity_matrix":70,"temporal_holdout":90,"delay_transfer":75,"region_transfer":70,"correlation":80,"regime_analysis":78,"market_regime_analysis":82,"expression_debugger":55,"pnl_statistics":65}
    for a in actions:a["priority"]=priority[a["kind"]]/max(1,a["cost"])
    return sorted(actions,key=lambda x:x["priority"],reverse=True)


def next_best_actions(limit=20)->list[dict]:
    with SessionLocal() as db:
        # focus on candidates with completed trials, strongest fitness first
        rows=db.query(M.Trial).filter_by(status="done").all()
    best={}
    for t in rows:
        try:r=json.loads(t.result_json or "{}")
        except Exception:r={}
        score=float(r.get("fitness") or -999)
        old=best.get(t.candidate_fingerprint)
        if old is None or score>old:best[t.candidate_fingerprint]=score
    out=[]
    for fp,score in sorted(best.items(),key=lambda x:x[1],reverse=True)[:100]:
        for action in evidence_debt(fp):out.append({"candidate_fingerprint":fp,"fitness":score,**action})
    return sorted(out,key=lambda x:(x["priority"],x["fitness"]),reverse=True)[:limit]


def execute_research_plan(*, fresh_budget:int=10, action_limit:int=50, experiment_id:str="", progress=lambda **k:None, should_cancel=lambda:False)->dict:
    """Execute globally highest-value evidence acquisitions under a strict fresh-call budget.

    Cache hits are free. The plan is recomputed after each action so newly acquired evidence changes
    what ACE does next. An unavailable action is recorded but not retried in the same controller run.
    """
    from . import robustness
    fresh_budget=max(0,int(fresh_budget)); remaining=fresh_budget; attempted=set(); history=[]
    for step in range(max(1,int(action_limit))):
        if should_cancel():break
        actions=[a for a in next_best_actions(max(20,action_limit*2)) if (a["candidate_fingerprint"],a["kind"]) not in attempted]
        if not actions:break
        action=actions[0]; key=(action["candidate_fingerprint"],action["kind"]);attempted.add(key)
        progress(message=f"Acquiring {action['kind']} evidence",done=step,total=action_limit,
                 candidate=action["candidate_fingerprint"],fresh_budget_remaining=remaining)
        out=robustness.execute_action(action["candidate_fingerprint"],action["kind"],experiment_id=experiment_id,
                                      max_fresh=remaining,progress=progress,should_cancel=should_cancel)
        spent=max(0,int(out.get("fresh_calls",0) or 0)); remaining=max(0,remaining-spent)
        history.append({**action,"result":out,"fresh_spent":spent,"fresh_remaining":remaining})
        if remaining<=0:break
    return {"fresh_budget":fresh_budget,"fresh_spent":fresh_budget-remaining,"fresh_remaining":remaining,
            "actions_executed":len(history),"history":history,"cancelled":bool(should_cancel()),
            "next_actions":next_best_actions(20)}

# ── Research OS P10: bounded autonomous controller ────────────────────────────────

AUTONOMOUS_CONTROLLER_VERSION = "autonomous-controller-v3"
HYPOTHESIS_LOOP_VERSION = "hypothesis-loop-v2"
HYPOTHESIS_FAMILY_ARMS = ["level","change","persistence","peer_relative","interaction","joint_state","relative_change","co_extreme"]
AUTONOMOUS_STRATEGIES = ["llm","typed_grammar","enumeration","template","historical_neighbor","quality_diversity","surrogate"]


def _safe_load(text, default):
    try: return json.loads(text or "")
    except Exception: return default


def _candidate_contexts() -> dict[str, list[dict]]:
    with SessionLocal() as db:
        cfgs={x.fingerprint:_safe_load(x.payload_json,{}) for x in db.query(M.Configuration).all()}
        rows=db.query(M.Trial).filter_by(status="done").all()
    out={}
    for t in rows: out.setdefault(t.candidate_fingerprint,[]).append(cfgs.get(t.configuration_fingerprint,{}))
    return out


def _candidate_family_and_fields() -> dict[str,dict]:
    from .dna import DNA_VERSION
    with SessionLocal() as db:
        rows=db.query(M.CandidateFeature).filter_by(version=DNA_VERSION).all()
    out={}
    for r in rows:
        p=_safe_load(r.payload_json,{})
        out[r.candidate_fingerprint]={"family":p.get("family_fingerprint", ""),"fields":list(p.get("fields") or [])}
    return out


def next_best_actions_scoped(limit=50, *, region:str="", delay:int|None=None)->list[dict]:
    contexts=_candidate_contexts(); allowed=set()
    for fp,rows in contexts.items():
        for cfg in rows:
            if region and str(cfg.get("region") or "").upper()!=region.upper(): continue
            if delay is not None and cfg.get("delay") is not None and int(cfg.get("delay"))!=int(delay): continue
            allowed.add(fp);break
    base=next_best_actions(max(limit*4,100))
    if region or delay is not None: base=[x for x in base if x.get("candidate_fingerprint") in allowed]
    return base[:limit]


def proposal_strategy_state(*, region:str="", delay:int|None=None)->dict:
    """Descriptive downstream-yield state for proposal strategies.

    Region/delay scoping is applied through the normalized trial configuration linked to each
    proposal's candidate.  Acceptance alone earns only a small pseudo-count; measured passed
    trials carry more weight.  This is a prior for allocation, never a performance claim.
    """
    state={a:{"success":1.0,"failure":1.0,"proposals":0,"simulated":0,"passed":0} for a in AUTONOMOUS_STRATEGIES}
    with SessionLocal() as db:
        events=db.query(M.ProposalEvent).filter(M.ProposalEvent.strategy.in_(AUTONOMOUS_STRATEGIES)).all()
        trials=db.query(M.Trial).filter_by(status="done").all()
        cfgs={x.fingerprint:_safe_load(x.payload_json,{}) for x in db.query(M.Configuration).all()}
    trial_by={}
    for t in trials:
        cfg=cfgs.get(t.configuration_fingerprint,{})
        if region and str(cfg.get("region") or "").upper()!=region.upper(): continue
        if delay is not None and cfg.get("delay") is not None and int(cfg.get("delay"))!=int(delay): continue
        trial_by.setdefault(t.candidate_fingerprint,[]).append(t)
    for e in events:
        st=state[e.strategy]; st["proposals"]+=1
        if e.accepted: st["success"]+=.20
        else: st["failure"]+=.25
        seen=trial_by.get(e.candidate_fingerprint,[])
        if not seen: continue
        st["simulated"]+=1
        latest=sorted(seen,key=lambda x:x.updated_at,reverse=True)[0]
        result=_safe_load(latest.result_json,{})
        gate=result.get("passed_gate",result.get("passed"))
        if gate is True: st["success"]+=1.5;st["passed"]+=1
        elif gate is False: st["failure"]+=.75
        fit=result.get("fitness")
        try:
            if fit is not None and float(fit)>0: st["success"]+=min(1.0,float(fit)/2.0)
        except Exception: pass
    return state


def strategy_allocation(total_slots:int=20, *, region:str="", delay:int|None=None, seed:int=17, exploration_floor:int=1)->dict:
    from .algorithms import ThompsonBandit
    total_slots=max(0,int(total_slots)); floor=max(0,int(exploration_floor)); prior=proposal_strategy_state(region=region,delay=delay)
    counts={a:0 for a in AUTONOMOUS_STRATEGIES}
    # Minimum exploration floors prevent a historically weak arm from being permanently silenced.
    if total_slots:
        for a in AUTONOMOUS_STRATEGIES:
            for _ in range(floor):
                if sum(counts.values())>=total_slots: break
                counts[a]+=1
    bandit=ThompsonBandit(AUTONOMOUS_STRATEGIES,state={a:{"success":v["success"],"failure":v["failure"],"pulls":v["proposals"]} for a,v in prior.items()},seed=int(seed))
    while sum(counts.values())<total_slots: counts[bandit.choose()]+=1
    return {"version":"thompson-yield-v1","seed":int(seed),"total_slots":total_slots,"exploration_floor":floor,
            "allocation":counts,"state":prior,
            "note":"Allocation is a reproducible proposal prior from historical downstream yield with a minimum exploration floor; it is not a causal strategy ranking."}




def controller_learning_state(*, region:str="", delay:int|None=None)->dict:
    """Long-horizon descriptive yield from completed autonomous actions.

    Runtime/API failures remain operational telemetry, never negative alpha evidence.  Hypothesis
    yield is also decomposed by single-field, same-dataset multi-field, and cross-dataset modes so
    the controller can learn research-capacity allocation without collapsing distinct workflows.
    """
    stats={k:{"success":1.0,"failure":1.0,"actions":0,"fresh_calls":0,"operational_failures":0} for k in ("evidence","hypothesis_research")}
    modes={k:{"success":1.0,"failure":1.0,"actions":0,"fresh_calls":0,"operational_failures":0} for k in ("single_field","multi_field","cross_dataset","higher_order")}
    with SessionLocal() as db:
        rows=db.query(M.OptimizerRun).filter_by(strategy="autonomous-controller").all()
    def observe(st:dict, *, result:dict, fresh:int, hypothesis:bool):
        st["actions"]+=1;st["fresh_calls"]+=fresh
        err=str(result.get("error") or "")
        if err or str(result.get("status") or "").lower() in {"error","runtime_error","unavailable_operational"}:
            st["operational_failures"]+=1;return
        if hypothesis:
            sim=result.get("simulation") or {}; measured=int(sim.get("completed_results") or len(sim.get("results") or []))
            passed=int(sim.get("passed") or sum(1 for x in (sim.get("results") or []) if x.get("passed") is True))
            if measured:
                if passed:st["success"]+=1.0+min(1.0,passed/max(1,measured))
                else:st["failure"]+=.75
            elif result.get("generated_candidates"):st["success"]+=.15
        else:
            status=str(result.get("status") or "available").lower()
            if status in {"available","done","cached"}:st["success"]+=.5
            elif status in {"missing","unavailable"}:st["failure"]+=.25
    for row in rows:
        state=_safe_load(row.state_json,{}) ; plan=state.get("plan") or {}; scope=plan.get("scope") or {}
        if region and str(scope.get("region") or "all").upper() not in {"ALL",region.upper()}: continue
        if delay is not None and scope.get("delay") is not None and int(scope.get("delay"))!=int(delay): continue
        for entry in state.get("history") or []:
            typ=str(entry.get("action_type") or ("hypothesis_research" if entry.get("kind")=="coverage_hypothesis" else "evidence"))
            if typ not in stats:continue
            result=entry.get("result") or {};fresh=max(0,int(entry.get("fresh_spent") or 0))
            observe(stats[typ],result=result,fresh=fresh,hypothesis=(typ=="hypothesis_research"))
            if typ=="hypothesis_research":
                fields=result.get("fields") or entry.get("fields") or ([entry.get("field")] if entry.get("field") else [])
                cross=bool(result.get("cross_dataset") or entry.get("kind")=="cross_dataset_hypothesis")
                field_count=len([x for x in fields if x])
                mode="higher_order" if field_count>=3 else ("cross_dataset" if cross else ("multi_field" if field_count>1 else "single_field"))
                observe(modes[mode],result=result,fresh=fresh,hypothesis=True)
    for group in (stats,modes):
        for st in group.values():
            total=float(st["success"]+st["failure"]); st["posterior_mean"]=float(st["success"])/total if total else .5
            st["fresh_yield"]=(float(st["success"]-1.0)/max(1,int(st["fresh_calls"]))) if st["fresh_calls"] else None
    return {"version":"controller-yield-v2","scope":{"region":region or "all","delay":delay},"actions":stats,"hypothesis_modes":modes,
            "note":"Historical controller yield is a weak descriptive prior. Runtime/API failures are tracked separately and never treated as alpha failure."}


def controller_capacity_state(*, region:str="", delay:int|None=None)->dict:
    """Learn a conservative orchestration prior from completed autonomous hypothesis simulations.

    This is capacity telemetry, not alpha evidence.  It only affects the bounded resource profile used
    for future closed-loop simulations and never changes gates, expressions, or measured outcomes.
    """
    import statistics
    throughputs=[]; final_concurrency=[]; final_batches=[]; throttle_runs=0; observations=0; recovered=0; retried=0
    with SessionLocal() as db:
        rows=db.query(M.OptimizerRun).filter_by(strategy="autonomous-controller").all()
    for row in rows:
        state=_safe_load(row.state_json,{}) ; plan=state.get("plan") or {}; scope=plan.get("scope") or {}
        if region and str(scope.get("region") or "all").upper() not in {"ALL",region.upper()}:continue
        if delay is not None and scope.get("delay") is not None and int(scope.get("delay"))!=int(delay):continue
        for entry in state.get("history") or []:
            if str(entry.get("action_type") or "")!="hypothesis_research":continue
            orch=((entry.get("result") or {}).get("simulation") or {}).get("orchestration") or {}
            if not orch:continue
            observations+=1
            try:
                v=float(orch.get("throughput_per_min") or 0)
                if v>0:throughputs.append(v)
            except Exception:pass
            try:final_concurrency.append(int(orch.get("final_concurrency") or 0))
            except Exception:pass
            try:final_batches.append(int(orch.get("final_batch_size") or 0))
            except Exception:pass
            throttle_runs+=int((orch.get("throttle_events") or 0)>0)
            recovered+=max(0,int(orch.get("recovered_configs") or 0));retried+=max(0,int(orch.get("retried_configs") or 0))
    median_tp=float(statistics.median(throughputs)) if throughputs else None
    throttle_rate=(throttle_runs/observations) if observations else None
    # Conservative promotion: insufficient history remains Economy; healthy sustained history can move to Balanced.
    profile="economy"; reason="insufficient autonomous capacity history; use conservative economy profile"
    if observations>=3:
        if throttle_rate is not None and throttle_rate>=.20:
            profile="economy"; reason="historical autonomous runs show material throttling"
        elif median_tp is not None and median_tp>=12:
            profile="balanced"; reason="historical autonomous throughput is stable enough for balanced orchestration"
        else:
            reason="historical throughput does not justify higher concurrency"
    return {"version":"controller-capacity-v1","scope":{"region":region or "all","delay":delay},"observations":observations,
            "median_throughput_per_min":median_tp,"throttle_runs":throttle_runs,"throttle_rate":throttle_rate,
            "median_final_concurrency":float(statistics.median([x for x in final_concurrency if x>0])) if any(x>0 for x in final_concurrency) else None,
            "median_final_batch_size":float(statistics.median([x for x in final_batches if x>0])) if any(x>0 for x in final_batches) else None,
            "retried_configs":retried,"recovered_configs":recovered,"recommended_profile":profile,"reason":reason}


def hypothesis_family_state(*, region:str="", delay:int|None=None)->dict:
    """Outcome-aware Beta priors for typed hypothesis implementation families."""
    names=[f"hypothesis:{x}" for x in HYPOTHESIS_FAMILY_ARMS]
    raw=proposal_strategy_state(region=region,delay=delay)
    state={x:{"success":1.0,"failure":1.0,"proposals":0,"simulated":0,"passed":0} for x in HYPOTHESIS_FAMILY_ARMS}
    # proposal_strategy_state only covers the general proposal arms, so collect the hypothesis arms here.
    with SessionLocal() as db:
        events=db.query(M.ProposalEvent).filter(M.ProposalEvent.strategy.in_(names)).all()
        trials=db.query(M.Trial).filter_by(status="done").all()
        cfgs={x.fingerprint:_safe_load(x.payload_json,{}) for x in db.query(M.Configuration).all()}
    by_candidate={}
    for t in trials:
        cfg=cfgs.get(t.configuration_fingerprint,{})
        if region and str(cfg.get("region") or "").upper()!=region.upper(): continue
        if delay is not None and cfg.get("delay") is not None and int(cfg.get("delay"))!=int(delay): continue
        by_candidate.setdefault(t.candidate_fingerprint,[]).append(t)
    for e in events:
        family=str(e.strategy).split(":",1)[-1]; st=state.get(family)
        if not st: continue
        st["proposals"]+=1
        if e.accepted: st["success"]+=.20
        else: st["failure"]+=.30
        seen=by_candidate.get(e.candidate_fingerprint,[])
        if not seen: continue
        st["simulated"]+=1; latest=max(seen,key=lambda x:x.updated_at)
        result=_safe_load(latest.result_json,{}) ; gate=result.get("passed_gate",result.get("passed"))
        if gate is True: st["success"]+=1.5; st["passed"]+=1
        elif gate is False: st["failure"]+=.75
        try:
            fit=result.get("fitness")
            if fit is not None and float(fit)>0: st["success"]+=min(1.0,float(fit)/2.0)
        except Exception: pass
    return state


def _coverage_field_context(field_id:str, *, region:str, delay:int|None=None, instrument:str="EQUITY")->dict:
    """Resolve one real catalog field into one reproducible market context without a BRAIN call."""
    region=str(region or "").upper(); fid=str(field_id or "")
    if not region or not fid:return {"available":False,"reason":"closed-loop coverage research requires a concrete region and field"}
    with SessionLocal() as db:
        concept=db.get(M.FieldConcept,fid)
        q=db.query(M.FieldAvailability).filter_by(field_id=fid,instrument=instrument,region=region,available=True)
        if delay is not None:q=q.filter_by(delay=int(delay))
        rows=q.order_by(M.FieldAvailability.coverage.desc(),M.FieldAvailability.date_coverage.desc()).all()
    if not concept or not rows:return {"available":False,"reason":f"{fid} has no synchronized {region} catalog context"}
    row=rows[0]; d=int(row.delay)
    try:
        from app.catalog import service as catalog
        options=catalog.account_options()
    except Exception: options=[]
    neuts=[]; valid_universes=[]
    for opt in options:
        if str(opt.get("instrument") or "EQUITY").upper()!=instrument.upper():continue
        if str(opt.get("region") or "").upper()!=region:continue
        try:
            if opt.get("delay") is not None and int(opt.get("delay"))!=d:continue
        except Exception:continue
        valid_universes.extend(str(x) for x in (opt.get("universes") or []) if str(x)); neuts.extend(str(x) for x in (opt.get("neutralizations") or []) if str(x))
    universe=str(row.universe)
    if not valid_universes or not neuts:
        return {"available":False,"reason":f"{region} D{d} market options are not synchronized; closed-loop execution requires known universes and neutralizations"}
    if universe not in set(valid_universes):
        return {"available":False,"reason":f"{fid} is cataloged in {universe}, but that universe is not currently valid for {region} D{d}; refusing silent universe substitution"}
    neut_set=set(neuts); neutralization=next((x for x in ("SUBINDUSTRY","INDUSTRY","SECTOR","MARKET") if x in neut_set),None)
    if neutralization is None: neutralization=sorted(neut_set)[0]
    field={"id":fid,"field_id":fid,"dataset_id":str(concept.dataset_id or ""),"type":str(concept.type or "MATRIX"),
           "description":str(concept.description or ""),"nature":str(concept.nature or ""),"prefix":str(concept.prefix or "")}
    return {"available":True,"field":field,"market":{"instrument":instrument,"region":region,"delay":d,"universe":universe,"neutralization":neutralization},
            "coverage":row.coverage,"date_coverage":row.date_coverage}


def _shared_field_context(field_ids:list[str], *, region:str, delay:int|None=None, instrument:str="EQUITY", require_cross_dataset:bool=False)->dict:
    """Resolve several exact fields into one shared catalog/account market context.

    This is intentionally stricter than choosing a context for each field independently: every field
    must be synchronized in the same universe, and that universe must still be valid in the current
    account options.  ACE never substitutes fields or universes to manufacture a pair.
    """
    region=str(region or "").upper(); ids=list(dict.fromkeys(str(x or "") for x in field_ids if str(x or "")))
    if not region or len(ids)<2:return {"available":False,"reason":"multi-field research requires a concrete region and at least two exact fields"}
    with SessionLocal() as db:
        concepts={x.field_id:x for x in db.query(M.FieldConcept).filter(M.FieldConcept.field_id.in_(ids)).all()}
        q=db.query(M.FieldAvailability).filter(M.FieldAvailability.field_id.in_(ids),M.FieldAvailability.instrument==instrument,
                                                M.FieldAvailability.region==region,M.FieldAvailability.available==True)
        if delay is not None:q=q.filter(M.FieldAvailability.delay==int(delay))
        rows=q.all()
    if len(concepts)!=len(ids):
        missing=[x for x in ids if x not in concepts];return {"available":False,"reason":f"catalog metadata missing for: {', '.join(missing)}"}
    datasets=[str(concepts[x].dataset_id or "") for x in ids]
    if require_cross_dataset and len(set(datasets))<2:return {"available":False,"reason":"cross-dataset research requires fields from distinct datasets"}
    by_field={fid:{} for fid in ids}
    for r in rows:
        by_field.setdefault(r.field_id,{})[(int(r.delay),str(r.universe))]=r
    common=None
    for fid in ids:
        keys=set(by_field.get(fid,{}));common=keys if common is None else common & keys
    if delay is not None:common={x for x in (common or set()) if int(x[0])==int(delay)}
    if not common:return {"available":False,"reason":"selected fields have no shared synchronized delay/universe context"}
    try:
        from app.catalog import service as catalog
        options=catalog.account_options()
    except Exception: options=[]
    option_map={}
    for opt in options:
        if str(opt.get("instrument") or "EQUITY").upper()!=instrument.upper():continue
        if str(opt.get("region") or "").upper()!=region:continue
        try:d=int(opt.get("delay"))
        except Exception:continue
        option_map[d]={"universes":set(str(x) for x in (opt.get("universes") or []) if str(x)),
                       "neutralizations":set(str(x) for x in (opt.get("neutralizations") or []) if str(x))}
    valid=[]
    for d,u in sorted(common):
        opt=option_map.get(int(d),{}); universes=opt.get("universes") or set(); neuts=opt.get("neutralizations") or set()
        if u not in universes or not neuts:continue
        field_rows=[by_field[fid][(d,u)] for fid in ids]
        avg_cov=sum(float(r.coverage or 0) for r in field_rows)/len(field_rows)
        avg_date=sum(float(r.date_coverage or 0) for r in field_rows)/len(field_rows)
        valid.append((avg_cov,avg_date,d,u,neuts,field_rows))
    if not valid:return {"available":False,"reason":"shared field context is stale or invalid in current region account options; refusing universe substitution"}
    avg_cov,avg_date,d,universe,neuts,field_rows=sorted(valid,key=lambda x:(-x[0],-x[1],x[2],x[3]))[0]
    neutralization=next((x for x in ("SUBINDUSTRY","INDUSTRY","SECTOR","MARKET") if x in neuts),sorted(neuts)[0])
    fields=[]
    for fid in ids:
        c=concepts[fid]
        fields.append({"id":fid,"field_id":fid,"dataset_id":str(c.dataset_id or ""),"type":str(c.type or "MATRIX"),
                       "description":str(c.description or ""),"nature":str(c.nature or ""),"prefix":str(c.prefix or "")})
    return {"available":True,"fields":fields,"datasets":list(dict.fromkeys(datasets)),
            "market":{"instrument":instrument,"region":region,"delay":int(d),"universe":universe,"neutralization":neutralization},
            "coverage":avg_cov,"date_coverage":avg_date,
            "field_coverage":{r.field_id:{"coverage":r.coverage,"date_coverage":r.date_coverage} for r in field_rows}}


def _regime_conditioned_prior(priors:dict, *, fields:list[str]|None=None, datasets:list[str]|None=None, regimes:list[str]|None=None)->dict:
    """Weak positive-only historical prior from independently measured regime evidence.

    Unknown entities/regimes get zero bonus and never a penalty. This can steer exploration but
    never becomes a gate or substitutes for current BRAIN evidence.
    """
    labels=[str(x) for x in (regimes or []) if str(x)][:6]
    samples=[]
    for kind,entities in (("fields",fields or []),("datasets",datasets or [])):
        table=priors.get(kind) or {}
        for entity in entities:
            cells=table.get(str(entity)) or {}
            for label in labels:
                cell=cells.get(label) or {}
                n=int(cell.get("measured_candidates") or 0)
                try:metric=float(cell.get("mean_conditional_metric"))
                except Exception:continue
                if n<2:continue
                confidence=min(1.0,n/5.0)
                # Positive evidence can weakly prioritize an undermeasured regime. Negative history
                # is not used as an automatic rejection because it can reflect sparse/biased samples.
                samples.append(max(0.0,min(2.0,metric))/2.0*confidence)
    score=(sum(samples)/len(samples)) if samples else 0.0
    return {"score":score,"supporting_cells":len(samples),"regimes":labels}


def _multi_field_closed_actions(*, under:list[dict], region:str, delay:int|None, pair_limit:int, pair_scope:str,
                                candidates_per_hypothesis:int, user_fields:set[str], user_datasets:set[str], priorities:dict,
                                multi_hypothesis_prior:float, cross_hypothesis_prior:float, snapshot_fingerprint:str, resource_profile:str="economy",
                                relationship_graph:dict|None=None, regime_priors:dict|None=None, undermeasured_regimes:list[str]|None=None,
                                regime_priority:float=.8)->tuple[list[dict],list[dict]]:
    """Build deterministic multi-field/cross-dataset actions from real catalog relationship debt."""
    import math
    scope=str(pair_scope or "cross_dataset").lower().strip()
    if pair_limit<=0 or scope in {"off","none","disabled"} or not region:return [],[]
    if scope not in {"cross_dataset","same_and_cross"}:scope="cross_dataset"
    by_dataset={}
    for row in under[:200]:
        did=str(row.get("dataset") or ""); fid=str(row.get("field") or "")
        if did and fid:by_dataset.setdefault(did,[]).append(row)
    for did in by_dataset:by_dataset[did]=sorted(by_dataset[did],key=lambda x:(int(x.get("trial_presence") or 0),str(x.get("field"))))[:8]
    graph=relationship_graph or {}
    if not graph:
        try:
            from .intelligence import dataset_relationships
            graph=dataset_relationships(region=region,delay=delay,limit=300)
        except Exception:
            graph={"edges":[]}
    rel={}
    for e in graph.get("edges") or []:
        a,b=sorted((str(e.get("source") or ""),str(e.get("target") or "")))
        if a and b:rel[(a,b)]=e
    dataset_pairs=[]
    for (a,b),e in rel.items():
        if a in by_dataset and b in by_dataset and int(e.get("coavailable_contexts") or 0)>0:dataset_pairs.append((a,b,e))
    if scope=="same_and_cross":
        for did,rows in by_dataset.items():
            if len(rows)>=2:dataset_pairs.append((did,did,{"source":did,"target":did,"coavailable_contexts":0,"paired_trials":0,"same_dataset":True}))
    raw=[]; seen=set()
    for da,db,e in dataset_pairs:
        left=by_dataset.get(da,[]); right=by_dataset.get(db,[])
        for a in left[:4]:
            for b in right[:4]:
                fa,fb=str(a.get("field")),str(b.get("field"))
                if not fa or not fb or fa==fb:continue
                pair=tuple(sorted((fa,fb)))
                if pair in seen:continue
                seen.add(pair)
                cross=da!=db
                ctx=_shared_field_context([fa,fb],region=region,delay=delay,require_cross_dataset=cross)
                if not ctx.get("available"):continue
                debt=(1/(1+max(0,int(a.get("trial_presence") or 0))) + 1/(1+max(0,int(b.get("trial_presence") or 0))))/2
                paired=max(0,int(e.get("paired_trials") or 0)); coavail=max(0,int(e.get("coavailable_contexts") or 0))
                relation_debt=1/(1+paired); coavail_strength=min(1.0,math.log1p(coavail)/4.0) if coavail else (.25 if not cross else 0.0)
                user_match=1.0 if (fa in user_fields or fb in user_fields or da in user_datasets or db in user_datasets) else 0.0
                mode_prior=cross_hypothesis_prior if cross else multi_hypothesis_prior
                datasets=[da,db] if cross else [da]
                rp=_regime_conditioned_prior(regime_priors or {},fields=[fa,fb],datasets=datasets,regimes=undermeasured_regimes or [])
                regime_bonus=12*max(0.0,float(regime_priority))*float(rp["score"])
                score=62*float(priorities["coverage"])*debt + 24*float(priorities["novelty"])*relation_debt + 10*coavail_strength + 18*float(priorities["user"])*user_match + 10*(mode_prior-.5) + regime_bonus
                raw.append({"ctx":ctx,"a":a,"b":b,"datasets":datasets,"cross":cross,"edge":e,"score":score,
                            "basis":{"field_coverage_debt":debt,"relationship_trial_debt":relation_debt,"coavailable_contexts":coavail,
                                     "paired_trials":paired,"user_priority_match":user_match,"cross_run_yield_prior":mode_prior,
                                     "regime_conditioned_prior":rp,"regime_research_bonus":regime_bonus}})
    raw.sort(key=lambda x:(-float(x["score"]),0 if x["cross"] else 1,tuple(f["id"] for f in x["ctx"]["fields"])))
    directives=[]
    for item in raw[:max(pair_limit*4,8)]:
        ids=[f["id"] for f in item["ctx"]["fields"]]; datasets=item["ctx"]["datasets"]
        directives.append({"action_type":"multi_field_probe","executable":True,"fields":ids,"datasets":datasets,"cross_dataset":item["cross"],
                           "market":item["ctx"]["market"],"relationship":item["edge"],
                           "reason":"Exact fields share a synchronized market context; the relationship is catalog co-availability/measured co-use only, not causal evidence."})
    # Diversification waves: avoid reusing either field until no unused pair remains.
    selected=[]; used_fields=set(); remaining=list(raw)
    while remaining and len(selected)<pair_limit:
        candidate=next((x for x in remaining if not ({f["id"] for f in x["ctx"]["fields"]} & used_fields)),None)
        if candidate is None:
            used_fields=set(); candidate=remaining[0]
        selected.append(candidate); remaining.remove(candidate); used_fields.update(f["id"] for f in candidate["ctx"]["fields"])
    actions=[]
    for item in selected:
        ids=[f["id"] for f in item["ctx"]["fields"]]; datasets=item["ctx"]["datasets"]
        actions.append({"action_type":"hypothesis_research","kind":"cross_dataset_hypothesis" if item["cross"] else "multi_field_hypothesis",
                        "executable":True,"fields":ids,"datasets":datasets,"field_meta":item["ctx"]["fields"],"market":item["ctx"]["market"],
                        "cross_dataset":item["cross"],"relationship_evidence":item["edge"],"resource_profile":str(resource_profile or "economy"),
                        "max_candidates":max(1,min(12,int(candidates_per_hypothesis))),"cost":max(1,min(12,int(candidates_per_hypothesis))),
                        "score":item["score"],"snapshot_fingerprint":snapshot_fingerprint,"basis":item["basis"],
                        "reason":"Research an underexplored exact field pair in one frozen market context; interaction candidates must use both fields."})
    return directives,actions



def higher_order_gate(*, region:str, delay:int|None=None, min_pair_actions:int=6, min_posterior:float=.55)->dict:
    """Evidence gate for 3+ field autonomous research.

    Higher-order research is deliberately disabled until ACE has enough lower-order measured
    interaction experience in the same region/delay. Operational failures never count against the
    gate because they are not research evidence.
    """
    state=controller_learning_state(region=region,delay=delay)
    modes=state.get("hypothesis_modes") or {}
    multi=modes.get("multi_field") or {}; cross=modes.get("cross_dataset") or {}
    actions=int(multi.get("actions") or 0)+int(cross.get("actions") or 0)
    operational=int(multi.get("operational_failures") or 0)+int(cross.get("operational_failures") or 0)
    usable=max(0,actions-operational)
    posterior=max(float(multi.get("posterior_mean") or .5),float(cross.get("posterior_mean") or .5))
    enabled=usable>=int(min_pair_actions) and posterior>=float(min_posterior)
    return {"version":"higher-order-gate-v1","enabled":enabled,"scope":{"region":region or "all","delay":delay},
            "lower_order_actions":actions,"usable_actions":usable,"operational_failures":operational,
            "best_lower_order_posterior":posterior,"requirements":{"min_usable_actions":int(min_pair_actions),"min_posterior":float(min_posterior)},
            "reason":("Measured lower-order interaction evidence is sufficient to permit bounded 3+ field research." if enabled
                      else "3+ field research stays disabled until lower-order multi-field evidence meets the regional gate."),
            "note":"This gate controls research complexity only; it is not a claim that higher-order interactions will perform."}


def _higher_order_closed_actions(*, under:list[dict], region:str, delay:int|None, limit:int, candidates_per_hypothesis:int,
                                 user_fields:set[str], user_datasets:set[str], priorities:dict, snapshot_fingerprint:str,
                                 resource_profile:str, gate:dict)->tuple[list[dict],list[dict]]:
    if limit<=0 or not gate.get("enabled") or not region:return [],[]
    rows=[]
    for x in under[:120]:
        fid=str(x.get("field") or ""); did=str(x.get("dataset") or "")
        if fid and did: rows.append(x)
    # Cap candidate pool before combinations. Prefer least-researched fields, then deterministic IDs.
    rows=sorted(rows,key=lambda x:(int(x.get("trial_presence") or 0),str(x.get("dataset") or ""),str(x.get("field") or "")))[:18]
    raw=[]; seen=set()
    from itertools import combinations
    for combo in combinations(rows,3):
        ids=tuple(str(x.get("field")) for x in combo)
        if len(set(ids))<3 or ids in seen:continue
        seen.add(ids)
        ctx=_shared_field_context(list(ids),region=region,delay=delay,require_cross_dataset=False)
        if not ctx.get("available"):continue
        datasets=list(dict.fromkeys(str(x.get("dataset") or "") for x in combo))
        debt=sum(1/(1+max(0,int(x.get("trial_presence") or 0))) for x in combo)/3
        user_match=1.0 if any(fid in user_fields for fid in ids) or any(d in user_datasets for d in datasets) else 0.0
        dataset_div=min(1.0,len(datasets)/3.0)
        score=58*float(priorities.get("coverage",.8))*debt + 22*float(priorities.get("novelty",.7))*dataset_div + 18*float(priorities.get("user",1.0))*user_match
        raw.append({"ctx":ctx,"rows":combo,"ids":ids,"datasets":datasets,"score":score,
                    "basis":{"field_coverage_debt":debt,"dataset_diversity":dataset_div,"user_priority_match":user_match,"higher_order_gate":gate}})
    raw.sort(key=lambda x:(-float(x["score"]),x["ids"]))
    # Diversification waves avoid reusing a field until necessary.
    selected=[]; remaining=list(raw); used=set()
    while remaining and len(selected)<limit:
        item=next((x for x in remaining if not (set(x["ids"]) & used)),None)
        if item is None:used=set();item=remaining[0]
        selected.append(item);remaining.remove(item);used.update(item["ids"])
    directives=[]; actions=[]
    for item in selected:
        directives.append({"action_type":"higher_order_probe","executable":True,"fields":list(item["ids"]),"datasets":item["datasets"],
                           "market":item["ctx"]["market"],"gate":gate,
                           "reason":"All three exact fields share one synchronized market context and the lower-order evidence gate is satisfied."})
        actions.append({"action_type":"hypothesis_research","kind":"higher_order_hypothesis","executable":True,
                        "fields":list(item["ids"]),"datasets":item["datasets"],"field_meta":item["ctx"]["fields"],"market":item["ctx"]["market"],
                        "cross_dataset":len(item["datasets"])>1,"higher_order":True,"resource_profile":resource_profile,
                        "max_candidates":max(1,min(12,int(candidates_per_hypothesis))),"cost":max(1,min(12,int(candidates_per_hypothesis))),
                        "score":item["score"],"snapshot_fingerprint":snapshot_fingerprint,"basis":item["basis"],
                        "reason":"Evidence-gated 3-field research using every frozen field in each eligible implementation."})
    return directives,actions

def _materialize_family_expression(family:dict)->str:
    expr=str(family.get("skeleton") or "").strip()
    for slot in family.get("field_slots") or []:
        fid=str(slot.get("field_id") or ""); expr=expr.replace("{"+fid+"}",fid)
    return expr.replace("{group}","subindustry")


def _select_hypothesis_candidates(revision:dict, *, max_candidates:int, region:str, delay:int, seed:int, experiment_id:str, require_multi_field:bool=False, required_field_count:int=0)->dict:
    """Choose typed implementation families with a Thompson policy that learns from measured trials."""
    from .algorithms import ThompsonBandit
    from . import repository as xrepo
    from app.generation import service as generation
    families=list(revision.get("implementation_families") or [])
    rows=[]
    for fam in families:
        minimum=max(int(required_field_count or 0), 2 if require_multi_field else 0)
        if minimum and len(fam.get("field_slots") or [])<minimum: continue
        expr=_materialize_family_expression(fam)
        if expr: rows.append({"family":str(fam.get("family") or "unknown"),"expression":expr,"payload":fam})
    if not rows:return {"expressions":[],"selected":[],"state":hypothesis_family_state(region=region,delay=delay)}
    state=hypothesis_family_state(region=region,delay=delay)
    arms=sorted(set(x["family"] for x in rows))
    bandit=ThompsonBandit(arms,state={a:{"success":state.get(a,{}).get("success",1.0),"failure":state.get(a,{}).get("failure",1.0),"pulls":state.get(a,{}).get("proposals",0)} for a in arms},seed=int(seed))
    by={a:[x for x in rows if x["family"]==a] for a in arms}; picked=[]; used=set()
    # One deterministic exploration pass when budget permits, then Thompson allocation.
    for a in arms:
        if len(picked)>=max(1,int(max_candidates)):break
        for x in by[a]:
            if x["expression"] not in used: picked.append(x);used.add(x["expression"]);break
    while len(picked)<max(1,int(max_candidates)):
        a=bandit.choose(); candidate=next((x for x in by.get(a,[]) if x["expression"] not in used),None)
        if not candidate:
            candidate=next((x for x in rows if x["expression"] not in used),None)
        if not candidate:break
        picked.append(candidate);used.add(candidate["expression"])
    fields=[]
    for fam in families:
        fields.extend(fam.get("field_slots") or [])
    field_meta=[]; seen=set()
    for f in fields:
        fid=str(f.get("field_id") or "")
        if fid and fid not in seen:
            seen.add(fid); field_meta.append({"id":fid,"field_id":fid,"type":str(f.get("type") or "MATRIX")})
    checked=generation.validate_expressions([x["expression"] for x in picked],field_meta,6,multi_field=(len(field_meta)>1))
    valid=[]; selected=[]
    valid_set={x.get("expr") for x in checked.get("results",[]) if x.get("ok")}
    for x in picked:
        ok=x["expression"] in valid_set
        xrepo.proposal(x["expression"],experiment_id=experiment_id,strategy=f"hypothesis:{x['family']}",accepted=ok,
                       reason="" if ok else "typed validation failed",payload={"hypothesis_revision_id":revision.get("id"),"family":x["payload"]})
        if ok: valid.append(x["expression"]);selected.append(x)
    return {"expressions":valid[:max_candidates],"selected":selected[:max_candidates],"state":state}


def _execute_hypothesis_research(action:dict, *, experiment_id:str, remaining:int, seed:int, progress, should_cancel)->dict:
    from app.research import studio, service as research_service
    from app.simulation import service as simulation
    from . import repository as xrepo
    raw_meta=action.get("field_meta") or []
    field_meta=[dict(x) for x in raw_meta] if isinstance(raw_meta,list) else ([dict(raw_meta)] if isinstance(raw_meta,dict) and raw_meta else [])
    market=dict(action.get("market") or {})
    if not field_meta or not market:return {"status":"unavailable","fresh_calls":0,"reason":"frozen action lacks field/market context"}
    field_ids=[str(x.get("id") or x.get("field_id") or "") for x in field_meta if str(x.get("id") or x.get("field_id") or "")]
    datasets=list(dict.fromkeys(str(x.get("dataset_id") or "") for x in field_meta if str(x.get("dataset_id") or "")))
    require_multi=len(field_ids)>1
    context={"fields":field_meta,"field_ids":field_ids,"dataset_ids":datasets,
             "instrument":market.get("instrument","EQUITY"),"region":market.get("region"),"delay":market.get("delay"),"universe":market.get("universe"),
             "autonomous_relationship":action.get("relationship_evidence") or {},"cross_dataset":bool(action.get("cross_dataset"))}
    suggestions=studio.suggest_hypotheses(field_meta,context,limit=8)
    if not suggestions:return {"status":"unavailable","fresh_calls":0,"reason":"no metadata-grounded hypothesis could be formed"}
    if require_multi:
        multi=[h for h in suggestions if len(h.get("source_fields") or [])>=2]
        hypothesis=(multi[0] if multi else None)
        if hypothesis is None:return {"status":"unavailable","fresh_calls":0,"reason":"no genuine multi-field hypothesis could be formed"}
    else:hypothesis=suggestions[0]
    saved=research_service.save_hypothesis(hypothesis,context); snap=studio.studio_snapshot(saved["id"]); revision=(snap.get("revisions") or [])[0]
    max_candidates=max(1,min(int(action.get("max_candidates") or 4),max(1,int(remaining))))
    chosen=_select_hypothesis_candidates(revision,max_candidates=max_candidates,region=str(market.get("region") or ""),delay=int(market.get("delay") or 1),
                                         seed=int(seed),experiment_id=experiment_id,require_multi_field=require_multi,required_field_count=len(field_ids) if len(field_ids)>=3 else 0)
    expressions=chosen.get("expressions") or []
    if not expressions:
        return {"status":"unavailable","fresh_calls":0,"hypothesis_id":saved["id"],"hypothesis_revision_id":revision.get("id"),"generated_candidates":0,"reason":"no typed implementation family passed validation"}
    thresholds=simulation.gate_thresholds(int(market.get("delay") or 1))
    progress(message=f"Closed-loop hypothesis · {' × '.join(field_ids)} · {len(expressions)} typed candidate(s)",phase="autonomous-hypothesis")
    sim=simulation.run_simulation(expressions=expressions,region=str(market.get("region")),delay=int(market.get("delay") or 1),instrument=str(market.get("instrument") or "EQUITY"),
        universes=[str(market.get("universe"))],neutralizations=[str(market.get("neutralization"))],decay=4,truncation=.08,test_period="P0Y",
        pasteurization="ON",unit_handling="VERIFY",nan_handling="OFF",max_trade="OFF",visualization=False,concurrency=2,limit_of_multi=8,max_turnover=.70,
        min_sharpe=thresholds["sharpe"],min_fitness=thresholds["fitness"],max_corr=.70,tag="",winner_tag="",winner_color="GREEN",tag_winners_above=1.0,
        check_submission=False,get_pnl=False,get_stats=False,progress=progress,should_cancel=should_cancel,randomize=False,random_seed=int(seed),
        experiment_id=experiment_id,cache_policy="prefer_cache",resource_profile=str(action.get("resource_profile") or "economy"),
        adaptive_orchestration=True,alpha_source="autopilot")
    refreshed=studio.refresh_revision_evidence(int(revision.get("id")))
    results=sim.get("results") or []; passed=sum(1 for x in results if x.get("passed") is True)
    label=" × ".join(field_ids)
    body=(f"Autonomous closed-loop research tested {len(expressions)} typed implementation(s) for {label} in "
          f"{market.get('region')} D{market.get('delay')} {market.get('universe')}/{market.get('neutralization')}. "
          f"Measured {len(results)} result(s); {passed} passed the configured gate. Fresh calls: {int(sim.get('fresh_calls') or 0)}.")
    tags=["autonomous","closed-loop","measured"] + (["multi-field"] if require_multi else []) + (["cross-dataset"] if action.get("cross_dataset") else [])
    note=studio.create_notebook_entry({"kind":"autonomous_evidence","title":f"Autonomous hypothesis evidence · {label}","body":body,
         "hypothesis_id":saved["id"],"hypothesis_revision_id":revision.get("id"),"experiment_id":experiment_id,
         "tags":tags,"context":{"market":market,"fields":field_ids,"datasets":datasets,"relationship_evidence":action.get("relationship_evidence") or {},"candidate_expressions":expressions}})
    # Recompute the typed-family allocator after measured evidence and version that state.
    post=hypothesis_family_state(region=str(market.get("region") or ""),delay=int(market.get("delay") or 1))
    model_id=xrepo.record_model_run("autonomous-hypothesis-family-allocation",version=HYPOTHESIS_LOOP_VERSION,
        training_fingerprint=str(action.get("snapshot_fingerprint") or ""),calibration={"region":market.get("region"),"delay":market.get("delay"),"resource_profile":action.get("resource_profile") or "economy"},
        state={"before":chosen.get("state",{}),"after":post,"seed":int(seed),"hypothesis_revision_id":revision.get("id")})
    return {"status":"available","fresh_calls":int(sim.get("fresh_calls") or 0),"hypothesis_id":saved["id"],"hypothesis_revision_id":revision.get("id"),
            "hypothesis":hypothesis,"fields":field_ids,"datasets":datasets,"cross_dataset":bool(action.get("cross_dataset")),
            "generated_candidates":len(expressions),"candidate_expressions":expressions,"simulation":sim,
            "evidence":refreshed.get("evidence",{}),"notebook_entry_id":note.get("id"),"strategy_model_run_id":model_id,"strategy_state_after":post}

def autonomous_snapshot(*, region:str="", delay:int|None=None, priorities:dict|None=None, seed:int=17, strategy_slots:int=20)->dict:
    import hashlib
    from .coverage import search_space_coverage
    from .memory import research_memory, failure_index
    priorities={**{"evidence":1.0,"coverage":.8,"novelty":.7,"regime":.8,"failure_avoidance":.8,"user":1.0},**(priorities or {})}
    coverage=search_space_coverage(region=region,delay=delay,limit_cells=100)
    memory=research_memory(region=region,delay=delay,limit_families=100)
    actions=next_best_actions_scoped(200,region=region,delay=delay)
    strategy=strategy_allocation(strategy_slots,region=region,delay=delay,seed=seed,exploration_floor=1)
    learning=controller_learning_state(region=region,delay=delay)
    capacity=controller_capacity_state(region=region,delay=delay)
    family_state=hypothesis_family_state(region=region,delay=delay)
    market_regime={"status":"unavailable","reason":"No region-scoped independent benchmark source is active."}
    if region:
        try:
            from . import regimes
            source=regimes.active_series(region=region,instrument="EQUITY")
            if source:
                missing_regime=sum(1 for a in actions if str(a.get("kind") or "")=="market_regime_analysis")
                coverage_state=regimes.evidence_coverage(region=region,instrument="EQUITY",missing_candidate_analyses=missing_regime)
                priors=regimes.research_priors(region=region,instrument="EQUITY")
                market_regime={"status":"available","source":source,"coverage":coverage_state,"research_priors":priors}
        except Exception:pass
    relationships={"edges":[],"nodes":[],"scope":{"region":region or "all","delay":delay}}
    if region:
        try:
            from .intelligence import dataset_relationships
            relationships=dataset_relationships(region=region,delay=delay,limit=200)
        except Exception: pass
    snap={"version":AUTONOMOUS_CONTROLLER_VERSION,"scope":{"region":region or "all","delay":delay},"priorities":priorities,
          "coverage":{"trial_count":coverage.get("trial_count",0),"family_concentration":coverage.get("family_concentration",0.0),
                      "catalog_field_coverage":coverage.get("catalog_field_coverage",{}),"top_cells":coverage.get("top_cells",[])[:50]},
          "memory":{"failure_motifs":memory.get("failure_motifs",[])[:100],"failure_policy":memory.get("failure_policy",{})},
          "failure_index":failure_index(region=region,delay=delay),"candidate_actions":actions,"strategy_allocation":strategy,
          "controller_learning":learning,"controller_capacity":capacity,"hypothesis_family_state":family_state,"market_regime":market_regime,"dataset_relationships":relationships}
    snap["fingerprint"]=hashlib.sha256(__import__('json').dumps(snap,sort_keys=True,separators=(",",":"),default=str).encode()).hexdigest()
    return snap


def build_autonomous_plan(*, fresh_budget:int=10, action_limit:int=50, region:str="", delay:int|None=None,
                          priorities:dict|None=None, user_fields:list[str]|None=None, user_datasets:list[str]|None=None,
                          seed:int=17, strategy_slots:int=20, autonomy_mode:str="evidence_only",
                          hypothesis_limit:int=3, candidates_per_hypothesis:int=4,
                          multi_field_hypothesis_limit:int=2, pair_scope:str="cross_dataset",
                          higher_order_policy:str="off", higher_order_hypothesis_limit:int=0)->dict:
    mode=str(autonomy_mode or "evidence_only").lower().strip()
    if mode not in {"evidence_only","closed_loop"}: mode="evidence_only"
    snap=autonomous_snapshot(region=region,delay=delay,priorities=priorities,seed=seed,strategy_slots=strategy_slots)
    pr=snap["priorities"]; meta=_candidate_family_and_fields(); failure=snap["failure_index"]
    under=snap["coverage"].get("catalog_field_coverage",{}).get("underexplored_fields",[]) or []
    under_fields={x.get("field") for x in under[:200] if x.get("field")}; user_fields=set(user_fields or []); user_datasets=set(user_datasets or [])
    family_counts={}
    for x in snap["coverage"].get("top_cells",[]):
        fam=x.get("family_fingerprint") or ""; family_counts[fam]=family_counts.get(fam,0)+int(x.get("trials") or 0)
    max_family=max(family_counts.values()) if family_counts else 1
    learning_actions=(snap.get("controller_learning") or {}).get("actions") or {}
    evidence_prior=float((learning_actions.get("evidence") or {}).get("posterior_mean",.5))
    hypothesis_prior=float((learning_actions.get("hypothesis_research") or {}).get("posterior_mean",.5))
    learning_modes=(snap.get("controller_learning") or {}).get("hypothesis_modes") or {}
    single_hypothesis_prior=float((learning_modes.get("single_field") or {}).get("posterior_mean",hypothesis_prior))
    multi_hypothesis_prior=float((learning_modes.get("multi_field") or {}).get("posterior_mean",hypothesis_prior))
    cross_hypothesis_prior=float((learning_modes.get("cross_dataset") or {}).get("posterior_mean",hypothesis_prior))
    capacity=snap.get("controller_capacity") or {}; learned_resource_profile=str(capacity.get("recommended_profile") or "economy")
    regime_state=(snap.get("market_regime") or {}).get("coverage") or {}
    regime_debt=float(regime_state.get("coverage_debt") or 0.0) if regime_state.get("status")=="available" else 0.0
    regime_priors=(snap.get("market_regime") or {}).get("research_priors") or {}
    under_regimes=[str(x.get("regime") or "") for x in (regime_state.get("undermeasured_regimes") or []) if str(x.get("regime") or "")][:6]
    ranked=[]
    for a in snap["candidate_actions"]:
        fp=a.get("candidate_fingerprint",""); m=meta.get(fp,{"family":"","fields":[]}); fields=set(m.get("fields") or [])
        fam=m.get("family") or ""; risk=float((failure.get(fam) or {}).get("risk",0.0) or 0.0)
        coverage_overlap=len(fields & under_fields)/max(1,len(fields)) if fields else 0.0
        novelty_debt=1.0-(family_counts.get(fam,0)/max_family) if fam else 0.5
        user_match=(len(fields & user_fields)/max(1,len(fields))) if user_fields and fields else 0.0
        dataset_match=1.0 if user_datasets and any(x.get("field") in fields and x.get("dataset") in user_datasets for x in under) else 0.0
        is_regime=str(a.get("kind") or "")=="market_regime_analysis"
        regime_bonus=(45.0*regime_debt*float(pr.get("regime",.8))) if is_regime else 0.0
        score=(float(a.get("priority") or 0)*float(pr["evidence"]) + 25*coverage_overlap*float(pr["coverage"]) +
               20*novelty_debt*float(pr["novelty"]) + regime_bonus - 30*risk*float(pr["failure_avoidance"]) +
               20*max(user_match,dataset_match)*float(pr["user"]) + 8*(evidence_prior-.5))
        ranked.append({**a,"action_type":"evidence","score":score,"basis":{"evidence_priority":a.get("priority"),
            "coverage_overlap":coverage_overlap,"novelty_debt":novelty_debt,"regime_coverage_debt":regime_debt,
            "regime_priority_bonus":regime_bonus,"failure_memory_risk":risk,
            "user_priority_match":max(user_match,dataset_match),"family_fingerprint":fam,"fields":sorted(fields),
            "cross_run_yield_prior":evidence_prior}})
    directives=[]; closed_actions=[]
    max_h=max(0,min(20,int(hypothesis_limit)))
    for i,x in enumerate(under[:20]):
        ctx=_coverage_field_context(str(x.get("field") or ""),region=region,delay=delay) if mode=="closed_loop" else {"available":False,"reason":"Catalog-grounded field coverage debt; closed-loop execution is not authorized."}
        executable=bool(mode=="closed_loop" and ctx.get("available") and max_h>0)
        directive={"action_type":"coverage_probe","executable":executable,"field":x.get("field"),"dataset":x.get("dataset"),
                   "trial_presence":x.get("trial_presence",0),"market":ctx.get("market") if ctx.get("available") else {},
                   "reason":("Authorized closed-loop research can create a speculative metadata-grounded hypothesis, typed implementations, and bounded simulations." if executable
                             else (ctx.get("reason") or "Catalog-grounded field coverage debt; closed-loop execution is not authorized."))}
        directives.append(directive)
        if executable and len(closed_actions)<max_h:
            user_match=1.0 if (x.get("field") in user_fields or x.get("dataset") in user_datasets) else 0.0
            trial_presence=max(0,int(x.get("trial_presence") or 0)); coverage_debt=1.0/(1.0+trial_presence)
            rp=_regime_conditioned_prior(regime_priors,fields=[str(x.get("field") or "")],datasets=[str(x.get("dataset") or "")],regimes=under_regimes)
            regime_research_bonus=12*float(pr.get("regime",.8))*float(rp["score"])
            score=72*float(pr["coverage"])*coverage_debt + 20*float(pr["novelty"]) + 20*float(pr["user"])*user_match + 10*(single_hypothesis_prior-.5) + regime_research_bonus
            closed_actions.append({"action_type":"hypothesis_research","kind":"coverage_hypothesis","executable":True,
                "field":x.get("field"),"dataset":x.get("dataset"),"field_meta":ctx.get("field"),"market":ctx.get("market"),"resource_profile":learned_resource_profile,
                "max_candidates":max(1,min(12,int(candidates_per_hypothesis))),"cost":max(1,min(12,int(candidates_per_hypothesis))),"score":score,
                "snapshot_fingerprint":snap["fingerprint"],"basis":{"coverage_debt":coverage_debt,"trial_presence":trial_presence,
                    "user_priority_match":user_match,"cross_run_yield_prior":single_hypothesis_prior,"field_coverage":ctx.get("coverage"),
                    "date_coverage":ctx.get("date_coverage"),"regime_conditioned_prior":rp,"regime_research_bonus":regime_research_bonus},
                "reason":"Close a measured field-coverage gap with an explicitly speculative hypothesis and typed candidate family."})
    pair_directives=[]; pair_actions=[]
    pair_limit=max(0,min(20,int(multi_field_hypothesis_limit)))
    if mode=="closed_loop" and pair_limit>0:
        pair_directives,pair_actions=_multi_field_closed_actions(under=under,region=region,delay=delay,pair_limit=pair_limit,pair_scope=pair_scope,
            candidates_per_hypothesis=candidates_per_hypothesis,user_fields=user_fields,user_datasets=user_datasets,priorities=pr,
            multi_hypothesis_prior=multi_hypothesis_prior,cross_hypothesis_prior=cross_hypothesis_prior,
            snapshot_fingerprint=snap["fingerprint"],resource_profile=learned_resource_profile,relationship_graph=snap.get("dataset_relationships") or {},
            regime_priors=regime_priors,undermeasured_regimes=under_regimes,regime_priority=float(pr.get("regime",.8)))
    higher_policy=str(higher_order_policy or "off").lower().strip()
    if higher_policy not in {"off","evidence_gated"}: higher_policy="off"
    hgate=higher_order_gate(region=region,delay=delay)
    higher_directives=[]; higher_actions=[]
    higher_limit=max(0,min(10,int(higher_order_hypothesis_limit)))
    if mode=="closed_loop" and higher_policy=="evidence_gated" and higher_limit>0:
        higher_directives,higher_actions=_higher_order_closed_actions(under=under,region=region,delay=delay,limit=higher_limit,
            candidates_per_hypothesis=candidates_per_hypothesis,user_fields=user_fields,user_datasets=user_datasets,priorities=pr,
            snapshot_fingerprint=snap["fingerprint"],resource_profile=learned_resource_profile,gate=hgate)
    all_actions=ranked+closed_actions+pair_actions+higher_actions
    all_actions.sort(key=lambda x:(-float(x.get("score") or 0),float(x.get("cost") or 0),str(x.get("field") or x.get("candidate_fingerprint") or ""),str(x.get("kind") or "")))
    selected=all_actions[:max(1,int(action_limit))]
    # An explicitly authorized closed loop must actually include at least one executable coverage action when one exists.
    guaranteed_hypotheses=closed_actions+pair_actions+higher_actions
    if mode=="closed_loop" and guaranteed_hypotheses and not any(x.get("action_type")=="hypothesis_research" for x in selected):
        if selected:selected[-1]=guaranteed_hypotheses[0]
        else:selected=[guaranteed_hypotheses[0]]
    return {"version":AUTONOMOUS_CONTROLLER_VERSION,"snapshot_fingerprint":snap["fingerprint"],"seed":int(seed),
            "scope":snap["scope"],"autonomy_mode":mode,"fresh_budget":max(0,int(fresh_budget)),"action_limit":max(1,int(action_limit)),
            "hypothesis_limit":max_h,"candidates_per_hypothesis":max(1,min(12,int(candidates_per_hypothesis))),
            "multi_field_hypothesis_limit":pair_limit,"pair_scope":str(pair_scope or "cross_dataset"),
            "higher_order_policy":higher_policy,"higher_order_hypothesis_limit":higher_limit,"higher_order_gate":hgate,
            "priorities":snap["priorities"],"strategy_allocation":snap["strategy_allocation"],"hypothesis_family_state":snap.get("hypothesis_family_state",{}),
            "controller_learning":snap.get("controller_learning",{}),"controller_capacity":capacity,"market_regime":snap.get("market_regime",{}),"actions":selected,"coverage_directives":directives,"multi_field_directives":pair_directives,"higher_order_directives":higher_directives,
            "coverage_debt":snap["coverage"].get("catalog_field_coverage",{}).get("coverage_debt"),
            "regime_coverage_debt":regime_state.get("coverage_debt") if regime_state.get("status")=="available" else None,
            "undermeasured_regimes":regime_state.get("undermeasured_regimes",[])[:12] if regime_state.get("status")=="available" else [],
            "family_concentration":snap["coverage"].get("family_concentration",0.0),
            "note":("Closed-loop mode is explicitly authorized: eligible catalog coverage gaps and exact co-available field pairs may create metadata-grounded speculative hypotheses, typed candidates, and bounded BRAIN simulations. Multi-field actions freeze the exact fields/datasets/market context and never substitute inputs. Every result is linked to an immutable hypothesis revision and audit trail." if mode=="closed_loop"
                    else "Evidence-only mode: coverage probes remain directives and ACE will not create hypotheses or simulations from them.")}


def _optimizer_state(run_id:str)->tuple[object,dict]:
    with SessionLocal() as db:
        row=db.query(M.OptimizerRun).filter_by(public_id=run_id,strategy="autonomous-controller").one_or_none()
        if not row: raise ValueError("unknown autonomous run")
        return row,_safe_load(row.state_json,{})


def create_autonomous_run(*, fresh_budget:int=10, action_limit:int=50, region:str="", delay:int|None=None,
                          priorities:dict|None=None, user_fields:list[str]|None=None, user_datasets:list[str]|None=None,
                          seed:int=17, experiment_id:str="", strategy_slots:int=20, autonomy_mode:str="evidence_only",
                          hypothesis_limit:int=3, candidates_per_hypothesis:int=4,
                          multi_field_hypothesis_limit:int=2, pair_scope:str="cross_dataset",
                          higher_order_policy:str="off", higher_order_hypothesis_limit:int=0)->dict:
    import time, uuid
    from . import repository as xrepo
    from .repository import audit
    plan=build_autonomous_plan(fresh_budget=fresh_budget,action_limit=action_limit,region=region,delay=delay,priorities=priorities,
                               user_fields=user_fields,user_datasets=user_datasets,seed=seed,strategy_slots=strategy_slots,
                               autonomy_mode=autonomy_mode,hypothesis_limit=hypothesis_limit,candidates_per_hypothesis=candidates_per_hypothesis,
                               multi_field_hypothesis_limit=multi_field_hypothesis_limit,pair_scope=pair_scope,
                               higher_order_policy=higher_order_policy,higher_order_hypothesis_limit=higher_order_hypothesis_limit)
    if not experiment_id:
        experiment_id=xrepo.create_experiment("autonomous_research","Autonomous Research Controller",
            "Bounded evidence acquisition and authorized closed-loop hypothesis research",str(plan.get("autonomy_mode") or "evidence_only"),
            {"fresh_calls":fresh_budget},{"scope":plan.get("scope"),"snapshot_fingerprint":plan.get("snapshot_fingerprint")})
    allocation=plan.get("strategy_allocation") or {}
    model_run_id=xrepo.record_model_run("autonomous-strategy-allocation",version=str(allocation.get("version") or "thompson-yield-v1"),
                                  training_fingerprint=str(plan.get("snapshot_fingerprint") or ""),
                                  calibration={"exploration_floor":allocation.get("exploration_floor",0),"scope":plan.get("scope",{})},
                                  state={"allocation":allocation.get("allocation",{}),"historical_state":allocation.get("state",{}),"seed":seed})
    learning=plan.get("controller_learning") or {}
    learning_model_id=xrepo.record_model_run("autonomous-controller-learning",version=str(learning.get("version") or "controller-yield-v1"),
        training_fingerprint=str(plan.get("snapshot_fingerprint") or ""),calibration={"scope":plan.get("scope",{})},state=learning)
    plan={**plan,"strategy_model_run_id":model_run_id,"controller_learning_model_run_id":learning_model_id}
    public_id=f"auto_{uuid.uuid4().hex[:16]}"; now=time.time()
    state={"plan":plan,"next_index":0,"fresh_spent":0,"history":[],"status":"planned","experiment_id":experiment_id,"parent_run_id":"",
           "strategy_reallocations":[]}
    with SessionLocal() as db:
        db.add(M.OptimizerRun(public_id=public_id,experiment_id=experiment_id,strategy="autonomous-controller",version=AUTONOMOUS_CONTROLLER_VERSION,
                              seed=int(seed),budget=max(0,int(fresh_budget)),spent=0,status="planned",state_json=json.dumps(state,sort_keys=True),created_at=now,updated_at=now));db.commit()
    audit("autonomy.plan.created",experiment_id=experiment_id,actor="controller",payload={"run_id":public_id,"snapshot_fingerprint":plan["snapshot_fingerprint"],
          "scope":plan["scope"],"autonomy_mode":plan.get("autonomy_mode"),"fresh_budget":plan["fresh_budget"],"priorities":plan["priorities"],
          "strategy_allocation":plan["strategy_allocation"]["allocation"]})
    return {"run_id":public_id,"plan":plan,"status":"planned"}


def autonomous_run_status(run_id:str)->dict:
    row,state=_optimizer_state(run_id)
    return {"run_id":row.public_id,"status":row.status,"version":row.version,"seed":row.seed,"budget":row.budget,"spent":row.spent,
            "created_at":row.created_at,"updated_at":row.updated_at,**state}


def execute_autonomous_run(run_id:str, *, progress=lambda **k:None, should_cancel=lambda:False)->dict:
    import time
    from . import robustness
    from .repository import audit
    row,state=_optimizer_state(run_id); plan=state.get("plan") or {}; actions=list(plan.get("actions") or [])
    index=max(0,int(state.get("next_index",0))); spent=max(0,int(state.get("fresh_spent",0))); budget=max(0,int(plan.get("fresh_budget",row.budget or 0)))
    history=list(state.get("history") or []); reallocations=list(state.get("strategy_reallocations") or [])
    exp=str(state.get("experiment_id") or row.experiment_id or "")
    with SessionLocal() as db:
        r=db.query(M.OptimizerRun).filter_by(public_id=run_id).one();r.status="running";r.updated_at=time.time();db.commit()
    audit("autonomy.run.started",experiment_id=exp,actor="controller",payload={"run_id":run_id,"snapshot_fingerprint":plan.get("snapshot_fingerprint"),
          "autonomy_mode":plan.get("autonomy_mode"),"resume_index":index,"fresh_remaining":max(0,budget-spent)})
    while index < len(actions) and spent < budget and not should_cancel():
        action=actions[index]; remaining=max(0,budget-spent); action_type=str(action.get("action_type") or "evidence")
        label="hypothesis research" if action_type=="hypothesis_research" else str(action.get("kind") or "evidence")
        progress(message=f"Autonomous {index+1}/{len(actions)} · {label}",done=index,total=len(actions),phase="autonomous",fresh_budget_remaining=remaining)
        audit("autonomy.action.selected",experiment_id=exp,candidate=action.get("candidate_fingerprint",""),actor="controller",
              payload={"run_id":run_id,"index":index,"action_type":action_type,"kind":action.get("kind"),"field":action.get("field"),"fields":action.get("fields"),
                       "score":action.get("score"),"basis":action.get("basis"),"fresh_remaining":remaining})
        if action_type=="hypothesis_research":
            out=_execute_hypothesis_research(action,experiment_id=exp,remaining=remaining,seed=int(row.seed or 17)+index*101,progress=progress,should_cancel=should_cancel)
            if out.get("strategy_state_after"):
                reallocations.append({"index":index,"field":action.get("field"),"model_run_id":out.get("strategy_model_run_id"),
                                      "state":out.get("strategy_state_after")})
        else:
            out=robustness.execute_action(action["candidate_fingerprint"],action["kind"],experiment_id=exp,max_fresh=remaining,progress=progress,should_cancel=should_cancel)
        delta=max(0,int(out.get("fresh_calls",0) or 0)); spent=min(budget,spent+delta)
        entry={"index":index,"action_type":action_type,"candidate_fingerprint":action.get("candidate_fingerprint"),"field":action.get("field"),
               "dataset":action.get("dataset"),"fields":action.get("fields") or ([action.get("field")] if action.get("field") else []),
               "datasets":action.get("datasets") or ([action.get("dataset")] if action.get("dataset") else []),"kind":action.get("kind"),"score":action.get("score"),"basis":action.get("basis"),
               "fresh_spent":delta,"fresh_total":spent,"result":out}
        history.append(entry); index+=1
        status="paused" if should_cancel() else "running"
        new_state={**state,"plan":plan,"next_index":index,"fresh_spent":spent,"history":history,"strategy_reallocations":reallocations,"status":status}
        with SessionLocal() as db:
            r=db.query(M.OptimizerRun).filter_by(public_id=run_id).one();r.spent=spent;r.status=status;r.state_json=json.dumps(new_state,sort_keys=True,default=str);r.updated_at=time.time();db.commit()
        audit("autonomy.action.completed",experiment_id=exp,candidate=action.get("candidate_fingerprint",""),actor="controller",
              payload={"run_id":run_id,"index":index-1,"action_type":action_type,"kind":action.get("kind"),"field":action.get("field"),"fields":action.get("fields"),
                       "fresh_spent":delta,"fresh_total":spent,"result_status":out.get("status","available"),
                       "hypothesis_id":out.get("hypothesis_id"),"hypothesis_revision_id":out.get("hypothesis_revision_id")})
        state=new_state
    final_status="paused" if should_cancel() else ("budget_exhausted" if spent>=budget and index<len(actions) else "done")
    final={**state,"plan":plan,"next_index":index,"fresh_spent":spent,"history":history,"strategy_reallocations":reallocations,"status":final_status,
           "fresh_remaining":max(0,budget-spent),"actions_executed":len(history),"actions_remaining":max(0,len(actions)-index)}
    with SessionLocal() as db:
        r=db.query(M.OptimizerRun).filter_by(public_id=run_id).one();r.spent=spent;r.status=final_status;r.state_json=json.dumps(final,sort_keys=True,default=str);r.updated_at=time.time();db.commit()
    audit("autonomy.run.finished",experiment_id=exp,actor="controller",payload={"run_id":run_id,"status":final_status,"fresh_spent":spent,
          "actions_executed":len(history),"actions_remaining":final["actions_remaining"],"strategy_reallocations":len(reallocations)})
    return {"run_id":run_id,**final}


def branch_autonomous_run(parent_run_id:str, *, fresh_budget:int|None=None, start_index:int|None=None)->dict:
    import copy, time, uuid
    from .repository import audit
    parent,state=_optimizer_state(parent_run_id); plan=copy.deepcopy(state.get("plan") or {})
    if not plan: raise ValueError("parent autonomous run has no frozen plan")
    index=int(state.get("next_index",0) if start_index is None else start_index); index=max(0,min(index,len(plan.get("actions") or [])))
    budget=int(plan.get("fresh_budget",parent.budget or 0) if fresh_budget is None else fresh_budget); budget=max(0,budget)
    plan["fresh_budget"]=budget
    public_id=f"auto_{uuid.uuid4().hex[:16]}"; now=time.time()
    child_state={"plan":plan,"next_index":index,"fresh_spent":0,"history":[],"status":"planned",
                 "experiment_id":state.get("experiment_id") or parent.experiment_id or "","parent_run_id":parent_run_id}
    with SessionLocal() as db:
        db.add(M.OptimizerRun(public_id=public_id,experiment_id=child_state["experiment_id"],strategy="autonomous-controller",
                              version=AUTONOMOUS_CONTROLLER_VERSION,seed=parent.seed,budget=budget,spent=0,status="planned",
                              state_json=json.dumps(child_state,sort_keys=True),created_at=now,updated_at=now));db.commit()
    audit("autonomy.run.branched",experiment_id=child_state["experiment_id"],actor="controller",
          payload={"parent_run_id":parent_run_id,"run_id":public_id,"snapshot_fingerprint":plan.get("snapshot_fingerprint"),"start_index":index,"fresh_budget":budget})
    return {"run_id":public_id,"parent_run_id":parent_run_id,"status":"planned","plan":plan,"next_index":index}


def terminate_autonomous_run(run_id:str)->dict:
    import time
    from .repository import audit
    row,state=_optimizer_state(run_id);state={**state,"status":"terminated"}
    with SessionLocal() as db:
        r=db.query(M.OptimizerRun).filter_by(public_id=run_id).one();r.status="terminated";r.state_json=json.dumps(state,sort_keys=True,default=str);r.updated_at=time.time();db.commit()
    audit("autonomy.run.terminated",experiment_id=state.get("experiment_id") or row.experiment_id or "",actor="user",payload={"run_id":run_id})
    return {"run_id":run_id,"status":"terminated"}



def autonomous_audit(run_id:str)->dict:
    """Human-readable bounded-autonomy audit trace for one controller run."""
    row,state=_optimizer_state(run_id); plan=state.get("plan") or {}; exp=str(state.get("experiment_id") or row.experiment_id or "")
    history=list(state.get("history") or []); planned=list(plan.get("actions") or [])
    with SessionLocal() as db:
        q=db.query(M.AuditEvent).filter(M.AuditEvent.event_type.like("autonomy.%"))
        if exp:q=q.filter(M.AuditEvent.experiment_id==exp)
        events=q.order_by(M.AuditEvent.created_at.asc()).all()
    event_rows=[]
    for e in events:
        payload=_safe_load(e.payload_json,{})
        if payload.get("run_id")!=run_id and payload.get("parent_run_id")!=run_id:continue
        event_rows.append({"event_id":e.event_id,"event_type":e.event_type,"actor":e.actor,"created_at":e.created_at,"payload":payload})
    actions=[]
    by_index={int(x.get("index",-1)):x for x in history if x.get("index") is not None}
    for i,a in enumerate(planned):
        h=by_index.get(i); result=(h or {}).get("result") or {}
        actions.append({"index":i,"status":"completed" if h else ("next" if i==int(state.get("next_index",0)) else "planned"),
                        "action_type":a.get("action_type"),"kind":a.get("kind"),"candidate_fingerprint":a.get("candidate_fingerprint"),
                        "fields":a.get("fields") or ([a.get("field")] if a.get("field") else []),
                        "datasets":a.get("datasets") or ([a.get("dataset")] if a.get("dataset") else []),
                        "market":a.get("market") or {},"score":a.get("score"),"cost":a.get("cost"),"basis":a.get("basis") or {},
                        "reason":a.get("reason"),"fresh_spent":(h or {}).get("fresh_spent",0),
                        "result_summary":{"status":result.get("status"),"hypothesis_id":result.get("hypothesis_id"),
                                          "hypothesis_revision_id":result.get("hypothesis_revision_id"),
                                          "generated_candidates":result.get("generated_candidates"),
                                          "cross_dataset":result.get("cross_dataset"),
                                          "measured_results":len((result.get("simulation") or {}).get("results") or [])} if h else None})
    return {"run_id":run_id,"status":row.status,"version":row.version,"scope":plan.get("scope",{}),
            "snapshot_fingerprint":plan.get("snapshot_fingerprint"),"autonomy_mode":plan.get("autonomy_mode"),
            "budget":{"fresh_budget":row.budget,"fresh_spent":row.spent,"fresh_remaining":max(0,int(row.budget or 0)-int(row.spent or 0))},
            "priorities":plan.get("priorities",{}),"strategy_allocation":(plan.get("strategy_allocation") or {}).get("allocation",{}),
            "higher_order_gate":plan.get("higher_order_gate",{}),"actions":actions,"events":event_rows,
            "boundedness":{"planned_actions":len(planned),"completed_actions":len(history),"next_index":state.get("next_index",0),
                           "fresh_spent_never_exceeds_budget":int(row.spent or 0)<=int(row.budget or 0)},
            "note":"Audit view reports the frozen planning basis, exact scope, budget use and measured action outcomes. It does not infer motives or rewrite evidence."}

def list_autonomous_runs(limit:int=50)->list[dict]:
    with SessionLocal() as db:
        rows=db.query(M.OptimizerRun).filter_by(strategy="autonomous-controller").order_by(M.OptimizerRun.created_at.desc()).limit(max(1,min(500,int(limit)))).all()
    out=[]
    for r in rows:
        st=_safe_load(r.state_json,{})
        out.append({"run_id":r.public_id,"status":r.status,"version":r.version,"seed":r.seed,"budget":r.budget,"spent":r.spent,"created_at":r.created_at,"updated_at":r.updated_at,
                    "snapshot_fingerprint":((st.get("plan") or {}).get("snapshot_fingerprint")),"scope":((st.get("plan") or {}).get("scope")),
                    "autonomy_mode":((st.get("plan") or {}).get("autonomy_mode","evidence_only")),"next_index":st.get("next_index",0),
                    "actions":len((st.get("plan") or {}).get("actions") or []),"parent_run_id":st.get("parent_run_id","")})
    return out
