"""Simulation engine + the success gate.

Simulates generated alphas (regular FastExpr) across the chosen universes and
neutralizations, then judges each against ONE explicit gate. An alpha is a verified
success only if EVERY metric passes with a positive expected direction:

  Sharpe >= threshold   (delay 0: 2.69, else 1.58)
  Fitness >= threshold  (delay 0: 1.5,  else 1.0)
  |Turnover| < 0.70
  in-sample tests: no FAIL
  self / prod / powerpool correlation < 0.70   (only when the submission check is run)

Winners (|fitness| over a user threshold) and every kept alpha are tagged with the user's
OWN chosen tags — nothing hardcoded. Passing/strong alphas also credit the diversity
engine's usage table by |fitness|, so what actually WORKED steers future generation.

Reuses the studio engine (ace_lib) via the brain adapter.
"""

from __future__ import annotations

import json
import math
import re
import time
from contextlib import ExitStack
from functools import partial, wraps
from multiprocessing.pool import ThreadPool

from app.brain import engine
import ace_lib as ace  # noqa: E402

from app.db.base import SessionLocal
from app.experiment_core import repository as xrepo
from app.core.research_policy import get_policy
from app.experiment_core.identity import configuration_payload, trial_fingerprint
from app.simulation import orchestration, receipts
from app.db import models as M
from app.generation.service import _operators_in, _fields_in, _leaf_idents  # reuse AST walkers

# Fields that exist in every equity region — never worth a per-region lookup (price/volume + the
# standard group fields). Anything else in an expression is verified against the region's data.
_UNIVERSAL = {
    "open", "close", "high", "low", "volume", "vwap", "returns", "cap", "adv20", "sharesout",
    "dividend", "split", "assets", "liabilities", "sales", "ebit", "ebitda",
    "industry", "subindustry", "sector", "market", "country", "exchange", "currency",
}
from sqlalchemy import select, desc, func


def simulation_alpha_type(region: str) -> str:
    """BRAIN requires REGION_AGNOSTIC for the synthetic ALL region; every other market uses REGULAR."""
    return "REGION_AGNOSTIC" if str(region or "").strip().upper() == "ALL" else "REGULAR"


def normalize_test_period(v) -> str:
    """Accept flexible in-sample test-period inputs and return BRAIN's canonical P<Y>Y<M>M<D>D:
      • "" / None                 -> "P0Y0M0D" (no IS test period)
      • 1 / "1" / "2"             -> that many YEARS -> "P1Y0M0D"
      • "P1Y"                     -> "P1Y0M0D"
      • "P0Y6M"  ("6 months")     -> "P0Y6M0D"
      • "6M" / "18m"              -> "P0Y18M0D"
      • "P0Y0M0D"                 -> unchanged
    Anything unparseable falls back to the safe "P0Y0M0D"."""
    if v is None:
        return "P0Y0M0D"
    s = str(v).strip().upper()
    if not s:
        return "P0Y0M0D"
    if re.fullmatch(r"\d+", s):              # bare number => years
        return f"P{int(s)}Y0M0D"
    if re.fullmatch(r"\d+[YMD]", s):         # "6M" => "P6M" for the parser below
        s = "P" + s
    m = re.fullmatch(r"P(?:(\d+)Y)?(?:(\d+)M)?(?:(\d+)D)?", s)
    if not m or not any(m.groups()):
        return "P0Y0M0D"
    y, mo, d = (int(g) if g else 0 for g in m.groups())
    return f"P{y}Y{mo}M{d}D"


def _dedup_expressions(exprs: list) -> tuple[list, int]:
    """Drop near-duplicate expressions (identical after whitespace/case is normalized) so we don't
    spend simulations on the same alpha twice within a batch. Order-preserving."""
    seen, kept = set(), []
    for e in exprs:
        key = re.sub(r"\s+", "", str(e)).lower()
        if key and key not in seen:
            seen.add(key)
            kept.append(e)
    return kept, len(exprs) - len(kept)


def _valid_neuts(instrument: str, region: str, neutralizations: list, progress=None) -> list:
    """Drop any neutralization the region/instrument doesn't offer (e.g. a stale COUNTRY choice on
    USA) so it never becomes an alpha config BRAIN rejects with a 400. If none survive, fall back to
    a valid one; if the option set is unknown, leave the list untouched."""
    try:
        valid = engine.valid_neutralizations(instrument, region)
    except Exception:
        valid = set()
    if not valid:
        return neutralizations
    kept = [n for n in neutralizations if n in valid]
    dropped = [n for n in neutralizations if n not in valid]
    if dropped and progress:
        try:
            progress(log=f"skipping neutralization(s) not available for {region}: {', '.join(sorted(set(dropped)))}")
        except Exception:
            pass
    if kept:
        return kept
    return ["INDUSTRY"] if "INDUSTRY" in valid else [sorted(valid)[0]]


def _valid_universes(instrument: str, region: str, delay: int, universes: list, progress=None) -> list:
    """Keep only universes currently offered for an exact market context.  Historic alphas may
    reference retired universes (for example ILLIQUID_MINVOL1M); those must never be resubmitted.
    If every requested universe is stale, use the first currently offered universe.  Unknown
    option state preserves the request so ordinary offline/cache behavior remains unchanged.
    """
    try:
        valid = list(engine.valid_universes(instrument, region, int(delay)))
    except Exception:
        valid = []
    if not valid:
        return universes
    kept = [u for u in universes if u in valid]
    dropped = [u for u in universes if u not in valid]
    if dropped and progress:
        try:
            progress(log=f"replacing unavailable universe(s) for {region} D{delay}: {', '.join(sorted(set(dropped)))}")
        except Exception:
            pass
    return kept if kept else [valid[0]]


def gate_thresholds(delay: int) -> dict:
    """Delay-0 alphas are judged far more strictly on Sharpe (and Fitness)."""
    if int(delay) == 0:
        return {"sharpe": 2.69, "fitness": 1.5}
    return {"sharpe": 1.58, "fitness": 1.0}


def _num(v):
    try:
        f = float(v)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except (TypeError, ValueError):
        return None


def _norm_turnover(t):
    if t is None:
        return None
    t = abs(t)
    return t / 100.0 if t > 1.5 else t   # BRAIN may give 0.42 or 42


def _corr_from_submission(df, *needles) -> float | None:
    """Pull a correlation value out of the submission-check DataFrame by fuzzy name match."""
    if df is None or getattr(df, "empty", True) or "name" not in df.columns:
        return None
    for _, row in df.iterrows():
        nm = str(row.get("name", "")).lower()
        if all(n in nm for n in needles):
            return _num(row.get("value"))
    return None


def _credit_usage(region: str, operators: list, fields: list, fitness: float) -> None:
    """Credit successful research with one SQLite UPSERT instead of SELECT+UPDATE per token."""
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    now=time.time(); score=abs(float(fitness or 0))
    payload=[]
    for kind,keys in (("operator",operators),("field",fields)):
        for key in dict.fromkeys(str(x) for x in keys if str(x)):
            payload.append({"kind":kind,"key":key,"region":region,"count":1,"sum_abs_fitness":score,"last_at":now})
    if not payload:return
    stmt=sqlite_insert(M.Usage).values(payload)
    stmt=stmt.on_conflict_do_update(
        index_elements=[M.Usage.kind,M.Usage.key,M.Usage.region],
        set_={"count":M.Usage.count+1,
              "sum_abs_fitness":M.Usage.sum_abs_fitness+stmt.excluded.sum_abs_fitness,
              "last_at":now})
    with SessionLocal() as db:
        db.execute(stmt);db.commit()


def _owned_hits(hits, owner):
    """Legacy trials have no owner column. Verify them via the matching result."""
    if not hits:
        return hits
    if not owner:
        return {}
    unknown = list({row["alpha_id"] for row in hits.values() if row.get("alpha_id")
                    and not row.get("alpha_owner")})
    verified = set()
    if unknown:
        with SessionLocal() as db:
            for start in range(0, len(unknown), 500):
                verified.update(db.scalars(select(M.SimResult.alpha_id).where(
                    M.SimResult.alpha_id.in_(unknown[start:start+500]), M.SimResult.alpha_owner == owner)))
    return {fp: row for fp, row in hits.items() if row.get("alpha_owner") == owner
            or (not row.get("alpha_owner") and row.get("alpha_id") in verified)}


def select_range(items, randomize, random_seed, range_from, range_to):
    import random
    seed = (random.SystemRandom().randrange(2**31) if randomize and random_seed is None
            else int(random_seed or 0))
    selected = list(items)
    if randomize:
        random.Random(seed).shuffle(selected)
    lo = max(0, int(range_from or 0))
    hi = int(range_to) if range_to and range_to > 0 else len(items)
    return selected[lo:hi], seed


def estimate_exact_cache(*, owner=None, randomize=False, random_seed=None, range_from=0, range_to=0, expressions, region, delay, universes, neutralizations, decay, truncation,
                         test_period, pasteurization, unit_handling, nan_handling, max_trade, visualization,
                         check_submission=False, get_pnl=False, get_stats=False, instrument="EQUITY") -> dict:
    """Estimate exact semantic reuse with one bulk SQLite lookup instead of N DB sessions."""
    test_period=normalize_test_period(test_period)
    exprs,_=_dedup_expressions([e.strip() for e in expressions if e and e.strip()])
    queue=[]; lookups=[]
    for expr in exprs:
        for universe in universes:
            for neutralization in neutralizations:
                cfg=configuration_payload(instrument=instrument,region=region,delay=delay,universe=universe,neutralization=neutralization,
                    decay=decay,truncation=truncation,test_period=test_period,pasteurization=pasteurization,unit_handling=unit_handling,
                    nan_handling=nan_handling,max_trade=max_trade,visualization=visualization,check_submission=check_submission,get_pnl=get_pnl,get_stats=get_stats,
                    simulation_version="ace-sim-v2")
                fp=trial_fingerprint(expr,cfg)
                queue.append({"expression":expr,"universe":universe,"neutralization":neutralization,"cached":False,
                              "trial_fingerprint":fp})
                lookups.append((expr,cfg))
    selected, seed = select_range(list(zip(queue, lookups)), randomize, random_seed, range_from, range_to)
    queue = [pair[0] for pair in selected]
    lookups = [pair[1] for pair in selected]
    hits={}
    if get_policy().get("exact_cache", True) and lookups:
        if len(lookups)==1:
            one=xrepo.cached_trial(*lookups[0])
            if one:hits[str(one.get("trial_fingerprint") or queue[0]["trial_fingerprint"])]=one
        else:
            hits=xrepo.cached_trials(lookups)
    if owner is not None:
        hits = _owned_hits(hits, owner)
    for item in queue:
        item["cached"]=item["trial_fingerprint"] in hits
    cache_hits=sum(1 for x in queue if x["cached"])
    return {"random_seed":seed,"configurations":len(queue),"cache_hits":cache_hits,"fresh":len(queue)-cache_hits,"queue":queue}


def _with_permits(run):
    @wraps(run)
    def guarded(**kwargs):
        with ExitStack() as permits:
            return run(permits, **kwargs)
    return guarded


def require_exact_scope(*, instrument, region, delay, universes, neutralizations, **_):
    """Never substitute another market for a pinned request, even with stale options."""
    records = [r for r in engine.get_options().get("records", [])
               if r.get("instrument") == instrument and r.get("region") == region
               and str(r.get("delay")) == str(delay)]
    if (instrument != "EQUITY" or not universes or not neutralizations or
            any(not any(u in r.get("universes", []) and n in r.get("neutralizations", [])
                        for r in records) for u in universes for n in neutralizations)):
        raise ValueError(f"Chưa xác minh được cấu hình {instrument} {region} D{delay} "
                         f"{universes} {neutralizations}. Không tự đổi phạm vi.")


@_with_permits
def run_simulation(permits, /, *, expressions, region, delay, universes, neutralizations, decay, truncation,
                   test_period, pasteurization, unit_handling, nan_handling, max_trade, visualization,
                   concurrency, limit_of_multi, max_turnover, min_sharpe, min_fitness, max_corr,
                   tag, winner_tag, winner_color, tag_winners_above,
                   check_submission, get_pnl, get_stats, progress, should_cancel, instrument="EQUITY",
                   randomize=False, range_from=0, range_to=0, transfer_study_id=0, random_seed=None, experiment_id="",
                   reuse_cache=False, force_refresh=False, cache_policy="", brain_batch_timeout=1800,
                   resource_profile="custom", adaptive_orchestration=True, explicit_configs=None,
                   alpha_source="simulation") -> dict:
    import multiprocessing
    import threading
    test_period = normalize_test_period(test_period)
    # Resolve cache policy before any market-option lookup. Cache-only is deliberately offline:
    # it must not call BRAIN merely to validate a neutralization before looking up an exact local
    # configuration fingerprint. Fresh/prefer-cache runs still protect live calls from stale options.
    resolved_cache_policy = str(cache_policy or "").lower().strip()
    operation = receipts.current.get()
    if operation and operation.local_only:
        resolved_cache_policy = "cache_only"
    elif force_refresh and resolved_cache_policy != "cache_only":
        resolved_cache_policy = "fresh"
    elif resolved_cache_policy not in {"fresh", "prefer_cache", "cache_only"}:
        resolved_cache_policy = "prefer_cache" if reuse_cache else "fresh"
    cache_only = resolved_cache_policy == "cache_only"
    alpha_owner = ""
    raw_explicit = [x for x in (explicit_configs or []) if isinstance(x, dict)]
    explicit_valid_universes = []
    explicit_valid_neutralizations = []
    if operation and not cache_only:
        require_exact_scope(instrument=instrument, region=region, delay=delay,
                            universes=universes, neutralizations=neutralizations)
        if any(c.get("universe") not in universes or c.get("neutralization") not in neutralizations
               for c in raw_explicit):
            raise ValueError("Cấu hình nằm ngoài phạm vi đã chọn.")
    elif not cache_only:
        if raw_explicit:
            requested_universes = list(dict.fromkeys(str(x.get("universe") or "") for x in raw_explicit if x.get("universe")))
            requested_neuts = list(dict.fromkeys(str(x.get("neutralization") or "") for x in raw_explicit if x.get("neutralization")))
            explicit_valid_universes = _valid_universes(instrument, region, delay, requested_universes, progress)
            explicit_valid_neutralizations = _valid_neuts(instrument, region, requested_neuts, progress)
        else:
            universes = _valid_universes(instrument, region, delay, universes, progress)
            neutralizations = _valid_neuts(instrument, region, neutralizations, progress)
    exprs = [e.strip() for e in expressions if e.strip()]
    exprs, _pruned = _dedup_expressions(exprs)
    if _pruned:
        try: progress(log=f"skipped {_pruned} duplicate expression(s)")
        except Exception: pass
    if not exprs: raise RuntimeError("No expressions to simulate.")

    if raw_explicit:
        expr_by_key = {re.sub(r"\s+", "", e).lower(): e for e in exprs}
        requested = []
        seen_configs = set()
        valid_u = set(explicit_valid_universes) if (not cache_only and explicit_valid_universes) else None
        valid_n = set(explicit_valid_neutralizations) if (not cache_only and explicit_valid_neutralizations) else None
        for cfg in raw_explicit:
            raw_expr = str(cfg.get("expr") or "").strip()
            expr = expr_by_key.get(re.sub(r"\s+", "", raw_expr).lower())
            universe = str(cfg.get("universe") or "").strip()
            neutralization = str(cfg.get("neutralization") or "").strip()
            if not expr or not universe or not neutralization:
                continue
            if valid_u is not None and universe not in valid_u:
                continue
            if valid_n is not None and neutralization not in valid_n:
                continue
            key = (re.sub(r"\s+", "", expr).lower(), universe, neutralization)
            if key in seen_configs:
                continue
            seen_configs.add(key)
            requested.append({"expr": expr, "universe": universe, "neutralization": neutralization})
        if not requested:
            raise RuntimeError("No valid explicit simulation configurations remain after BRAIN option validation.")
        universes = list(dict.fromkeys(x["universe"] for x in requested))
        neutralizations = list(dict.fromkeys(x["neutralization"] for x in requested))
    else:
        requested = [{"expr": expr, "universe": u, "neutralization": n}
                     for expr in exprs for u in universes for n in neutralizations]
    before = len(requested)
    requested, seed = select_range(requested, randomize, random_seed, range_from, range_to)
    if before != len(requested) or randomize:
        progress(log=f"config range: {len(requested)} of {before} configs · seed {seed}")
    if not requested: raise RuntimeError("The selected config range is empty — widen From/To.")
    try: progress(total=len(requested),done=0,message="preparing fresh simulation queue…",phase="preparing")
    except Exception: pass

    import uuid
    lease_owner=engine.current_trace_id() or f"sim_{uuid.uuid4().hex[:12]}"
    held_leases=[]
    alpha_list=[]; cached_rows=[]; coalesced_rows=[]; lease_errors=[]; cache_misses=[]
    use_exact_cache=bool(resolved_cache_policy in {"prefer_cache", "cache_only"} and get_policy().get("exact_cache", True))
    # Normalize configuration fingerprints once.  Large prefer-cache runs then perform one bounded
    # bulk query instead of opening a DB session for every candidate/context pair.
    cache_lookup=[]
    for item in requested:
        item["_cfg_payload"] = configuration_payload(
            instrument=instrument, region=region, delay=delay, universe=item["universe"],
            neutralization=item["neutralization"], decay=decay, truncation=truncation,
            test_period=test_period, pasteurization=pasteurization, unit_handling=unit_handling,
            nan_handling=nan_handling, max_trade=max_trade, visualization=visualization,
            check_submission=check_submission, get_pnl=get_pnl, get_stats=get_stats,
            simulation_version="ace-sim-v2")
        if use_exact_cache:cache_lookup.append((item["expr"],item["_cfg_payload"]))
    cache_hits_by_fp={}
    if use_exact_cache and cache_lookup:
        if len(cache_lookup)==1:
            one=xrepo.cached_trial(*cache_lookup[0])
            if one:
                cache_hits_by_fp[str(one.get("trial_fingerprint") or trial_fingerprint(*cache_lookup[0]))]=one
        else:
            cache_hits_by_fp=xrepo.cached_trials(cache_lookup)
    if operation:
        cache_hits_by_fp = _owned_hits(cache_hits_by_fp, operation.owner)
    session=None
    issue = None
    submit_batch = ace.simulate_multi_alpha
    for item in requested:
        cfg_payload=item.pop("_cfg_payload")
        tfp=trial_fingerprint(item["expr"],cfg_payload)
        cached = cache_hits_by_fp.get(tfp) if use_exact_cache else None
        if cached:
            row=dict(cached); row.setdefault("expr", item["expr"]); row.setdefault("region", region); row.setdefault("delay", delay)
            row.setdefault("universe", item["universe"]); row.setdefault("neutralization", item["neutralization"]); row["cache_hit"] = True
            cached_rows.append(row)
            continue
        if cache_only:
            cache_misses.append({"expr": item["expr"], "region": region, "delay": delay,
                                 "universe": item["universe"], "neutralization": item["neutralization"],
                                 "trial_fingerprint": trial_fingerprint(item["expr"], cfg_payload)})
            continue
        # Validate the session before taking an expensive-evaluation lease; otherwise a login
        # failure could strand leases and make later jobs appear stuck.
        if session is None:
            from app.core.config import get_settings
            if get_settings().memetic_enabled or get_settings().campaign_live_enabled:
                from app.memetic.gateway import simulation_permit
                from app.memetic.identity import grand_root, verified_session
                scope, session = verified_session()
                alpha_owner = scope.account
                issue = permits.enter_context(simulation_permit(grand_root(), scope.account, receipted=True))
                submit_batch = partial(issue, submit_batch)
            else:
                session = engine.require_session()
        if not xrepo.acquire_lease(tfp,lease_owner,ttl_seconds=max(900,int(brain_batch_timeout)+300)):
            # Another local job owns this exact evaluation. Never silently skip it. Wait visibly
            # for the owner to publish the result, then reuse that completed BRAIN result.
            try: progress(message="waiting for an identical BRAIN evaluation already in flight…", phase="lease_wait",
                          log=f"waiting for active evaluation: {item['expr'][:60]}")
            except Exception: pass
            waited=None; wait_started=time.monotonic()
            while time.monotonic()-wait_started < min(300, max(30, int(brain_batch_timeout))):
                if should_cancel(): break
                time.sleep(.5)
                waited=xrepo.cached_trial(item["expr"],cfg_payload)
                if waited and operation:
                    waited = _owned_hits({tfp: waited}, operation.owner).get(tfp)
                if waited: break
                # An expired lease can be reclaimed, turning this item back into fresh work.
                if xrepo.acquire_lease(tfp,lease_owner,ttl_seconds=max(900,int(brain_batch_timeout)+300)):
                    held_leases.append(tfp); waited=None; break
            if waited:
                row=dict(waited); row.setdefault("expr",item["expr"]); row.setdefault("region",region); row.setdefault("delay",delay)
                row.setdefault("universe",item["universe"]); row.setdefault("neutralization",item["neutralization"]);
                row["cache_hit"]=False; row["coalesced"]=True; coalesced_rows.append(row); continue
            if tfp not in held_leases:
                lease_errors.append(f"Timed out waiting for an identical evaluation: {item['expr'][:80]}")
                continue
        else:
            held_leases.append(tfp)
        try:
            alpha = ace.generate_alpha(item["expr"], alpha_type=simulation_alpha_type(region), region=region, universe=item["universe"], delay=delay,
                               decay=decay, neutralization=item["neutralization"], truncation=truncation,
                               pasteurization=pasteurization, test_period=test_period,
                               unit_handling=unit_handling, nan_handling=nan_handling,
                               max_trade=max_trade, visualization=visualization)
            alpha_list.append(alpha)
        except Exception:
            try: xrepo.release_lease(tfp,lease_owner)
            except Exception: pass
            if tfp in held_leases: held_leases.remove(tfp)
            raise

    if cached_rows:
        try:
            xrepo.audit("trial.cache_reuse_batch",experiment_id=experiment_id,
                        payload={"count":len(cached_rows),"configurations":len(requested)})
        except Exception:
            pass
    try:
        progress(message=f"prepared {len(alpha_list)} fresh BRAIN evaluation(s)", phase="prepared",
                 log=f"prepared: {len(alpha_list)} fresh · {len(cached_rows)} explicit cache reuse · {len(coalesced_rows)} coalesced")
    except Exception: pass
    def release_all_leases():
        for _tfp in list(held_leases):
            try: xrepo.release_lease(_tfp,lease_owner)
            except Exception: pass
            try: held_leases.remove(_tfp)
            except ValueError: pass

    permits.callback(release_all_leases)
    if not alpha_list:
        release_all_leases()
        available=cached_rows+coalesced_rows
        available.sort(key=lambda x: (-(bool(x.get("passed"))), -(float(x.get("fitness")) if x.get("fitness") is not None else -999)))
        return {"configs":len(requested),"simulated":0,"fresh_simulated":0,"reused":len(cached_rows),
                "coalesced":len(coalesced_rows),"fresh_calls":0,"cache_hits":len(cached_rows),
                "cache_policy":resolved_cache_policy,"cache_misses":len(cache_misses),"missing":cache_misses[:1000],
                "completed_results":len(available),"passed":sum(1 for x in available if x.get("passed")),"tagged":0,
                "cancelled":bool(should_cancel()),"errors":lease_errors[:20],
                "failure_summary":{},"failure_examples":{},
                "thresholds":{"sharpe":min_sharpe,"fitness":min_fitness},"results":available,"random_seed":seed}
    if issue is not None:
        issue.preflight(alpha_list)
    s = session or engine.require_session()
    if not alpha_owner:
        alpha_owner = engine.result_owner(s)
    if operation and (not alpha_owner or operation.owner != alpha_owner):
        raise RuntimeError("Tài khoản BRAIN đã thay đổi. Đã khóa gửi mô phỏng.")
    run = operation or receipts.Run(alpha_owner, uuid.uuid4().hex)
    plan = orchestration.resolve_resource_plan(resource_profile, requested_concurrency=concurrency,
                                                requested_batch_size=limit_of_multi,
                                                adaptive=adaptive_orchestration)
    effective_conc = plan.initial_concurrency
    effective_multi = plan.initial_batch_size
    progress(total=len(requested), done=len(cached_rows)+len(coalesced_rows),
             message=(f"{len(requested)} configs · {len(alpha_list)} fresh · "
                      f"{plan.profile} policy · batch ×{effective_multi} · conc {effective_conc}"),
             log=((f"explicit balanced schedule · {len(exprs)} expr across {len(universes)} universe(s) / "
                   f"{len(neutralizations)} neutralization(s) = {len(requested)} selected configs · orchestration={plan.profile}")
                  if raw_explicit else
                  (f"{len(exprs)} expr × {len(universes)} universe × {len(neutralizations)} neut = "
                   f"{len(requested)} selected configs · orchestration={plan.profile}")),
             resource_profile=plan.profile, effective_batch_size=effective_multi,
             effective_concurrency=effective_conc, retry_limit=plan.retry_limit)

    flat, cancelled, errors = [], False, []
    # Stop is soft: no new batches are submitted, but simulations already running on BRAIN keep
    # being polled so their results are saved (BRAIN finishes them and spends the quota anyway).
    # In-flight polling is abandoned only if it outlives a grace period after the stop.
    stop_seen = [0.0]
    stop_grace = max(120, int(brain_batch_timeout))

    def inflight_cancel():
        if should_cancel() and not stop_seen[0]:
            stop_seen[0] = time.monotonic()
        return bool(stop_seen[0]) and time.monotonic() - stop_seen[0] > stop_grace
    failure_summary: dict[str, int] = {}
    failure_examples: dict[str, str] = {}
    pending=list(alpha_list)
    batch_lock=threading.Lock()
    batch_states: dict[int,dict] = {}
    next_batch_index=0
    max_batch_total_seen=0
    orchestration_started=time.monotonic()
    telemetry={"retried":0,"recovered":0,"throttle_events":0,"submitted_batches":0,"submitted_configs":0,
               "wave_count":0,"geometry_changes":0,"batch_seconds":[]}

    def publish_batch_progress(*, phase="brain_poll"):
        nonlocal max_batch_total_seen
        with batch_lock:
            states=[dict(v) for v in batch_states.values()]
            pending_count=len(pending)
        completed_batches=sum(1 for x in states if x["status"] in {"done","failed"})
        failed_batches=sum(1 for x in states if x["status"]=="failed")
        active=sum(1 for x in states if x["status"] in {"submitting","working","finalizing","retrying"})
        queued_batch_est=math.ceil(pending_count/max(2,effective_multi)) if pending_count else 0
        active_configs=sum(int(x.get("size") or 0) for x in states if x["status"] in {"submitting","working","finalizing","retrying"})
        success_configs=sum(int(x.get("results") or 0) for x in states)
        failed_configs=sum(int(x.get("failures") or 0) for x in states if x["status"] in {"done","failed"})
        longest=max([int(x.get("elapsed") or 0) for x in states if x["status"] in {"submitting","working","finalizing","retrying"}] or [0])
        terminal_configs=len(cached_rows)+len(coalesced_rows)+success_configs+failed_configs
        completed_results=len(cached_rows)+len(coalesced_rows)+success_configs
        estimated_total=completed_batches+active+queued_batch_est
        max_batch_total_seen=max(max_batch_total_seen,estimated_total)
        elapsed=max(.001,time.monotonic()-orchestration_started)
        throughput=orchestration.throughput_per_minute(terminal_configs-len(cached_rows)-len(coalesced_rows),elapsed)
        avg_batch=(sum(telemetry["batch_seconds"])/len(telemetry["batch_seconds"])) if telemetry["batch_seconds"] else 0.0
        msg=(f"BRAIN · {terminal_configs}/{len(requested)} configs terminal · {active} active "
             f"({active_configs} simulations in flight) · {pending_count} queued · {completed_results} completed results")
        if telemetry["retried"]:
            msg += f" · {telemetry['retried']} targeted retries / {telemetry['recovered']} recovered"
        if throughput:
            msg += f" · {throughput:.1f} configs/min"
        if longest:
            msg += f" · longest active {longest}s"
        progress(message=msg,phase=phase,done=terminal_configs,total=len(requested),
                 batch_total=max_batch_total_seen,batch_complete=completed_batches,batch_active=active,
                 batch_queued=queued_batch_est,batch_failed=failed_batches,longest_active_seconds=longest,
                 inflight_configs=active_configs,queued_configs=pending_count,
                 worker_total=effective_conc,worker_active=active,configs_succeeded=completed_results,
                 configs_failed=failed_configs,configs_retried=telemetry["retried"],
                 configs_recovered=telemetry["recovered"],throughput_per_min=throughput,
                 avg_batch_seconds=round(avg_batch,2),effective_batch_size=effective_multi,
                 effective_concurrency=effective_conc,resource_profile=plan.profile,
                 throttle_events=telemetry["throttle_events"],wave_count=telemetry["wave_count"])

    def simulate_batch(pair):
        batch_index,batch=pair
        started=time.monotonic()
        with batch_lock:
            batch_states[batch_index]["status"]="submitting"
        publish_batch_progress(phase="brain_submit")
        def remote_progress(**kw):
            phase=kw.get("phase") or "brain_poll"
            with batch_lock:
                st=batch_states[batch_index]
                if phase=="brain_submit": st["status"]="submitting"
                elif phase in {"brain_poll","brain_child_poll"}:
                    brain_status=str(kw.get("brain_status") or kw.get("child_status") or "WORKING").upper()
                    st["status"]="working" if brain_status in {"WORKING","RUNNING","PENDING","QUEUED","PROCESSING"} else "finalizing"
                    if kw.get("elapsed_seconds") is not None: st["elapsed"]=int(kw.get("elapsed_seconds") or 0)
                    if kw.get("child_elapsed_seconds") is not None: st["elapsed"]=max(st.get("elapsed",0),int(kw.get("child_elapsed_seconds") or 0))
                    if kw.get("child_count") is not None: st["children"]=int(kw.get("child_count") or 0)
            publish_batch_progress(phase=phase)
        dispatch = receipts.Dispatch(run)
        try:
            res=submit_batch(s,batch,dispatch=dispatch,max_wait_seconds=max(60,int(brain_batch_timeout)),
                                         should_cancel=inflight_cancel,progress=remote_progress)
        except Exception as exc:  # noqa: BLE001
            res=[{"alpha_id":None,"simulate_data":item,"error":str(exc),"error_kind":"orchestrator_exception"} for item in batch]
        # Receipt polling may retry GET. A missing child never authorizes another POST.
        final = res
        retried = recovered = 0
        throttles = sum("429" in str(row.get("error")) for row in res)
        duration=max(0.0,time.monotonic()-started)
        return batch_index,final,{"duration":duration,"retried":retried,"recovered":recovered,
                                 "throttles":throttles,"failures":sum(1 for x in final if not x.get("alpha_id"))}

    progress(message="starting adaptive BRAIN orchestration…",phase="brain_submit")
    reconcile = False
    while pending and not cancelled and not reconcile:
        if should_cancel():
            cancelled=True; progress(log="STOP requested"); break
        telemetry["wave_count"]+=1
        wave=[]
        with batch_lock:
            for _ in range(min(effective_conc,math.ceil(len(pending)/max(2,effective_multi)))):
                if not pending: break
                batch=pending[:effective_multi]; del pending[:effective_multi]
                idx=next_batch_index; next_batch_index+=1
                batch_states[idx]={"status":"queued","elapsed":0,"children":0,"results":0,"failures":0,"size":len(batch)}
                wave.append((idx,batch))
        if not wave: break
        telemetry["submitted_batches"]+=len(wave); telemetry["submitted_configs"]+=sum(len(x[1]) for x in wave)
        publish_batch_progress(phase="brain_submit")
        wave_durations=[]; wave_failures=0; wave_configs=sum(len(x[1]) for x in wave); wave_throttles=0
        with ThreadPool(max(1,min(effective_conc,len(wave)))) as pool:
            it=pool.imap_unordered(simulate_batch,wave)
            remaining=len(wave)
            while remaining:
                if should_cancel() and not cancelled:
                    cancelled=True
                    progress(message="Stopping: collecting results of simulations already running on BRAIN…",
                             log="STOP requested - no new batches; finishing in-flight batches so their results are kept")
                if inflight_cancel():
                    pool.terminate(); progress(log="in-flight batches exceeded the stop grace period"); break
                try:
                    batch_index,res,tel=it.next(timeout=1)
                except multiprocessing.TimeoutError:
                    continue
                except StopIteration:
                    break
                except Exception as exc:  # noqa: BLE001
                    msg=str(exc).strip().splitlines()[0][:180] if str(exc).strip() else type(exc).__name__
                    if msg not in errors: errors.append(msg)
                    progress(log=f"BATCH ERROR: {msg}"); remaining-=1; continue
                remaining-=1
                real=[x for x in res if x.get("alpha_id")]
                failures=[x for x in res if not x.get("alpha_id")]
                if failures and all(row.get("error_kind") == "duplicate_blocked" for row in res):
                    telemetry["submitted_configs"] -= len(res)
                    telemetry["submitted_batches"] -= 1
                if any(row.get("error_kind") != "child_rejected" for row in failures):
                    reconcile = True
                for x in failures:
                    err=x.get("error")
                    if err:
                        kind=str(x.get("error_kind") or "brain_failure")
                        failure_summary[kind]=failure_summary.get(kind,0)+1
                        failure_examples.setdefault(kind,str(err)[:240])
                        if err not in errors: errors.append(err)
                flat.extend(real)
                telemetry["retried"]+=int(tel.get("retried") or 0); telemetry["recovered"]+=int(tel.get("recovered") or 0)
                telemetry["throttle_events"]+=int(tel.get("throttles") or 0); telemetry["batch_seconds"].append(float(tel.get("duration") or 0))
                wave_durations.append(float(tel.get("duration") or 0)); wave_failures+=len(failures); wave_throttles+=int(tel.get("throttles") or 0)
                with batch_lock:
                    st=batch_states[batch_index]; st["results"]=len(real); st["failures"]=len(failures)
                    st["elapsed"]=int(tel.get("duration") or 0); st["status"]="done" if real else "failed"
                publish_batch_progress(phase="brain_poll")
                progress(log=(f"batch {batch_index+1} complete · {len(real)} result(s) · {len(failures)} failed"
                              + (f" · {tel.get('retried')} retry attempt(s), {tel.get('recovered')} recovered" if tel.get('retried') else "")))
            if cancelled: break
        avg_wave=sum(wave_durations)/len(wave_durations) if wave_durations else 0.0
        old=(effective_conc,effective_multi)
        effective_conc,effective_multi,why=orchestration.adapt_geometry(
            current_concurrency=effective_conc,current_batch_size=effective_multi,plan=plan,
            wave_configs=wave_configs,wave_failures=wave_failures,average_batch_seconds=avg_wave,
            throttle_events=wave_throttles)
        if (effective_conc,effective_multi)!=old:
            telemetry["geometry_changes"]+=1
            progress(log=(f"orchestration adjusted: conc {old[0]}→{effective_conc}, batch {old[1]}→{effective_multi} · {why}"),
                     effective_concurrency=effective_conc,effective_batch_size=effective_multi,resource_profile=plan.profile)
        publish_batch_progress(phase="brain_orchestrate")

    ok = [x for x in flat if x.get("alpha_id")]
    if not ok:
        release_all_leases()
        available=cached_rows+coalesced_rows
        if available:
            return {"configs":len(requested),"simulated":0,"fresh_simulated":0,"reused":len(cached_rows),
                    "coalesced":len(coalesced_rows),"fresh_calls":telemetry["submitted_configs"],"cache_hits":len(cached_rows),
                    "completed_results":len(available),"passed":sum(1 for x in available if x.get("passed")),
                    "cancelled":cancelled,"errors":list(dict.fromkeys(errors+lease_errors))[:20],
                    "failure_summary":failure_summary,"failure_examples":failure_examples,
                    "results":available,"random_seed":seed}
        return {"configs": len(requested), "simulated": 0, "completed_results": 0,
                "fresh_simulated": 0, "reused": 0, "fresh_calls": telemetry["submitted_configs"], "cache_hits": 0, "passed": 0, "cancelled": cancelled,
                "errors": list(dict.fromkeys(errors+lease_errors))[:20],
                "failure_summary":failure_summary,"failure_examples":failure_examples,
                "orchestration":{"profile":plan.profile,"adaptive":plan.adaptive,"retried_configs":telemetry["retried"],
                    "recovered_configs":telemetry["recovered"],"throttle_events":telemetry["throttle_events"],
                    "submitted_batches":telemetry["submitted_batches"],"submitted_configs":telemetry["submitted_configs"],
                    "waves":telemetry["wave_count"],"final_concurrency":effective_conc,"final_batch_size":effective_multi},
                "results": [], "random_seed":seed}

    sim_cfg = {"get_pnl": get_pnl, "get_stats": get_stats, "check_submission": check_submission,
               "check_self_corr": check_submission, "check_prod_corr": check_submission}
    progress(message=f"fetching stats for {len(ok)} fresh alpha(s)…", phase="fetching_stats", log=f"fetching stats ({len(ok)})")

    def fetch(x):
        try:
            from app.simulation.evidence import fetch_evidence
            return fetch_evidence(s, x["alpha_id"], x["simulate_data"], base_url=ace.brain_api_url,
                get_pnl=get_pnl,get_stats=get_stats,check_submission=check_submission,should_cancel=should_cancel)
        except Exception:
            return {"alpha_id": x.get("alpha_id"), "simulate_data": x.get("simulate_data"),
                    "is_stats": None, "is_tests": None}

    stats_list = []
    with ThreadPool(plan.stats_concurrency) as pool:
        for r in pool.imap_unordered(fetch, ok):
            stats_list.append(r)
            progress(phase="fetching_stats", message=f"Evidence {len(stats_list)}/{len(ok)} · {r.get('alpha_id')}" + (f" · {r['evidence_error']}" if r.get('evidence_error') else ""))
    result = ace._delete_duplicates_from_result(stats_list)

    thr_sharpe, thr_fit = min_sharpe, min_fitness
    rows, passed, tagged = [], 0, 0
    sim_result_rows=[]
    for r in result:
        aid = r.get("alpha_id")
        cfg = r.get("simulate_data", {}) or {}
        settings = cfg.get("settings", {}) if isinstance(cfg.get("settings"), dict) else {}
        expr = cfg.get("regular") or ""
        st = r.get("is_stats")
        sharpe = fitness = turnover = returns = margin = drawdown = None
        d = {}
        if hasattr(st, "empty") and not st.empty:
            d = st.iloc[0].to_dict()
            sharpe, fitness, turnover, returns = _num(d.get("sharpe")), _num(d.get("fitness")), _num(d.get("turnover")), _num(d.get("returns"))
            margin, drawdown = _num(d.get("margin")), _num(d.get("drawdown"))
        tests = r.get("is_tests")
        tests_failed = int((tests["result"] == "FAIL").sum()) if (hasattr(tests, "empty") and not tests.empty and "result" in tests.columns) else 0

        # ace_lib returns GET /alphas/{id}/check in is_tests.  There is no
        # separate `check_submission` member on this result object.
        sub = tests if check_submission else None
        self_c = _corr_from_submission(sub, "self") if check_submission else None
        prod_c = _corr_from_submission(sub, "prod") if check_submission else None
        pool_c = _corr_from_submission(sub, "pool") or _corr_from_submission(sub, "power") if check_submission else None
        sub_fail = bool(hasattr(sub, "empty") and not sub.empty and "result" in sub.columns and (sub["result"] == "FAIL").any())

        turn = _norm_turnover(turnover)
        reasons = []
        if r.get("evidence_error"):
            reasons.append(r["evidence_error"])
        # A strong negative result is research evidence even though it cannot pass the
        # positive-direction gate.  Fitness is not consistently signed by every BRAIN
        # response, so assess its magnitude and require the Sharpe itself to be negative.
        inversion_candidate = bool(sharpe is not None and fitness is not None
                                   and sharpe < 0 and abs(sharpe) >= 1.0 and abs(fitness) >= 0.8)
        if sharpe is None or sharpe < thr_sharpe:
            reasons.append(f"Sharpe {sharpe:.2f}<{thr_sharpe}" if sharpe is not None else "no Sharpe")
        if fitness is None or fitness < thr_fit:
            reasons.append(f"Fitness {fitness:.2f}<{thr_fit}" if fitness is not None else "no Fitness")
        if inversion_candidate:
            reasons.append("promising negative direction — simulate the negated expression")
        if turn is not None and turn >= max_turnover:
            reasons.append(f"turnover {turn:.0%}≥{max_turnover:.0%}")
        if tests_failed:
            reasons.append(f"{tests_failed} IS test fail")
        if check_submission:
            if sub_fail:
                reasons.append("submission check FAIL")
            for label, val in (("self", self_c), ("prod", prod_c), ("powerpool", pool_c)):
                if val is not None and abs(val) >= max_corr:
                    reasons.append(f"{label}-corr {abs(val):.2f}≥{max_corr}")
        ok_gate = not reasons

        n_ops = len(_operators_in(expr))

        # tag FIRST (winner tag if strong & passing, else the plain tag — both user-chosen),
        # so the applied tag is recorded on the stored row.
        tag_used = ""
        if aid:
            try:
                if ok_gate and fitness is not None and fitness >= tag_winners_above and winner_tag:
                    ace.set_alpha_properties(s, aid, color=winner_color or "GREEN", tags=[winner_tag])
                    tag_used = winner_tag; tagged += 1
                elif tag:
                    ace.set_alpha_properties(s, aid, tags=[tag])
                    tag_used = tag
            except Exception:
                pass

        # pandas uses NaN for absent cells (e.g. a check without competitions); store null instead.
        check_records = engine._json_safe(tests.to_dict(orient="records")) if (hasattr(tests, "empty") and not tests.empty) else []
        evidence = ({"submission_tests": check_records,
                     "self": {"focus": self_c}, "production": {"focus": prod_c},
                     "powerpool": {"focus": pool_c}} if check_submission else {})
        from app.simulation.history import fetched_history
        history = fetched_history(r)
        if history:
            evidence["pnl_cache"] = engine._json_safe(history)
        evidence["train"] = engine._json_safe(r.get("train"))
        evidence["test"] = engine._json_safe(r.get("test"))
        sim_result_rows.append(M.SimResult(alpha_id=aid or "", expression=expr, region=region, delay=delay,
                               universe=settings.get("universe", ""), neutralization=settings.get("neutralization", ""),
                               sharpe=sharpe, fitness=fitness, turnover=turn, returns=returns,
                               margin=margin, drawdown=drawdown,
                               self_corr=self_c, prod_corr=prod_c, powerpool_corr=pool_c,
                               tests_failed=tests_failed, passed_gate=ok_gate,
                               gate_reasons=json.dumps(reasons), n_ops=n_ops, tagged=tag_used,
                               test_period=test_period, inversion_candidate=inversion_candidate,
                               transfer_study_id=int(transfer_study_id or 0),
                               alpha_owner=alpha_owner,
                               alpha_source="transfer" if transfer_study_id else alpha_source,
                               configuration_json=json.dumps(settings, default=str),
                               evidence_json=json.dumps(evidence, default=str),
                               metrics_json=json.dumps({k: (_num(v) if hasattr(v, "item") else v)
                                                        for k, v in d.items()}, default=str)))

        if fitness is not None and fitness > 0:
            try:
                # Credit the operators this alpha used, weighted by |fitness|, so the
                # diversity engine learns what actually WORKED (not just what was tried).
                _credit_usage(region, list(set(_operators_in(expr))), [], fitness)
            except Exception:
                pass

        if ok_gate:
            passed += 1
        rows.append({"alpha_id": aid, "alpha_owner": alpha_owner, "expr": expr, "region":region,"delay":delay,"universe": settings.get("universe"),
                     "neutralization": settings.get("neutralization"), "sharpe": sharpe,
                     "fitness": fitness, "turnover": turn, "returns": returns, "margin": margin,
                     "drawdown": drawdown, "self_corr": self_c, "prod_corr": prod_c,
                     "powerpool_corr": pool_c, "tests_failed": tests_failed, "passed": ok_gate,
                     "reasons": reasons, "tag": tag_used, "test_period": test_period,
                     "inversion_candidate": inversion_candidate,
                     "train": engine._json_safe(r.get("train")), "test": engine._json_safe(r.get("test")),
                     "suggested_expression": f"-({expr})" if inversion_candidate else ""})
        try:
            cfg_payload = configuration_payload(instrument=instrument, region=region, delay=delay,
                universe=settings.get("universe", ""), neutralization=settings.get("neutralization", ""),
                decay=settings.get("decay", decay), truncation=settings.get("truncation", truncation),
                test_period=test_period, pasteurization=pasteurization, unit_handling=unit_handling,
                nan_handling=nan_handling, max_trade=max_trade, visualization=visualization,
                check_submission=check_submission, get_pnl=get_pnl, get_stats=get_stats, simulation_version="ace-sim-v2")
            saved_tfp=xrepo.record_trial(expr, cfg_payload, rows[-1], experiment_id=experiment_id, source="brain", cost=1.0)
            xrepo.release_lease(saved_tfp,lease_owner)
            if saved_tfp in held_leases: held_leases.remove(saved_tfp)
        except Exception:
            pass

    # Persist the read-side simulation ledger in one transaction per completed stats batch rather
    # than one writer transaction per alpha. Trial/evidence persistence remains independently
    # durable, while this removes a major source of SQLite writer lock churn.
    if sim_result_rows:
        with SessionLocal() as db:
            for obj in sim_result_rows:db.add(obj)
            db.commit()

    release_all_leases()
    rows.extend(cached_rows); rows.extend(coalesced_rows)
    rows.sort(key=lambda x: (-(x["passed"]), -(x["fitness"] if x["fitness"] is not None else -999)))
    fresh_count=len(rows)-len(cached_rows)-len(coalesced_rows)
    progress(message=f"done · {fresh_count} fresh BRAIN simulation(s)", phase="done",
             log=f"done: {fresh_count} fresh · {len(cached_rows)} reused · {len(coalesced_rows)} coalesced · {sum(1 for x in rows if x.get('passed'))} passed")
    return {"configs": len(requested), "simulated": fresh_count, "fresh_simulated":fresh_count,
            "fresh_calls": telemetry["submitted_configs"], "reused":len(cached_rows), "coalesced":len(coalesced_rows),
            "completed_results":len(rows), "cache_hits":len(cached_rows), "cache_policy":resolved_cache_policy,
            "cache_misses":len(cache_misses), "missing":cache_misses[:1000],
            "passed": sum(1 for x in rows if x.get("passed")), "tagged": tagged,
            "cancelled": cancelled, "errors": list(dict.fromkeys(errors+lease_errors))[:20],
            "failure_summary":failure_summary,"failure_examples":failure_examples,
            "orchestration":{"profile":plan.profile,"adaptive":plan.adaptive,"initial_concurrency":plan.initial_concurrency,
                "initial_batch_size":plan.initial_batch_size,"final_concurrency":effective_conc,"final_batch_size":effective_multi,
                "retry_limit":plan.retry_limit,"retried_configs":telemetry["retried"],"recovered_configs":telemetry["recovered"],
                "throttle_events":telemetry["throttle_events"],"waves":telemetry["wave_count"],
                "submitted_batches":telemetry["submitted_batches"],"geometry_changes":telemetry["geometry_changes"],
                "throughput_per_min":orchestration.throughput_per_minute(fresh_count,max(.001,time.monotonic()-orchestration_started))},
            "thresholds": {"sharpe": thr_sharpe, "fitness": thr_fit}, "results": rows, "random_seed":seed}


def run_transfer_study(*, study_id, expressions, contexts, instrument, neutralizations, decay,
                       truncation, test_period, concurrency, limit_of_multi, tag, winner_tag,
                       check_submission, pasteurization="ON", unit_handling="VERIFY", nan_handling="OFF",
                       max_trade="OFF", visualization=False, max_turnover=.70, max_corr=.70,
                       min_sharpe=None, min_fitness=None, randomize=False, range_from=0, range_to=0,
                       progress, should_cancel) -> dict:
    """Evaluate one immutable expression set under every verified study context."""
    groups=[]; all_results=[]
    config_counts=[len(dict.fromkeys(x.strip() for x in expressions if x.strip()))*max(1,len(ctx.get("neutralizations") or neutralizations)) for ctx in contexts]
    global_total=sum(config_counts)
    global_lo=min(global_total,max(0,int(range_from or 0)))
    global_hi=min(global_total,max(global_lo,int(range_to))) if range_to and int(range_to)>0 else global_total
    selected_total=max(0,global_hi-global_lo)
    if selected_total <= 0:
        raise RuntimeError("The selected transfer config range is empty — set To above From.")
    offset=0; overall_done=0
    for i,ctx in enumerate(contexts):
        if should_cancel(): break
        region,delay,universe=ctx["region"],int(ctx["delay"]),ctx["universe"]
        context_neuts=ctx.get("neutralizations") or neutralizations
        context_count=config_counts[i]; local_lo=max(0,global_lo-offset); local_hi=min(context_count,global_hi-offset)
        offset+=context_count
        if local_hi<=local_lo:
            groups.append({"context":ctx,"simulated":0,"passed":0,"skipped_by_range":True,"results":[]})
            continue
        context_selected=local_hi-local_lo
        progress(total=selected_total,done=overall_done,
                 message=f"{region} D{delay} · {universe} · {context_selected} configs · 0/{context_selected}")
        thresholds=gate_thresholds(delay)
        try:
            valid=_valid_neuts(instrument,region,context_neuts)
            result=run_simulation(expressions=expressions,region=region,delay=delay,instrument=instrument,
                universes=[universe],neutralizations=valid,decay=decay,truncation=truncation,
                test_period=test_period,pasteurization=pasteurization,unit_handling=unit_handling,nan_handling=nan_handling,
                max_trade=max_trade,visualization=visualization,concurrency=concurrency,limit_of_multi=limit_of_multi,
                max_turnover=max_turnover,min_sharpe=min_sharpe if min_sharpe is not None else thresholds["sharpe"],
                min_fitness=min_fitness if min_fitness is not None else thresholds["fitness"],max_corr=max_corr,
                tag=tag,winner_tag=winner_tag,winner_color="GREEN",tag_winners_above=1,
                check_submission=check_submission,get_pnl=False,get_stats=False,
                progress=lambda **kw: progress(
                    total=selected_total,
                    done=min(selected_total,overall_done+min(context_selected,int(kw.get('done') or 0))),
                    message=f"{region} D{delay} · {universe} · {context_selected} configs · "
                            f"{min(context_selected,int(kw.get('done') or 0))}/{context_selected}"),
                should_cancel=should_cancel,transfer_study_id=study_id,randomize=randomize,
                range_from=local_lo,range_to=0 if local_hi>=context_count else local_hi)
            group={"context":ctx,"simulated":result.get("simulated",0),"passed":result.get("passed",0),
                   "errors":result.get("errors",[]),"results":result.get("results",[])}
            all_results.extend(group["results"]); groups.append(group)
        except Exception as exc:
            groups.append({"context":ctx,"simulated":0,"passed":0,"error":str(exc).splitlines()[0][:200]})
        overall_done+=context_selected
        progress(total=selected_total,done=overall_done,
                 message=f"transfer · {overall_done}/{selected_total} configurations complete")
    # Cross-context evidence per expression makes transferability explicit.
    evidence=[]
    for expr in dict.fromkeys(expressions):
        rows=[x for x in all_results if x.get("expr")==expr]
        sharpes=[x["sharpe"] for x in rows if x.get("sharpe") is not None]
        evidence.append({"expression":expr,"contexts_tested":len(rows),"contexts_passed":sum(bool(x.get("passed")) for x in rows),
            "direction_consistent":not sharpes or all(x>=0 for x in sharpes) or all(x<=0 for x in sharpes),
            "min_sharpe":min(sharpes) if sharpes else None,"max_sharpe":max(sharpes) if sharpes else None,
            "mean_sharpe":sum(sharpes)/len(sharpes) if sharpes else None})
    return {"study_id":study_id,"contexts":groups,"results":all_results,"transfer_evidence":evidence,
            "simulated":len(all_results),"passed":sum(bool(x.get("passed")) for x in all_results)}


def run_cross_region_sweep(*, expressions, regions, delay, instrument, neutralizations, decay,
                           truncation, concurrency, limit_of_multi, tag, winner_tag,
                           home_region="", progress, should_cancel) -> dict:
    """Run the same expressions across several regions to diversify fast. Each region uses a VALID
    universe/delay for it and that delay's gate thresholds.

    PRE-FLIGHT: before simulating, verify (against BRAIN's region-specific data-fields) that the
    dataset-specific datafields the expressions use actually EXIST in each region's universe. A
    region missing any required field is SKIPPED with the missing field names — so we never waste
    a simulation on a region that can't support the alpha, and the user sees exactly why."""
    out = []
    total = len(regions)

    # Which dataset-specific fields must exist everywhere? (Universal price/volume/group fields are
    # assumed present and not looked up.) Confirm them in the HOME region first — that's the ground
    # truth for "this identifier is a real datafield" vs a constant the search doesn't index.
    candidates = set()
    for e in expressions:
        candidates.update(_leaf_idents(e))
    to_check = {c for c in candidates if c.lower() not in _UNIVERSAL}
    required: set = set()
    if to_check and home_region:
        try:
            progress(message=f"verifying {len(to_check)} datafield(s) in {home_region}…")
            required = engine.datafields_present(home_region, delay, "TOP3000", instrument, to_check)
        except Exception:
            required = set()   # can't determine -> don't block, fall back to simulate-and-report

    for i, region in enumerate(regions):
        if should_cancel():
            break
        progress(total=total, done=i, message=f"sweeping {region} ({i + 1}/{total})…")
        _, d, universe = engine.valid_combo(instrument, region, delay, "TOP3000")
        try: region_valid_neuts = engine.valid_neutralizations(instrument, region)
        except Exception: region_valid_neuts = set(neutralizations)
        region_neuts = [n for n in neutralizations if n in region_valid_neuts]
        if not region_neuts:
            preferred = ["INDUSTRY", "SECTOR", "SUBINDUSTRY", "MARKET"]
            region_neuts = [next((n for n in preferred if n in region_valid_neuts),
                                 sorted(region_valid_neuts)[0] if region_valid_neuts else "INDUSTRY")]

        if required:
            progress(message=f"checking data in {region}…")
            try:
                present = engine.datafields_present(region, d, universe, instrument, required)
            except Exception:
                present = set(required)   # lookup failed -> don't block this region
            missing = sorted(required - present)
            if missing:
                out.append({"region": region, "delay": d, "universe": universe,
                            "skipped": "fields not available in this region", "missing": missing})
                continue

        t = gate_thresholds(d)
        try:
            res = run_simulation(
                expressions=expressions, region=region, delay=d, universes=[universe],
                neutralizations=region_neuts, decay=decay, truncation=truncation,
                test_period="P0Y", pasteurization="ON", unit_handling="VERIFY", nan_handling="OFF",
                max_trade="OFF", visualization=False, concurrency=concurrency, limit_of_multi=limit_of_multi,
                max_turnover=0.70, min_sharpe=t["sharpe"], min_fitness=t["fitness"], max_corr=0.70,
                tag=tag, winner_tag=winner_tag, winner_color="GREEN", tag_winners_above=1.0,
                check_submission=False, get_pnl=False, get_stats=False,
                progress=lambda **k: None, should_cancel=should_cancel)
            out.append({"region": region, "delay": d, "universe": universe, "neutralizations": region_neuts,
                        "passed": res.get("passed", 0), "simulated": res.get("simulated", 0),
                        "results": (res.get("results") or [])[:15]})
        except Exception as e:  # noqa: BLE001
            out.append({"region": region, "error": str(e).splitlines()[0][:140]})
    progress(total=total, done=total, message="sweep complete")
    return {"regions": out, "checked_fields": sorted(required)}


def run_batch(*, batches, region, delay, universes, neutralizations, decay, truncation, test_period,
              concurrency, limit_of_multi, min_sharpe, min_fitness, tag, winner_tag,
              progress, should_cancel) -> dict:
    """Execute immutable per-item snapshots. Legacy screen defaults never fill a gap."""
    out, seen = [], set()
    required = {"instrument", "region", "delay", "universes", "neutralizations",
                "decay", "truncation", "test_period"}
    if any(not required.issubset(b.get("settings") or {}) for b in batches):
        raise ValueError("Batch thiếu cấu hình gốc. Kiểm tra lại từng mục.")
    for i, b in enumerate(batches):
        if should_cancel():
            break
        bs = b["settings"]
        policy = bs.get("cache_policy", "fresh")
        summary = {key: bs[key] for key in required}
        summary.update(label=b.get("label", ""), item_id=b.get("item_id"), cache_policy=policy)
        progress(total=len(batches), done=i, message=f"batch {i+1}/{len(batches)} · {summary['label']}")
        opts = {k: bs[k] for k in required}
        opts.update(pasteurization=bs.get("pasteurization", "ON"), unit_handling=bs.get("unit_handling", "VERIFY"),
                    nan_handling=bs.get("nan_handling", "OFF"), max_trade=bs.get("max_trade", "OFF"),
                    visualization=bs.get("visualization", False))
        opts["test_period"] = normalize_test_period(opts["test_period"])
        profile = {k: v for k, v in opts.items() if k not in {"universes", "neutralizations"}}
        configs, duplicates = [], 0
        for expr in b["expressions"]:
            for u in opts["universes"]:
                for n in opts["neutralizations"]:
                    key = receipts.digest([profile, re.sub(r"\s+", "", expr).lower(), u, n, policy == "cache_only"])
                    if key in seen:
                        duplicates += 1
                        continue
                    seen.add(key)
                    configs.append({"expr": expr, "universe": u, "neutralization": n})
        summary.update(duplicates=duplicates, fresh_calls=0, simulated=0, passed=0)
        out.append(summary)
        if not configs:
            summary["skipped"] = "duplicate" if duplicates else "empty"
            continue
        gate = gate_thresholds(bs["delay"])
        op = receipts.current.get()
        token = receipts.current.set(receipts.Run(op.owner, op.job, op.local_only or policy == "cache_only",
                                                   b.get("item_id") or str(i + 1))) if op else None
        try:
            res = run_simulation(
                **opts, expressions=list(dict.fromkeys(c["expr"] for c in configs)),
                explicit_configs=configs, cache_policy=policy, concurrency=bs.get("concurrency", concurrency),
                limit_of_multi=bs.get("limit_of_multi", limit_of_multi), max_turnover=bs.get("max_turnover", .70),
                min_sharpe=bs["min_sharpe"] if bs.get("min_sharpe") is not None else gate["sharpe"],
                min_fitness=bs["min_fitness"] if bs.get("min_fitness") is not None else gate["fitness"],
                max_corr=bs.get("max_corr", .70), tag=bs.get("tag", ""), winner_tag=bs.get("winner_tag", ""),
                winner_color=bs.get("winner_color", "GREEN"), tag_winners_above=bs.get("tag_winners_above", 1.0),
                check_submission=bs.get("check_submission", False), get_pnl=bs.get("get_pnl", False),
                get_stats=bs.get("get_stats", False), resource_profile=bs.get("resource_profile", "custom"),
                adaptive_orchestration=bs.get("adaptive_orchestration", True),
                progress=lambda **k: None, should_cancel=should_cancel)
            for name in ("passed", "simulated", "configs", "completed_results", "cache_misses",
                         "fresh_calls", "reused", "failure_summary", "errors", "cancelled"):
                if name in res:
                    summary[name] = res[name]
            if set(res.get("failure_summary", {})) - {"child_rejected"}:
                summary["reconcile_required"] = True
                break
        except Exception as exc:
            summary["error"] = str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__
            break
        finally:
            if token is not None:
                receipts.current.reset(token)
    progress(total=len(batches), done=len(out), message="queue complete" if len(out)==len(batches) else "queue stopped")
    return {"batches": out, "not_started": len(batches) - len(out)}


def run_walk_forward(*, expressions, region, instrument, neutralizations, decay, truncation,
                     concurrency, limit_of_multi, tag, winner_tag, progress, should_cancel) -> dict:
    """Regime/robustness check: run the same expressions at BOTH delay 1 and delay 0 (each with a
    valid universe + that delay's gate). An alpha that holds up at both delays is far more likely
    to be real than overfit to one."""
    out = []
    delays = [1, 0]
    for i, d in enumerate(delays):
        if should_cancel():
            break
        progress(total=len(delays), done=i, message=f"walk-forward · delay {d}…")
        _, dd, universe = engine.valid_combo(instrument, region, d, "TOP3000")
        if dd != d:
            out.append({"delay": d, "skipped": f"delay {d} not available in {region}"})
            continue
        t = gate_thresholds(d)
        try:
            res = run_simulation(
                expressions=expressions, region=region, delay=d, universes=[universe],
                neutralizations=neutralizations or ["INDUSTRY"], decay=decay, truncation=truncation,
                test_period="P0Y", pasteurization="ON", unit_handling="VERIFY", nan_handling="OFF",
                max_trade="OFF", visualization=False, concurrency=concurrency, limit_of_multi=limit_of_multi,
                max_turnover=0.70, min_sharpe=t["sharpe"], min_fitness=t["fitness"], max_corr=0.70,
                tag=tag, winner_tag=winner_tag, winner_color="GREEN", tag_winners_above=1.0,
                check_submission=False, get_pnl=False, get_stats=False,
                progress=lambda **k: None, should_cancel=should_cancel)
            out.append({"delay": d, "universe": universe, "passed": res.get("passed", 0),
                        "simulated": res.get("simulated", 0)})
        except Exception as e:  # noqa: BLE001
            out.append({"delay": d, "error": str(e).splitlines()[0][:140]})
    return {"delays": out}


# ── stored results + success rate ────────────────────────────────────────────────────

def list_results(limit: int = 200) -> dict:
    with SessionLocal() as db:
        rows = db.scalars(select(M.SimResult).order_by(desc(M.SimResult.created_at)).limit(limit)).all()
        out = [{"alpha_id": r.alpha_id, "expr": r.expression, "region": r.region, "delay": r.delay,
                "universe": r.universe, "neutralization": r.neutralization, "sharpe": r.sharpe,
                "fitness": r.fitness, "turnover": r.turnover, "returns": r.returns,
                "margin": r.margin, "drawdown": r.drawdown, "self_corr": r.self_corr,
                "prod_corr": r.prod_corr, "powerpool_corr": r.powerpool_corr,
                "tests_failed": r.tests_failed, "passed": r.passed_gate,
                "reasons": json.loads(r.gate_reasons or "[]"), "tag": r.tagged,
                "test_period": r.test_period or "P0Y0M0D",
                "inversion_candidate": bool(r.inversion_candidate),
                "transfer_study_id": int(r.transfer_study_id or 0),
                "suggested_expression": f"-({r.expression})" if r.inversion_candidate else "",
                "evidence": json.loads(r.evidence_json or "{}"),
                "metrics": json.loads(r.metrics_json or "{}")} for r in rows]
        from app.experiment_core.result_evidence import project_results
        project_results(db, rows, out)
        n_all = db.scalar(select(func.count()).select_from(M.SimResult)) or 0
        n_pass = db.scalar(select(func.count()).select_from(M.SimResult).where(M.SimResult.passed_gate.is_(True))) or 0
    return {"results": out, "total": n_all, "passed": n_pass,
            "success_rate": round(n_pass / n_all, 3) if n_all else 0.0}


class EvolutionTransport:
    """Regular-only adapter. POST once, commit Location, then use read-only polling."""

    def __init__(self, owner, rid, directory, scope, session):
        from app.memetic.identity import epoch
        if scope.account != owner or epoch(engine) != scope.session_epoch:
            raise PermissionError("Account changed")
        self.directory, self.scope, self.session = directory, scope, session
        self.rid = rid
        self.remaining = None

    @staticmethod
    def marker(rid, gid):
        return f"evolution-{int(rid)}-{int(gid)}.pending"

    @staticmethod
    def payload(trial):
        settings=trial["settings"]
        keys=("region","delay","universe","neutralization","decay","truncation","nan_handling",
              "unit_handling","test_period","pasteurization","visualization","max_trade")
        return ace.generate_alpha(trial["expression"],alpha_type="REGULAR",
                                  **{k:settings[k] for k in keys})

    def _check(self):
        from app.memetic.identity import epoch
        if epoch(engine)!=self.scope.session_epoch:
            raise PermissionError("Session changed")

    def submit(self,batch):
        self._check()
        payloads=[self.payload(t) for t in batch]
        self.directory.mkdir(parents=True,exist_ok=True)
        (self.directory/self.marker(self.rid,batch[0]["group_id"])).touch(exist_ok=False)
        response=self.session.post(ace.brain_api_url+"/simulations",
            json=payloads if len(batch)>1 else payloads[0],timeout=(15,90),allow_redirects=False)
        value=response.headers.get("X-Ratelimit-Remaining")
        if value and str(value).isdigit():
            self.remaining=int(value)
        elif self.remaining is not None:
            self.remaining=max(0,self.remaining-len(batch))
        path=response.headers.get("Location","").removeprefix(ace.brain_api_url)
        match=re.fullmatch(r"/simulations/([A-Za-z0-9_-]+)/?",path)
        if response.status_code//100!=2 or not match:
            raise RuntimeError("Missing acceptance receipt")
        return match[1]

    def _get(self,kind,key,deadline):
        if not re.fullmatch(r"[A-Za-z0-9_-]+",str(key)):
            raise ValueError("Unexpected receipt")
        while time.monotonic()<deadline:
            self._check()
            result=self.session.get(f"{ace.brain_api_url}/{kind}/{key}",timeout=(15,30),allow_redirects=False)
            if result.status_code not in (200,202,429):
                raise RuntimeError("Evidence unavailable")
            retry=float(result.headers.get("Retry-After") or 0)
            if result.status_code==200 and retry<=0:
                data=result.json()
                if data.get("status") not in ("WORKING","PENDING","RUNNING","QUEUED","PROCESSING"):
                    return data
            time.sleep(min(max(1,retry),max(0,deadline-time.monotonic())))
        raise TimeoutError("Receipt pending")

    def poll(self,receipt,batch):
        from app.evolution.service import canonical
        deadline=time.monotonic()+600
        parent=self._get("simulations",receipt,deadline)
        children=parent.get("children") or []
        states=[self._get("simulations",c,deadline) for c in children] if children else [parent]
        if len(states)!=len(batch):
            raise ValueError("Incomplete batch")
        rows=[]
        for state,t in zip(states,batch,strict=True):
            aid=state.get("alpha")
            if not aid:
                if state.get("status") not in ("ERROR","FAIL","FAILED","CANCELLED"):
                    raise RuntimeError("Incomplete simulation")
                rows.append(dict(expr=t["expression"],error=True))
                continue
            alpha=self._get("alphas",aid,deadline)
            expected=self.payload(t)
            if (alpha.get("id")!=aid or alpha.get("type")!="REGULAR"
                    or canonical(alpha["regular"]["code"])!=canonical(t["expression"])
                    or any(alpha["settings"].get(k)!=v for k,v in expected["settings"].items()
                           if k not in ("visualization","testPeriod"))
                    or normalize_test_period(alpha["settings"].get("testPeriod"))!=normalize_test_period(expected["settings"]["testPeriod"])):
                raise ValueError("Mismatched evidence")
            metrics=alpha.get("is") or {}
            rows.append(dict(expr=t["expression"],alpha_id=aid,**{k:metrics.get(k) for k in
                ("fitness","sharpe","turnover","returns","drawdown","margin")}))
        return rows

    def settled(self,batch):
        (self.directory/self.marker(self.rid,batch[0]["group_id"])).unlink(missing_ok=True)


def regular_quota(root, owner):
    """Respect a known account-wide cooldown before opening the first native batch."""
    from app.memetic.gateway import _simulation_db
    from contextlib import closing
    import sqlite3
    path=_simulation_db(root, owner)
    if not path.exists():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
        row=db.execute("SELECT due,remaining FROM throttle WHERE singleton=1").fetchone()
        if row and row[0]>time.time():
            return 0
        if row and str(row[1]).isdigit() and int(row[1])>0:
            return int(row[1])
    return None
