from __future__ import annotations

import asyncio
import json
import time
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.core.jobs import jobs
from app.db.base import init_db, SessionLocal
from app.db import models as M
from app.experiment_core import repository, planner, robustness, regimes, regime_providers, graph as research_graph
from app.experiment_core.diversity import diversity_report, cluster_expressions
from app.experiment_core.memory import research_memory
from app.experiment_core.coverage import search_space_coverage, history_clusters, pnl_correlation_clusters
from app.experiment_core.intelligence import region_profile, field_profile, dataset_relationships, transfer_plan, empirical_transfer_ranking
from app.experiment_core.algorithms import MapElites, ThompsonBandit, TPEOptimizer, nsga2_select, nsga3_select
from app.experiment_core.statistics import block_bootstrap_mean_ci, probabilistic_sharpe, deflated_sharpe, cscv_pbo

PREFIX="/api/experiments"; router=APIRouter()

def on_startup(): init_db()

class ExperimentReq(BaseModel):
    kind:str="research";title:str="";goal:str="";policy:str="balanced";budget:dict=Field(default_factory=dict);context:dict=Field(default_factory=dict)

@router.post("")
def create(req:ExperimentReq): return {"experiment_id":repository.create_experiment(req.kind,req.title,req.goal,req.policy,req.budget,req.context)}

@router.get("/overview")
def overview(): return repository.overview()

@router.get("/planner")
def plan(limit:int=20): return {"actions":planner.next_best_actions(limit)}

@router.get("/alpha/{alpha_id}")
def dossier_by_alpha(alpha_id:str):
    with SessionLocal() as db:
        trial=db.query(M.Trial).filter_by(alpha_id=alpha_id,status="done").order_by(M.Trial.updated_at.desc()).first()
    if not trial:raise HTTPException(404,"No normalized trial is linked to this alpha yet")
    out=repository.candidate_dossier(trial.candidate_fingerprint)
    if not out:raise HTTPException(404,"Candidate dossier is unavailable")
    out["evidence_debt"]=planner.evidence_debt(trial.candidate_fingerprint)
    out["selected_trial_fingerprint"]=trial.fingerprint
    return out

@router.get("/candidates/{fingerprint}")
def dossier(fingerprint:str):
    out=repository.candidate_dossier(fingerprint)
    if not out:raise HTTPException(404,"Unknown candidate")
    out["evidence_debt"]=planner.evidence_debt(fingerprint);return out


@router.get("/trials/{trial_fingerprint}/reproducibility")
def trial_reproducibility(trial_fingerprint:str):
    out=repository.trial_reproducibility(trial_fingerprint)
    if not out: raise HTTPException(404,"Unknown trial")
    return out


@router.get("/candidates/{fingerprint}/dna")
def candidate_dna(fingerprint: str):
    out = repository.candidate_dna(fingerprint)
    if not out:
        raise HTTPException(404, "Unknown candidate")
    return out


@router.get("/candidates/{fingerprint}/lineage")
def candidate_lineage(fingerprint: str, depth: int = Query(3, ge=0, le=12),
                      direction: str = Query("both", pattern="^(ancestors|descendants|both)$")):
    out = repository.lineage_graph(fingerprint, depth=depth, direction=direction)
    if not out:
        raise HTTPException(404, "Unknown candidate")
    return out


@router.get("/graph/search")
def graph_search(q: str = "", limit: int = Query(50, ge=1, le=200)):
    return research_graph.search_graph(q, limit=limit)


@router.get("/graph/candidate/{fingerprint}")
def graph_candidate(fingerprint: str, depth: int = Query(4, ge=0, le=12),
                    direction: str = Query("both", pattern="^(ancestors|descendants|both)$")):
    out = research_graph.candidate_graph(fingerprint, depth=depth, direction=direction)
    if not out:
        raise HTTPException(404, "Unknown candidate")
    return out


@router.get("/graph/evolution/{run_id}")
def graph_evolution(run_id: int):
    out = research_graph.evolution_graph(run_id)
    if not out:
        raise HTTPException(404, "Unknown Evolution run")
    return out


@router.get("/graph/portfolio/{run_id}")
def graph_portfolio(run_id: str):
    out = research_graph.portfolio_graph(run_id)
    if not out:
        raise HTTPException(404, "Unknown portfolio run")
    return out


@router.get("/graph/hypothesis/{hypothesis_id}")
def graph_hypothesis(hypothesis_id: int):
    out = research_graph.hypothesis_graph(hypothesis_id)
    if not out:
        raise HTTPException(404, "Unknown hypothesis")
    return out


@router.get("/candidates/{fingerprint}/family")
def candidate_family(fingerprint: str, limit: int = Query(100, ge=1, le=1000)):
    out = repository.family_peers(fingerprint, limit=limit)
    if not out:
        raise HTTPException(404, "Unknown candidate")
    return out


@router.get("/memory")
def memory(limit_families: int = Query(100, ge=1, le=1000), region: str = "",
           delay: int | None = None, min_evidence: int = Query(3, ge=1, le=100),
           fail_threshold: float = Query(.80, ge=0, le=1)):
    return research_memory(limit_families=limit_families, region=region, delay=delay,
                           min_evidence=min_evidence, fail_threshold=fail_threshold)


@router.get("/coverage")
def coverage(region: str = "", delay: int | None = None, limit_cells: int = Query(100, ge=1, le=1000)):
    return search_space_coverage(region=region, delay=delay, limit_cells=limit_cells)


@router.get("/clusters")
def clusters(region: str = "", delay: int | None = None, limit: int = Query(300, ge=1, le=1000),
             k: int = Query(0, ge=0, le=32)):
    return history_clusters(region=region, delay=delay, limit=limit, k=k)


@router.get("/intelligence/regions/{region}")
def intelligence_region(region: str, instrument: str = "EQUITY", delay: int | None = None,
                        universe: str = "", top_n: int = Query(20, ge=1, le=100)):
    try:
        return region_profile(region=region, instrument=instrument, delay=delay, universe=universe, top_n=top_n)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/intelligence/fields/{field_id}")
def intelligence_field(field_id: str, instrument: str = "EQUITY", region: str = "",
                       delay: int | None = None, universe: str = "", top_n: int = Query(20, ge=1, le=100)):
    out = field_profile(field_id, region=region, instrument=instrument, delay=delay, universe=universe, top_n=top_n)
    if not out:
        raise HTTPException(404, "Field is not present in the synchronized catalog")
    return out


@router.get("/intelligence/dataset-relationships")
def intelligence_dataset_relationships(instrument: str = "EQUITY", region: str = "", delay: int | None = None,
                                       universe: str = "", dataset_ids: str = "", limit: int = Query(100, ge=1, le=500)):
    return dataset_relationships(region=region, instrument=instrument, delay=delay, universe=universe,
                                 dataset_ids=[x for x in dataset_ids.split(",") if x], limit=limit)


class TransferPlanReq(BaseModel):
    expression: str
    target_region: str
    target_delay: int = 1
    instrument: str = "EQUITY"
    target_universe: str = ""
    target_neutralization: str = ""
    substitutions: dict[str, str] = Field(default_factory=dict)
    allow_cross_dataset: bool = False


@router.post("/intelligence/transfer-plan")
def intelligence_transfer_plan(req: TransferPlanReq):
    try:
        return transfer_plan(**req.model_dump())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


class TransferRankingReq(BaseModel):
    expression: str
    source_region: str = ""
    target_regions: list[str] = Field(default_factory=list)
    target_delay: int = 1
    instrument: str = "EQUITY"
    limit: int = Field(20, ge=1, le=100)


@router.post("/intelligence/transfer-ranking")
def intelligence_transfer_ranking(req: TransferRankingReq):
    try:
        return empirical_transfer_ranking(**req.model_dump())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


class DiversityReq(BaseModel):
    expressions: list[str] = Field(default_factory=list, max_length=1000)
    reference_expressions: list[str] = Field(default_factory=list, max_length=2000)


class ClusterReq(BaseModel):
    expressions: list[str] = Field(default_factory=list, max_length=1000)
    k: int = Field(0, ge=0, le=32)


class PnlClusterReq(BaseModel):
    alpha_ids: list[str] = Field(default_factory=list, max_length=500)
    years: int = Field(4, ge=1, le=20)
    k: int = Field(0, ge=0, le=32)
    structural_weight: float = Field(0.25, ge=0, le=1)
    correlation_mode: str = Field("signed", pattern="^(signed|absolute)$")


@router.post("/diversity")
def diversity(req: DiversityReq):
    if not req.expressions:
        return {"count": 0, "unique_candidates": 0, "unique_families": 0, "rows": []}
    try:
        return diversity_report(req.expressions, req.reference_expressions)
    except Exception as exc:
        raise HTTPException(422, f"Unable to compute diversity: {exc}") from exc


@router.post("/clusters")
def cluster_batch(req: ClusterReq):
    if not req.expressions:
        return {"count": 0, "cluster_count": 0, "clusters": [], "method": "alpha-dna-kcenter-v1"}
    try:
        return cluster_expressions(req.expressions, k=req.k)
    except Exception as exc:
        raise HTTPException(422, f"Unable to cluster expressions: {exc}") from exc


@router.post("/clusters/pnl")
def cluster_pnl(req: PnlClusterReq):
    if len(req.alpha_ids) < 2:
        raise HTTPException(422, "Select at least two alpha IDs for PnL/correlation clustering")
    def task(progress, should_cancel):
        return pnl_correlation_clusters(alpha_ids=req.alpha_ids, years=req.years, k=req.k,
                                        structural_weight=req.structural_weight, correlation_mode=req.correlation_mode,
                                        progress=progress)
    return {"job_id": jobs.submit("pnl-correlation-clusters", task)}


class RobustnessReq(BaseModel):
    kind: str = ""
    fresh_budget: int = Field(8, ge=0, le=200)
    experiment_id: str = ""


@router.get("/candidates/{fingerprint}/diagnostics")
def candidate_diagnostics(fingerprint: str):
    out = robustness.diagnostic_summary(fingerprint)
    if not out:
        raise HTTPException(404, "Unknown candidate")
    return out


@router.get("/candidates/{fingerprint}/robustness-matrix")
def candidate_robustness_matrix(fingerprint: str):
    out = robustness.diagnostic_summary(fingerprint)
    if not out:
        raise HTTPException(404, "Unknown candidate")
    return out.get("decomposed_robustness") or {}


@router.get("/candidates/{fingerprint}/failure-analysis")
def candidate_failure_analysis(fingerprint: str):
    out = robustness.diagnostic_summary(fingerprint)
    if not out:
        raise HTTPException(404, "Unknown candidate")
    return out.get("failure_analysis") or {}


@router.get("/candidates/{fingerprint}/debugger")
def candidate_debugger(fingerprint: str):
    out = robustness.diagnostic_summary(fingerprint)
    if not out:
        raise HTTPException(404, "Unknown candidate")
    return out.get("expression_debugger") or {}


@router.get("/candidates/{fingerprint}/regimes")
def candidate_regimes(fingerprint: str):
    out = robustness.diagnostic_summary(fingerprint)
    if not out:
        raise HTTPException(404, "Unknown candidate")
    return out.get("regime_analysis") or {"status":"missing"}


@router.post("/candidates/{fingerprint}/robustness")
def run_robustness(fingerprint: str, req: RobustnessReq):
    if not repository.candidate_dossier(fingerprint): raise HTTPException(404,"Unknown candidate")
    def task(progress, should_cancel):
        if req.kind:
            return robustness.execute_action(fingerprint,req.kind,experiment_id=req.experiment_id,
                                             max_fresh=req.fresh_budget,progress=progress,should_cancel=should_cancel)
        return robustness.execute_plan(fingerprint,fresh_budget=req.fresh_budget,experiment_id=req.experiment_id,
                                       progress=progress,should_cancel=should_cancel)
    return {"job_id":jobs.submit("robustness",task)}

class ControlReq(BaseModel):
    fresh_budget:int=Field(10,ge=0,le=500)
    action_limit:int=Field(50,ge=1,le=500)
    experiment_id:str=""
    region:str=""
    delay:int|None=None
    seed:int=17
    strategy_slots:int=Field(20,ge=0,le=500)
    priorities:dict=Field(default_factory=dict)
    user_fields:list[str]=Field(default_factory=list)
    user_datasets:list[str]=Field(default_factory=list)
    autonomy_mode:str="evidence_only"   # evidence_only | closed_loop
    hypothesis_limit:int=Field(3,ge=0,le=20)
    candidates_per_hypothesis:int=Field(4,ge=1,le=12)
    multi_field_hypothesis_limit:int=Field(2,ge=0,le=20)
    pair_scope:str="cross_dataset"  # off | cross_dataset | same_and_cross
    higher_order_policy:str="off"  # off | evidence_gated
    higher_order_hypothesis_limit:int=Field(0,ge=0,le=10)

@router.post("/control/plan")
def control_plan(req:ControlReq):
    return planner.build_autonomous_plan(fresh_budget=req.fresh_budget,action_limit=req.action_limit,region=req.region,delay=req.delay,
                                         priorities=req.priorities,user_fields=req.user_fields,user_datasets=req.user_datasets,seed=req.seed,strategy_slots=req.strategy_slots,
                                         autonomy_mode=req.autonomy_mode,hypothesis_limit=req.hypothesis_limit,candidates_per_hypothesis=req.candidates_per_hypothesis,
                                         multi_field_hypothesis_limit=req.multi_field_hypothesis_limit,pair_scope=req.pair_scope,
                                         higher_order_policy=req.higher_order_policy,higher_order_hypothesis_limit=req.higher_order_hypothesis_limit)

@router.post("/control/run")
def control_run(req:ControlReq):
    created=planner.create_autonomous_run(fresh_budget=req.fresh_budget,action_limit=req.action_limit,region=req.region,delay=req.delay,
                                          priorities=req.priorities,user_fields=req.user_fields,user_datasets=req.user_datasets,seed=req.seed,
                                          experiment_id=req.experiment_id,strategy_slots=req.strategy_slots,autonomy_mode=req.autonomy_mode,
                                          hypothesis_limit=req.hypothesis_limit,candidates_per_hypothesis=req.candidates_per_hypothesis,
                                          multi_field_hypothesis_limit=req.multi_field_hypothesis_limit,pair_scope=req.pair_scope,
                                         higher_order_policy=req.higher_order_policy,higher_order_hypothesis_limit=req.higher_order_hypothesis_limit)
    run_id=created["run_id"]
    def task(progress,should_cancel): return planner.execute_autonomous_run(run_id,progress=progress,should_cancel=should_cancel)
    return {"job_id":jobs.submit("research-controller",task,checkpoint={"autonomous_run_id":run_id}),"run_id":run_id,"plan":created["plan"]}

@router.get("/control/{run_id}/audit")
def control_audit(run_id:str):
    try:return planner.autonomous_audit(run_id)
    except ValueError as exc:raise HTTPException(404,str(exc))


@router.post("/control/{run_id}/resume")
def control_resume(run_id:str):
    try: planner.autonomous_run_status(run_id)
    except ValueError as exc: raise HTTPException(404,str(exc))
    def task(progress,should_cancel): return planner.execute_autonomous_run(run_id,progress=progress,should_cancel=should_cancel)
    return {"job_id":jobs.submit("research-controller",task,checkpoint={"autonomous_run_id":run_id}),"run_id":run_id}

class ControlBranchReq(BaseModel):
    fresh_budget:int|None=Field(default=None,ge=0,le=500)
    start_index:int|None=Field(default=None,ge=0,le=500)

@router.post("/control/{run_id}/branch")
def control_branch(run_id:str, req:ControlBranchReq):
    try:return planner.branch_autonomous_run(run_id,fresh_budget=req.fresh_budget,start_index=req.start_index)
    except ValueError as exc:raise HTTPException(404,str(exc))

@router.post("/control/{run_id}/terminate")
def control_terminate(run_id:str):
    try:return planner.terminate_autonomous_run(run_id)
    except ValueError as exc:raise HTTPException(404,str(exc))

@router.get("/control/runs")
def control_runs(limit:int=Query(50,ge=1,le=500)):
    return {"runs":planner.list_autonomous_runs(limit)}

@router.get("/control/{run_id}")
def control_status(run_id:str):
    try:return planner.autonomous_run_status(run_id)
    except ValueError as exc:raise HTTPException(404,str(exc))



class MarketRegimeImportReq(BaseModel):
    region:str
    benchmark_id:str
    instrument:str="EQUITY"
    source_name:str=""
    source_type:str="user_import"
    methodology:dict=Field(default_factory=dict)
    metadata:dict=Field(default_factory=dict)
    rows:list[dict]=Field(default_factory=list)
    activate:bool=True


class MarketRegimeProviderFetchReq(BaseModel):
    provider:str="fred"
    region:str
    benchmark_series_id:str
    benchmark_id:str=""
    instrument:str="EQUITY"
    source_name:str=""
    start:str=""
    end:str=""
    auxiliary:dict[str,str]=Field(default_factory=dict)
    methodology:dict=Field(default_factory=dict)
    activate:bool=True
    max_staleness_days:int=Field(14,ge=0,le=90)

@router.get("/regimes/providers")
def regime_providers_catalog():
    return {"providers":regime_providers.provider_catalog()}

@router.post("/regimes/providers/fetch")
def regime_provider_fetch(req:MarketRegimeProviderFetchReq):
    try:
        fetched=regime_providers.fetch_provider(req.provider,benchmark_series_id=req.benchmark_series_id,auxiliary=req.auxiliary,
            start=req.start,end=req.end,max_staleness_days=req.max_staleness_days)
        meta={**(fetched.get("metadata") or {}),"provider_fetch":True}
        return regimes.import_series(region=req.region,benchmark_id=req.benchmark_id or fetched.get("benchmark_id") or req.benchmark_series_id,
            rows=fetched.get("rows") or [],instrument=req.instrument,source_name=req.source_name or f"{req.provider.upper()} · {req.benchmark_series_id}",
            source_type=f"provider:{req.provider}",methodology=req.methodology,metadata=meta,activate=req.activate)
    except ValueError as exc:
        raise HTTPException(400,str(exc))

@router.get("/regimes/sources")
def regime_sources(region:str="", instrument:str="EQUITY", limit:int=Query(100,ge=1,le=500)):
    return {"sources":regimes.list_series(region=region,instrument=instrument,limit=limit),
            "active":regimes.active_series(region=region,instrument=instrument) if region else None,
            "methodology_version":regimes.REGIME_METHOD_VERSION}

@router.post("/regimes/sources/import")
def regime_source_import(req:MarketRegimeImportReq):
    try:
        return regimes.import_series(region=req.region,benchmark_id=req.benchmark_id,rows=req.rows,instrument=req.instrument,
            source_name=req.source_name,source_type=req.source_type,methodology=req.methodology,metadata=req.metadata,activate=req.activate)
    except ValueError as exc:
        raise HTTPException(400,str(exc))

@router.get("/regimes/sources/{source_id}")
def regime_source(source_id:str, include_points:bool=False):
    try:return regimes.series_detail(source_id,include_points=include_points)
    except ValueError as exc:raise HTTPException(404,str(exc))

@router.post("/regimes/sources/{source_id}/activate")
def regime_source_activate(source_id:str):
    try:return regimes.activate_series(source_id)
    except ValueError as exc:raise HTTPException(404,str(exc))


@router.get("/optimizers")
def optimizers():
    return {"proposal_strategies":["llm","typed_grammar","enumeration","template","historical_neighbor","quality_diversity","surrogate","typed_gp","beam","hill_climb","simulated_annealing","tabu","mcts"],
            "selection":["NSGA-II","NSGA-III","MAP-Elites","successive-halving"],
            "parameter_optimization":["TPE","Bayesian-style surrogate UCB"],
            "allocation":["contextual Thompson sampling","conservative Q-learning"],
            "statistics":["block bootstrap","probabilistic Sharpe","deflated Sharpe","CSCV/PBO when prerequisites hold"]}

class StatsReq(BaseModel):
    values:list[float]=Field(default_factory=list);sharpe:float|None=None;trials:int=1;performance_matrix:list[list[float]]=Field(default_factory=list)

@router.post("/statistics")
def statistics(req:StatsReq):
    out={"bootstrap":block_bootstrap_mean_ci(req.values) if req.values else {"available":False,"reason":"no series"}}
    n=len(req.values)
    if req.sharpe is not None:
        out["probabilistic_sharpe"]=probabilistic_sharpe(req.sharpe,n=n)
        out["deflated_sharpe"]=deflated_sharpe(req.sharpe,n=n,trials=req.trials)
    if req.performance_matrix:out["pbo"]=cscv_pbo(req.performance_matrix)
    return out

@router.get("/jobs/{job_id}/events")
def event_stream(job_id:str,after:int=Query(0,ge=0)):
    async def stream():
        seq=after; idle=0
        while idle<120:
            rows=jobs.events(job_id,seq,100)
            if rows:
                idle=0
                for row in rows:
                    seq=max(seq,int(row["seq"]));yield f"id: {seq}\nevent: {row['type']}\ndata: {json.dumps(row,default=str)}\n\n"
            else:
                idle+=1;j=jobs.get(job_id)
                if j and j.get("status") in {"done","error","cancelled","interrupted"}:
                    yield f"event: terminal\ndata: {json.dumps({'status':j.get('status'),'id':job_id})}\n\n";break
                yield ": heartbeat\n\n"
            await asyncio.sleep(1)
    return StreamingResponse(stream(),media_type="text/event-stream",headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no"})

@router.get("/audit")
def audit(limit:int=100):
    with SessionLocal() as db:
        rows=db.query(M.AuditEvent).order_by(M.AuditEvent.created_at.desc()).limit(min(1000,max(1,limit))).all()
        return {"events":[{"event_id":r.event_id,"trace_id":r.trace_id,"experiment_id":r.experiment_id,"candidate_fingerprint":r.candidate_fingerprint,"trial_fingerprint":r.trial_fingerprint,"event_type":r.event_type,"actor":r.actor,"created_at":r.created_at,"payload":json.loads(r.payload_json or "{}")} for r in rows]}
