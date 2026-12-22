"""Simulate module — run alphas across universes/neutralizations, judge them against the
success gate, tag with the user's own tags, and store results. The gate thresholds default
by delay (delay 0 is strict on Sharpe/Fitness) but the caller may override."""

from __future__ import annotations

import math

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.core.jobs import jobs
from app.simulation import receipts, service
from typing import Literal
from uuid import uuid4
from app.brain import engine
from app.db.base import SessionLocal
from app.db import models as M
import json, hashlib, re, time
from sqlalchemy import select

PREFIX = "/api/simulate"
router = APIRouter()


@router.get("/gate")
def gate(delay: int = 1):
    """The default gate thresholds for a delay — the UI shows these and lets the user edit."""
    t = service.gate_thresholds(delay)
    return {"delay": delay, "sharpe": t["sharpe"], "fitness": t["fitness"],
            "max_turnover": 0.70, "max_corr": 0.70}


Policy = Literal["fresh", "prefer_cache", "cache_only"]


class Intent(BaseModel):
    request_id: str = Field(default="", max_length=128)
    lineage: dict[str,dict] = Field(default_factory=dict)
    account: str = Field(default="", max_length=128)
    cache_policy: Policy = "fresh"


def _start(req, kind, task, *, local_only=False, items=()):
    owner = engine.cached_user_profile().get("user_id") or ""
    if req.account and req.account != owner:
        raise HTTPException(409, "Tài khoản đã đổi. Kiểm tra lại trước khi chạy.")
    jid = uuid4().hex[:12]
    if not local_only:
        try:
            jid, created = receipts.claim(owner, req.request_id,
                [kind, req.model_dump(exclude={"request_id"})], items)
        except receipts.Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        if not created:
            return {"job_id": jid, "replayed": True}

    def wrapped(progress, should_cancel):
        token = receipts.current.set(receipts.Run(owner, jid, local_only))
        try:
            result = task(progress, should_cancel)
            if isinstance(result, dict) and req.lineage:
                result["lineage"] = {expr:info for expr, info in req.lineage.items() if expr in getattr(req,"expressions",[])}
            if not local_only and isinstance(result, dict):
                result["receipts"] = receipts.summary(owner, jid)
            return result
        finally:
            receipts.current.reset(token)

    return {"job_id": jobs.submit(kind, wrapped, job_id=jid, local_only=local_only)}


@router.get("/jobs/{jid}/receipts")
def receipt_history(jid: str):
    owner = engine.cached_user_profile().get("user_id")
    if not owner:
        raise HTTPException(409, "Chưa xác minh tài khoản.")
    return {"job_id": jid, "batches": receipts.history(owner, jid)}


@router.post("/jobs/{jid}/reconcile")
def reconcile_job(jid: str, req: Intent):
    if req.cache_policy == "cache_only":
        raise HTTPException(422, "Cache Only chỉ đọc biên nhận đã lưu.")
    owner = engine.cached_user_profile().get("user_id")
    if not owner or owner != req.account:
        raise HTTPException(409, "Tài khoản đã đổi.")
    rows = receipts.history(owner, jid)
    if not rows or not any(row["parent"] and any(c["unresolved"] for c in row["children"]) for row in rows):
        return {"job_id": jid, "batches": rows}
    if (jobs.get(jid) or {}).get("status") == "running":
        raise HTTPException(409, "Đang xử lý, chờ kết thúc trước khi đối soát.")
    session = engine.require_session()
    if engine.result_owner(session) != owner:
        raise HTTPException(409, "Không xác minh được chủ biên nhận.")
    return {"job_id": jid, "batches": receipts.reconcile(owner, jid, session)}


class SimulationReq(Intent):
    expressions: list[str]
    region: str = "USA"
    delay: int = 1
    instrument: str = "EQUITY"
    universes: list[str] = ["TOP3000"]
    neutralizations: list[str] = ["INDUSTRY"]
    decay: int = 4
    truncation: float = 0.08
    test_period: str = "P0Y"
    pasteurization: str = "ON"
    unit_handling: str = "VERIFY"
    nan_handling: str = "OFF"
    max_trade: str = "OFF"
    visualization: bool = False
    concurrency: int = 3
    limit_of_multi: int = 10
    max_turnover: float = 0.70
    max_corr: float = 0.70
    # thresholds — default by delay when not supplied
    min_sharpe: float | None = None
    min_fitness: float | None = None
    # user-chosen tags (nothing hardcoded)
    tag: str = ""
    winner_tag: str = ""
    winner_color: str = "GREEN"
    tag_winners_above: float = 1.0
    # optional deeper checks (correlations live in the submission check)
    check_submission: bool = False
    get_pnl: bool = False
    get_stats: bool = False
    # Config-level sampling: randomize ALL configs (expr×universe×neutralization) then take a range.
    randomize: bool = False
    range_from: int = 0
    range_to: int = 0        # 0 = to the end
    random_seed: int | None = None
    # Exact-cache policy is explicit. Legacy booleans remain accepted for saved clients.
    reuse_cache: bool = False      # legacy alias for prefer_cache
    force_refresh: bool = False    # legacy hard override to fresh
    # P8 orchestration is a policy layer over the same simulator. Custom preserves the manual
    # concurrency/batch controls; Economy/Balanced/Aggressive choose bounded adaptive caps.
    resource_profile: str = "custom"   # custom | economy | balanced | aggressive
    adaptive_orchestration: bool = True
    # Auto follow-up: re-run the strongest passing alphas with a test period in the same job.
    follow_up_test_period: str = ""    # e.g. "P3Y0M0D"; empty = off
    follow_up_max: int = 10


@router.post("/estimate")
def estimate(req: SimulationReq):
    """Explain exact semantic cache reuse before consuming BRAIN capacity."""
    _validate_market(req)
    out=service.estimate_exact_cache(
        owner=engine.cached_user_profile().get("user_id", ""), randomize=req.randomize, random_seed=req.random_seed,
        range_from=req.range_from, range_to=req.range_to, expressions=req.expressions,region=req.region,delay=req.delay,instrument=req.instrument,
        universes=req.universes,neutralizations=req.neutralizations,
        decay=req.decay,truncation=req.truncation,test_period=req.test_period,pasteurization=req.pasteurization,
        unit_handling=req.unit_handling,nan_handling=req.nan_handling,max_trade=req.max_trade,visualization=req.visualization,
        check_submission=req.check_submission,get_pnl=req.get_pnl,get_stats=req.get_stats)
    main = out["configurations"] if req.force_refresh or req.cache_policy == "fresh" else out["fresh"]
    follow = 0
    if (req.follow_up_test_period and req.cache_policy != "cache_only" and
            service.normalize_test_period(req.follow_up_test_period) != service.normalize_test_period(req.test_period)):
        follow = min(out["configurations"], max(1, int(req.follow_up_max or 10)))
    budget = 0 if req.cache_policy == "cache_only" else main + follow
    resource=service.orchestration.estimate_plan(fresh_configurations=budget,profile=req.resource_profile,
        requested_concurrency=req.concurrency,requested_batch_size=req.limit_of_multi,adaptive=req.adaptive_orchestration)
    return {"expressions":len(set(x.strip() for x in req.expressions if x.strip())),
            "configurations":out["configurations"],"reusable":out["cache_hits"],
            "new_configurations":out["fresh"],"max_new_simulations":budget,"follow_up_limit":follow,"random_seed":out["random_seed"],"batches":resource["initial_batches"],
            "resource_plan":resource,"queue":out["queue"][:1000]}


def _with_follow_up(main: dict, req, progress, should_cancel, min_sharpe, min_fitness) -> dict:
    """Run the follow-up stage: the strongest passing alphas again with a test period, same settings."""
    period = str(getattr(req, "follow_up_test_period", "") or "")
    if (not period or not isinstance(main, dict) or main.get("cancelled") or should_cancel()
            or set(main.get("failure_summary") or {}) - {"child_rejected"}):
        return main
    passing = sorted((r for r in (main.get("results") or []) if r.get("passed") and r.get("expr")),
                     key=lambda r: -(float(r.get("fitness") or 0)))[:max(1, int(req.follow_up_max or 10))]
    if not passing:
        return main
    if service.normalize_test_period(req.test_period) == service.normalize_test_period(period):
        return {**main, "follow_up": {"test_period": period, "tested": 0, "held_up": 0, "results": [],
                "cache_misses": 0, "fresh_calls": 0, "skipped": "same_period"}}
    configs = [{"expr": r["expr"], "universe": r.get("universe"), "neutralization": r.get("neutralization")} for r in passing]
    progress(message=f"Follow-up · {len(configs)} passing alpha(s) with a {period} test period", phase="follow_up")
    follow = service.run_simulation(
        expressions=[c["expr"] for c in configs], region=req.region, delay=req.delay, instrument=req.instrument,
        universes=list(dict.fromkeys(c["universe"] for c in configs)), neutralizations=list(dict.fromkeys(c["neutralization"] for c in configs)),
        explicit_configs=configs, decay=req.decay, truncation=req.truncation, test_period=period,
        pasteurization=req.pasteurization, unit_handling=req.unit_handling, nan_handling=req.nan_handling,
        max_trade=req.max_trade, visualization=req.visualization, concurrency=req.concurrency,
        limit_of_multi=req.limit_of_multi, max_turnover=req.max_turnover, min_sharpe=min_sharpe, min_fitness=min_fitness,
        max_corr=req.max_corr, tag="", winner_tag="", winner_color=req.winner_color, tag_winners_above=99,
        check_submission=False, get_pnl=False, get_stats=False, cache_policy="cache_only" if req.cache_policy == "cache_only" else "prefer_cache",
        resource_profile=req.resource_profile, adaptive_orchestration=req.adaptive_orchestration,
        progress=progress, should_cancel=should_cancel)
    held = follow.get("results") or []
    return {**main, "follow_up": {"test_period": period, "requested": len(configs), "tested": len(held),
              "cache_misses": follow.get("cache_misses", 0), "fresh_calls": follow.get("fresh_calls", 0),
              "held_up": sum(1 for r in held if r.get("passed")), "results": held,
              "errors": follow.get("errors", []), "cancelled": bool(follow.get("cancelled"))}}


def _validate_market(req):
    if not req.universes or not req.neutralizations or (
            req.region != "USA" and "universes" not in req.model_fields_set):
        raise HTTPException(422, "Chọn universe và neutralization cho thị trường này.")


@router.post("/run")
def run(req: SimulationReq):
    _validate_market(req)
    if not req.expressions:
        raise HTTPException(400, "No expressions to simulate.")
    policy = str(req.cache_policy or "").lower().strip()
    if req.force_refresh and policy != "cache_only":
        policy = "fresh"
    elif policy not in {"fresh", "prefer_cache", "cache_only"}:
        policy = "prefer_cache" if req.reuse_cache else "fresh"
    # Only prefer-cache needs an estimate to decide whether to check the live session.
    cache_est = None
    if policy == "prefer_cache":
        quote = estimate(req)
        cache_est = {"fresh": quote["max_new_simulations"]}
        if req.randomize:
            req.random_seed = quote["random_seed"]
    # Fresh always needs BRAIN. Prefer-cache needs BRAIN only for misses. Cache-only never contacts
    # BRAIN and may therefore be used while the session is offline.
    needs_brain = policy == "fresh" or (policy == "prefer_cache" and bool(cache_est and cache_est["fresh"] > 0))
    if needs_brain:
        try: engine.require_session_window(600)
        except engine.SessionExpired as e: raise HTTPException(409, str(e))
    t = service.gate_thresholds(req.delay)
    min_sharpe = req.min_sharpe if req.min_sharpe is not None else t["sharpe"]
    min_fitness = req.min_fitness if req.min_fitness is not None else t["fitness"]

    def task(progress, should_cancel):
        main = _run_main(progress, should_cancel)
        return _with_follow_up(main, req, progress, should_cancel, min_sharpe, min_fitness)

    def _run_main(progress, should_cancel):
        return service.run_simulation(
            expressions=req.expressions, region=req.region, delay=req.delay, instrument=req.instrument,
            universes=req.universes, neutralizations=req.neutralizations,
            decay=req.decay, truncation=req.truncation, test_period=req.test_period,
            pasteurization=req.pasteurization, unit_handling=req.unit_handling, nan_handling=req.nan_handling,
            max_trade=req.max_trade, visualization=req.visualization, concurrency=req.concurrency,
            limit_of_multi=req.limit_of_multi, max_turnover=req.max_turnover, min_sharpe=min_sharpe,
            min_fitness=min_fitness, max_corr=req.max_corr, tag=req.tag, winner_tag=req.winner_tag,
            winner_color=req.winner_color, tag_winners_above=req.tag_winners_above,
            check_submission=req.check_submission, get_pnl=req.get_pnl, get_stats=req.get_stats,
            randomize=req.randomize, range_from=req.range_from, range_to=req.range_to, random_seed=req.random_seed,
            reuse_cache=req.reuse_cache, force_refresh=req.force_refresh, cache_policy=policy,
            resource_profile=req.resource_profile, adaptive_orchestration=req.adaptive_orchestration,
            progress=progress, should_cancel=should_cancel)

    return _start(req, "simulate", task, local_only=req.cache_policy == "cache_only")


class StagedSimReq(SimulationReq):
    budget: int = 0              # max simulations; 0 = automatic from the staged estimate
    broaden: int = 2             # extra configurations for each promising expression
    bar_sharpe: float = 1.0      # promote when |Sharpe| reaches this (negatives are retried negated)
    bar_fitness: float = 0.7
    test_negations: bool = True


@router.post("/staged/plan")
def staged_plan(req: StagedSimReq):
    """Preview: configurations ranked by the user's own history, and manual vs staged cost."""
    from app.simulation import staged
    _validate_market(req)
    priors = staged.config_priors(req.region, req.delay, req.universes, req.neutralizations)
    n = len({x.strip() for x in req.expressions if x.strip()})
    summary = staged.estimate(n, len(priors), req.broaden)
    limit = min(int(req.budget or summary["staged_estimate"]), n * (1 + max(1, min(len(priors)-1, req.broaden))))
    follow = (min(limit, max(1,int(req.follow_up_max or 10))) if req.follow_up_test_period and req.cache_policy!="cache_only"
              and service.normalize_test_period(req.follow_up_test_period)!=service.normalize_test_period(req.test_period) else 0)
    return {"priors": priors, "expressions": n, **summary, "configurations":limit, "follow_up_limit":follow,
            "max_new_simulations":0 if req.cache_policy=="cache_only" else limit+follow}


@router.post("/staged/run")
def staged_run(req: StagedSimReq):
    """Auto-configured run: screen on the best configuration, broaden only promising expressions."""
    from app.simulation import staged
    _validate_market(req)
    if not req.expressions:
        raise HTTPException(400, "No expressions to simulate.")
    if req.cache_policy != "cache_only":
        try: engine.require_session_window(600)
        except engine.SessionExpired as e: raise HTTPException(409, str(e))
    t = service.gate_thresholds(req.delay)
    min_sharpe = req.min_sharpe if req.min_sharpe is not None else t["sharpe"]
    min_fitness = req.min_fitness if req.min_fitness is not None else t["fitness"]

    def task(progress, should_cancel):
        def simulate(expressions, explicit_configs, stage):
            return service.run_simulation(
                expressions=expressions, region=req.region, delay=req.delay, instrument=req.instrument,
                universes=list(dict.fromkeys(c["universe"] for c in explicit_configs)),
                neutralizations=list(dict.fromkeys(c["neutralization"] for c in explicit_configs)),
                explicit_configs=explicit_configs, decay=req.decay, truncation=req.truncation, test_period=req.test_period,
                pasteurization=req.pasteurization, unit_handling=req.unit_handling, nan_handling=req.nan_handling,
                max_trade=req.max_trade, visualization=req.visualization, concurrency=req.concurrency,
                limit_of_multi=req.limit_of_multi, max_turnover=req.max_turnover, min_sharpe=min_sharpe,
                min_fitness=min_fitness, max_corr=req.max_corr, tag=req.tag, winner_tag=req.winner_tag,
                winner_color=req.winner_color, tag_winners_above=req.tag_winners_above,
                check_submission=req.check_submission, get_pnl=req.get_pnl, get_stats=req.get_stats,
                cache_policy="cache_only" if req.cache_policy == "cache_only" else "prefer_cache", resource_profile=req.resource_profile,
                adaptive_orchestration=req.adaptive_orchestration, progress=progress, should_cancel=should_cancel)
        result = staged.run_staged(simulate=simulate, expressions=req.expressions, region=req.region, delay=req.delay,
                                 universes=req.universes, neutralizations=req.neutralizations,
                                 budget=req.budget, broaden=req.broaden, bar_sharpe=req.bar_sharpe,
                                 bar_fitness=req.bar_fitness, test_negations=req.test_negations,
                                 progress=progress, should_cancel=should_cancel)
        return _with_follow_up(result, req, progress, should_cancel, min_sharpe, min_fitness)

    return _start(req, "simulate", task, local_only=req.cache_policy == "cache_only")


class TransferSimReq(Intent):
    study_id: int
    expressions: list[str]
    neutralizations: list[str] = ["INDUSTRY"]
    decay: int = 4
    truncation: float = .08
    test_period: str = "P0Y0M0D"
    concurrency: int = 3
    limit_of_multi: int = 10
    tag: str = ""
    winner_tag: str = ""
    check_submission: bool = False
    context_settings: list[dict] = Field(default_factory=list)
    pasteurization: str = "ON"
    unit_handling: str = "VERIFY"
    nan_handling: str = "OFF"
    max_trade: str = "OFF"
    visualization: bool = False
    max_turnover: float = .70
    max_corr: float = .70
    min_sharpe: float | None = None
    min_fitness: float | None = None
    randomize: bool = False
    range_from: int = 0
    range_to: int = 0


def _transfer_row(study_id:int):
    with SessionLocal() as db:
        row=db.get(M.TransferStudy,study_id)
        if not row or not row.active: raise HTTPException(404,"Active transfer study not found.")
        contexts=json.loads(row.contexts_json or "[]")
        if row.status!="ready" or not json.loads(row.selected_fields_json or "[]"):
            raise HTTPException(409,"Finish the shared-field comparison before simulation.")
        return row.instrument,contexts,set(json.loads(row.selected_fields_json or "[]"))


def _transfer_contexts(instrument:str, saved:list[dict], requested:list[dict], fallback_neuts:list[str]):
    """Expand each verified region/delay into the universes chosen on the Simulation screen."""
    choices={(str(x.get("region")),int(x.get("delay",1))):x for x in requested}
    expanded=[]
    for base in saved:
        region,delay=str(base["region"]),int(base["delay"])
        picked=choices.get((region,delay),{})
        universes=list(dict.fromkeys(str(x) for x in (picked.get("universes") or [base.get("universe")]) if x))
        neutralizations=list(dict.fromkeys(str(x) for x in (picked.get("neutralizations") or base.get("neutralizations") or fallback_neuts or ["INDUSTRY"]) if x))
        for universe in universes:
            valid_region,valid_delay,valid_universe=engine.valid_combo(instrument,region,delay,universe)
            if valid_region!=region or int(valid_delay)!=delay or valid_universe!=universe:
                raise HTTPException(400,f"{region} D{delay} does not offer universe {universe}.")
            expanded.append({"region":region,"delay":delay,"universe":universe,"neutralizations":neutralizations})
    return expanded


@router.post("/transfer/estimate")
def transfer_estimate(req:TransferSimReq):
    if req.cache_policy == "cache_only":
        raise HTTPException(422, "Chế độ này cần BRAIN. Cache Only đang bật.")
    instrument,saved,_=_transfer_row(req.study_id)
    contexts=_transfer_contexts(instrument,saved,req.context_settings,req.neutralizations)
    expressions=list(dict.fromkeys(x.strip() for x in req.expressions if x.strip()))
    configurations=sum(max(1,len(x.get("neutralizations") or req.neutralizations or ["INDUSTRY"])) for x in contexts)
    return {"study_id":req.study_id,"expressions":len(expressions),"contexts":contexts,
            "context_configurations":configurations,
            "configurations":len(expressions)*configurations}


@router.post("/transfer/run")
def transfer_run(req:TransferSimReq):
    if req.cache_policy == "cache_only":
        raise HTTPException(422, "Chế độ này cần BRAIN. Cache Only đang bật.")
    if not req.expressions: raise HTTPException(400,"No expressions to simulate.")
    instrument,saved_contexts,_allowed_fields=_transfer_row(req.study_id)
    contexts=_transfer_contexts(instrument,saved_contexts,req.context_settings,req.neutralizations)
    try: engine.require_session_window(600)
    except engine.SessionExpired as exc: raise HTTPException(409,str(exc))
    def task(progress,should_cancel):
        with SessionLocal() as db:
            for expression in dict.fromkeys(x.strip() for x in req.expressions if x.strip()):
                fp=hashlib.sha256(re.sub(r"\s+","",expression).lower().encode()).hexdigest()
                if not db.scalar(select(M.TransferCandidate).where(M.TransferCandidate.study_id==req.study_id,M.TransferCandidate.fingerprint==fp)):
                    db.add(M.TransferCandidate(study_id=req.study_id,expression=expression,fingerprint=fp,origin="simulation"))
            study=db.get(M.TransferStudy,req.study_id); study.status="simulating"; study.updated_at=time.time(); db.commit()
        try:
            return service.run_transfer_study(study_id=req.study_id,expressions=req.expressions,contexts=contexts,
                instrument=instrument,neutralizations=req.neutralizations,decay=req.decay,truncation=req.truncation,
                test_period=req.test_period,concurrency=req.concurrency,limit_of_multi=req.limit_of_multi,
                tag=req.tag,winner_tag=req.winner_tag,check_submission=req.check_submission,
                pasteurization=req.pasteurization,unit_handling=req.unit_handling,nan_handling=req.nan_handling,
                max_trade=req.max_trade,visualization=req.visualization,max_turnover=req.max_turnover,
                max_corr=req.max_corr,min_sharpe=req.min_sharpe,min_fitness=req.min_fitness,
                randomize=req.randomize,range_from=req.range_from,range_to=req.range_to,
                progress=progress,should_cancel=should_cancel)
        finally:
            with SessionLocal() as db:
                study=db.get(M.TransferStudy,req.study_id)
                if study: study.status="ready"; study.updated_at=time.time(); db.commit()
    return _start(req, "transfer-simulation", task)


class SweepReq(Intent):
    expressions: list[str]
    regions: list[str]
    delay: int = 1
    instrument: str = "EQUITY"
    neutralizations: list[str] = ["INDUSTRY"]
    decay: int = 4
    truncation: float = 0.08
    concurrency: int = 3
    limit_of_multi: int = 10
    tag: str = ""
    winner_tag: str = ""
    home_region: str = ""   # where the alpha was built — ground truth for its datafields


@router.post("/sweep")
def sweep(req: SweepReq):
    """Cross-region auto-sweep with per-region scopes."""
    if req.cache_policy == "cache_only":
        raise HTTPException(422, "Chế độ này cần BRAIN. Cache Only đang bật.")
    if not req.expressions:
        raise HTTPException(400, "No expressions to sweep.")
    if not req.regions:
        raise HTTPException(400, "Pick at least one region.")
    try: engine.require_session_window(600)
    except engine.SessionExpired as e: raise HTTPException(409, str(e))

    def task(progress, should_cancel):
        return service.run_cross_region_sweep(
            expressions=req.expressions, regions=req.regions, delay=req.delay, instrument=req.instrument,
            neutralizations=req.neutralizations, decay=req.decay, truncation=req.truncation,
            concurrency=req.concurrency, limit_of_multi=req.limit_of_multi, tag=req.tag,
            winner_tag=req.winner_tag, home_region=req.home_region,
            progress=progress, should_cancel=should_cancel)

    return _start(req, "cross-region-sweep", task)


class BatchScope(SimulationReq):
    instrument: Literal["EQUITY"]
    region: str = Field(pattern=r"^[A-Z0-9_]+$")
    delay: int = Field(strict=True, ge=0)
    universes: list[str] = Field(min_length=1)
    neutralizations: list[str] = Field(min_length=1)
    decay: int = Field(ge=0)
    truncation: float = Field(ge=0, le=1)
    test_period: str = Field(pattern=r"^P(?:\d+Y(?:\d+M)?(?:\d+D)?|\d+M(?:\d+D)?|\d+D)$")


class BatchReq(Intent):
    batches: list[dict]                 # [{label, expressions:[...]}]
    region: str = "USA"
    delay: int = 1
    universes: list[str] = ["TOP3000"]
    neutralizations: list[str] = ["INDUSTRY"]
    decay: int = 4
    truncation: float = 0.08
    concurrency: int = 3
    limit_of_multi: int = 10
    test_period: str = "P0Y0M0D"
    min_sharpe: float | None = None
    min_fitness: float | None = None
    tag: str = ""
    winner_tag: str = ""


@router.post("/batch")
def batch(req: BatchReq):
    """Queue several expression batches to run sequentially, unattended, in one background job."""
    if not req.batches:
        raise HTTPException(400, "The queue is empty.")
    batches = []
    items = []
    for index, batch_item in enumerate(req.batches, 1):
        try:
            scope = BatchScope(**batch_item["settings"], expressions=batch_item["expressions"])
            if (not scope.expressions or any(not s.strip() for s in scope.expressions)
                    or any(not re.fullmatch("[A-Z0-9_]+", name)
                           for name in scope.universes + scope.neutralizations)):
                raise ValueError()
            if scope.account and scope.account != req.account:
                raise ValueError()
            if req.cache_policy == "cache_only" or "cache_policy" not in scope.model_fields_set:
                scope.cache_policy = req.cache_policy
            key = batch_item.get("item_id")
            if key is not None and (not isinstance(key, str) or not 1 <= len(key) <= 128):
                raise ValueError()
            if key and scope.cache_policy != "cache_only":
                items.append(key)
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(422, f"Batch {index} thiếu hoặc sai cấu hình. Kiểm tra lại từng mục.") from exc
        normalized = scope.model_dump(exclude={"expressions"})
        for name in ("concurrency", "limit_of_multi", "tag", "winner_tag"):
            if name not in scope.model_fields_set:
                normalized[name] = getattr(req, name)
        batches.append({**batch_item, "settings": normalized})
    local = all(b["settings"]["cache_policy"] == "cache_only" for b in batches)
    if not local:
        try: engine.require_session_window(600)
        except engine.SessionExpired as e: raise HTTPException(409, str(e))
        for item in batches:
            cfg = item["settings"]
            if cfg["cache_policy"] != "cache_only":
                try:
                    service.require_exact_scope(**cfg)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc

    def task(progress, should_cancel):
        return service.run_batch(
            batches=batches, region=req.region, delay=req.delay, universes=req.universes,
            neutralizations=req.neutralizations, decay=req.decay, truncation=req.truncation, test_period=req.test_period,
            concurrency=req.concurrency, limit_of_multi=req.limit_of_multi, min_sharpe=req.min_sharpe, min_fitness=req.min_fitness,
            tag=req.tag, winner_tag=req.winner_tag, progress=progress, should_cancel=should_cancel)

    return _start(req, "batch-queue", task, local_only=local, items=items)


@router.post("/walkforward")
def walkforward(req: SweepReq):
    if req.cache_policy == "cache_only":
        raise HTTPException(422, "Chế độ này cần BRAIN. Cache Only đang bật.")
    """Walk-forward robustness: run the expressions at both delay 1 and delay 0 in one region."""
    if not req.expressions:
        raise HTTPException(400, "No expressions.")
    try: engine.require_session_window(600)
    except engine.SessionExpired as e: raise HTTPException(409, str(e))
    region = req.regions[0] if req.regions else "USA"

    def task(progress, should_cancel):
        return service.run_walk_forward(
            expressions=req.expressions, region=region, instrument=req.instrument,
            neutralizations=req.neutralizations, decay=req.decay, truncation=req.truncation,
            concurrency=req.concurrency, limit_of_multi=req.limit_of_multi, tag=req.tag,
            winner_tag=req.winner_tag, progress=progress, should_cancel=should_cancel)

    return _start(req, "walk-forward", task)


@router.get("/jobs/{jid}")
def job(jid: str):
    j = jobs.get(jid)
    if not j:
        raise HTTPException(404, "no such job")
    return j


@router.post("/jobs/{jid}/cancel")
def cancel(jid: str):
    return {"cancelled": jobs.cancel(jid)}


@router.get("/results")
def results(limit: int = 200):
    return service.list_results(limit)
