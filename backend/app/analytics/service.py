"""Analytics — the studio's read side.

Turns the stored simulation results into the numbers the Command Center, Results and
Portfolio screens need: the rolling success rate, per-region/delay breakdowns, which
operators actually produce fitness (parsed from the winning expressions), a diversity
score, and the pairwise PnL correlation → largest mutually-uncorrelated set that tells a
user which alphas they can submit together (they submit on BRAIN themselves — the studio
never submits).
"""

from __future__ import annotations

from collections import Counter, defaultdict
import json

from sqlalchemy import func, select, desc

from app.brain import engine
from app.db.base import SessionLocal
from app.db import models as M
from app.generation.service import _operators_in

import ace_lib as ace  # noqa: E402


# ── summary / insights ───────────────────────────────────────────────────────────────

def summary() -> dict:
    with SessionLocal() as db:
        n_all = db.scalar(select(func.count()).select_from(M.SimResult)) or 0
        n_pass = db.scalar(select(func.count()).select_from(M.SimResult).where(M.SimResult.passed_gate.is_(True))) or 0
        by_region = db.execute(
            select(M.SimResult.region, func.count(), func.sum(func.cast(M.SimResult.passed_gate, __import__("sqlalchemy").Integer)))
            .group_by(M.SimResult.region)).all()
        by_delay = db.execute(
            select(M.SimResult.delay, func.count()).group_by(M.SimResult.delay)).all()
        best = db.scalars(select(M.SimResult).where(M.SimResult.passed_gate.is_(True))
                          .order_by(desc(M.SimResult.fitness)).limit(8)).all()
        operator_rows = db.scalars(select(M.Usage).where(M.Usage.kind == "operator", M.Usage.count >= 2)).all()
        funnel = {
            "fields": db.scalar(select(func.count()).select_from(M.FieldConcept)) or 0,
            "hypotheses": db.scalar(select(func.count()).select_from(M.SavedHypothesis)) or 0,
            "research_sessions": db.scalar(select(func.count()).select_from(M.ResearchSession)) or 0,
            "templates": db.scalar(select(func.count()).select_from(M.TemplateAsset)) or 0,
            "expressions": db.scalar(select(func.count(func.distinct(M.SimResult.expression)))) or 0,
            "simulations": n_all, "useful": n_pass,
        }

    # Simulation writes maintain a durable operator-usage aggregate, so the Overview does not need
    # to materialize the entire simulation table on every refresh.
    insights = [{"operator": x.key, "count": int(x.count or 0),
                 "avg_fitness": round(float(x.sum_abs_fitness or 0.0) / max(1, int(x.count or 0)), 4)}
                for x in operator_rows]
    insights.sort(key=lambda x: -x["avg_fitness"])
    regions_used={str(r) for r,_c,_p in by_region if r}

    return {
        "total": n_all, "passed": n_pass,
        "success_rate": round(n_pass / n_all, 3) if n_all else 0.0,
        "by_region": [{"region": r, "count": c, "passed": int(p or 0)} for r, c, p in by_region],
        "by_delay": [{"delay": d, "count": c} for d, c in by_delay],
        "best": [{"alpha_id": b.alpha_id, "expr": b.expression, "sharpe": b.sharpe,
                  "fitness": b.fitness, "region": b.region, "delay": b.delay} for b in best],
        "operator_insights": insights,
        "diversity": {"operators": len(operator_rows), "regions": len(regions_used)},
        "funnel": funnel,
        "validation_yield": round(n_pass / max(1, funnel["expressions"]), 3),
    }


# ── pairwise correlation + max uncorrelated set ──────────────────────────────────────

def _max_cliques(nodes, edges):
    """All maximal cliques (Bron–Kerbosch with pivoting). An edge = 'uncorrelated enough
    to submit together', so a clique is a mutually-submittable set. Inlined so no networkx
    dependency is needed."""
    cliques = []

    def expand(r, p, x):
        if not p and not x:
            if r:
                cliques.append(sorted(r))
            return
        pivot = max(p | x, key=lambda n: len(edges.get(n, ())))
        for v in list(p - edges.get(pivot, set())):
            nb = edges.get(v, set())
            expand(r | {v}, p & nb, x & nb)
            p.discard(v)
            x.add(v)

    expand(set(), set(nodes), set())
    return cliques


def _load_pnl_pivot(alpha_ids: list, years: int = 4, progress=None):
    """Load one aligned cumulative-PnL frame for correlation/portfolio research.

    BRAIN's PnL recordset is treated as cumulative PnL.  We keep the raw values here and
    derive daily increments only for the combined portfolio backtest.  Returning the pivot
    internally lets portfolio research reuse exactly the same aligned evidence that produced
    the pairwise correlation matrix instead of mixing different windows.
    """
    import pandas as pd
    s = engine.require_session()
    ids = list(dict.fromkeys(a.strip() for a in alpha_ids if a.strip()))
    if len(ids) < 1:
        raise RuntimeError("Give at least one alpha id.")
    frames, missing = [], []
    for i, aid in enumerate(ids):
        if progress:
            progress(message=f"PnL {i + 1}/{len(ids)}", total=len(ids), done=i)
        try:
            df = ace.get_alpha_daily_pnl(s, aid)
            if df is None or getattr(df, "empty", True):
                missing.append(aid); continue
            frame = df.reset_index().copy()
            cols = list(frame.columns)
            date_col = next((c for c in cols if "date" in str(c).lower()), cols[0])
            pnl_col = next((c for c in cols if str(c).lower() == "pnl"), None) or next((c for c in cols if "pnl" in str(c).lower()), cols[-1])
            if "alpha_id" in frame.columns:
                frame = frame[[date_col, "alpha_id", pnl_col]].rename(columns={date_col:"date", pnl_col:"pnl"})
            else:
                frame = frame[[date_col, pnl_col]].rename(columns={date_col:"date", pnl_col:"pnl"})
                frame["alpha_id"] = aid
            frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
            frame["pnl"] = pd.to_numeric(frame["pnl"], errors="coerce")
            frame = frame.dropna(subset=["date", "pnl"])
            if frame.empty: missing.append(aid)
            else: frames.append(frame)
        except Exception:
            missing.append(aid)
    if not frames:
        raise RuntimeError(f"Could not download PnL for any alpha ({len(missing)} failed).")
    pnl = pd.concat(frames, ignore_index=True)
    pivot = pnl.pivot_table(index="date", columns="alpha_id", values="pnl", aggfunc="last").sort_index()
    pivot = pivot.tail(252 * max(1, int(years)))
    return pivot, missing


def _correlation_from_pivot(pivot, threshold: float, missing: list[str]) -> dict:
    import pandas as pd
    corr = pivot.corr()
    cols = [str(c) for c in corr.columns]
    matrix = [[None if pd.isna(corr.iloc[i, j]) else float(corr.iloc[i, j])
               for j in range(len(cols))] for i in range(len(cols))]
    edges = {c: set() for c in cols}
    pairs = []
    for i, a in enumerate(cols):
        for b in cols[i + 1:]:
            v = corr.loc[a, b]
            if pd.isna(v): continue
            if abs(float(v)) < threshold:
                edges[a].add(b); edges[b].add(a)
            else:
                pairs.append({"a": a, "b": b, "correlation": float(v)})
    cliques = _max_cliques(cols, edges)
    for c in cols:
        if not edges[c] and [c] not in cliques: cliques.append([c])
    cliques.sort(key=len, reverse=True)
    return {"alpha_ids": cols, "threshold": threshold, "days": int(len(pivot)),
            "matrix": matrix, "correlated_pairs": sorted(pairs, key=lambda p: -abs(p["correlation"])),
            "clusters": cliques[:20], "best_set": cliques[0] if cliques else [], "missing": missing}


def correlation(alpha_ids: list, threshold: float = 0.7, years: int = 4, progress=None) -> dict:
    ids = list(dict.fromkeys(a.strip() for a in alpha_ids if a.strip()))
    if len(ids) < 2:
        raise RuntimeError("Give at least two alpha ids to correlate.")
    pivot, missing = _load_pnl_pivot(ids, years=years, progress=progress)
    if len(pivot.columns) < 2:
        raise RuntimeError(f"Could not download PnL for at least two alphas ({len(missing)} failed).")
    return _correlation_from_pivot(pivot, threshold, missing)


def portfolio_backtest(alpha_ids: list[str], weights: list[float], years: int = 4, progress=None) -> dict:
    """True weighted combined-PnL backtest over aligned BRAIN alpha PnL histories.

    This is intentionally separate from weighted individual Sharpe/Fitness.  The portfolio
    daily series is formed first from aligned daily PnL increments; portfolio diagnostics are
    then measured from that combined series.  Missing components make the backtest unavailable
    rather than being silently treated as zero.
    """
    import math, statistics
    ids = list(dict.fromkeys(str(x).strip() for x in alpha_ids if str(x).strip()))
    if len(ids) < 2 or len(weights) != len(ids):
        raise RuntimeError("Portfolio backtest requires at least two alpha ids and one weight per alpha.")
    ws = [float(x) for x in weights]
    total = sum(ws)
    if not math.isfinite(total) or abs(total) < 1e-12:
        raise RuntimeError("Portfolio weights must have a non-zero finite sum.")
    ws = [x / total for x in ws]
    pivot, missing = _load_pnl_pivot(ids, years=years, progress=progress)
    missing = list(dict.fromkeys(missing + [aid for aid in ids if aid not in pivot.columns]))
    if missing:
        return {"available": False, "missing": missing, "reason": "All portfolio members require aligned BRAIN PnL; missing components are not imputed."}
    pivot = pivot[ids].dropna(how="any")
    if len(pivot) < 3:
        return {"available": False, "missing": [], "reason": "Insufficient common PnL history for a combined backtest."}
    daily = pivot.diff().dropna(how="any")
    if daily.empty:
        return {"available": False, "missing": [], "reason": "No aligned daily PnL increments were available."}
    combined = daily.mul(ws, axis=1).sum(axis=1)
    cumulative = combined.cumsum()
    vals = [float(x) for x in combined.tolist() if math.isfinite(float(x))]
    if not vals:
        return {"available": False, "missing": [], "reason": "Combined PnL contained no finite observations."}
    mean = statistics.fmean(vals)
    vol = statistics.pstdev(vals) if len(vals) > 1 else 0.0
    sharpe = mean / vol * math.sqrt(252.0) if vol else None
    peaks = cumulative.cummax(); drawdowns = cumulative - peaks
    max_dd = float(drawdowns.min()) if len(drawdowns) else 0.0
    pos = sum(1 for x in vals if x > 0); neg = sum(1 for x in vals if x < 0)
    component = {}
    for aid, w in zip(ids, ws):
        d = daily[aid].astype(float)
        component[aid] = {"weight": w, "cumulative_contribution": float((d * w).sum()),
                          "daily_volatility": float(d.std(ddof=0)) if len(d) > 1 else 0.0}
    yearly = []
    years_seen = sorted(set(int(x) for x in combined.index.year))
    for year in years_seen:
        segment = combined[combined.index.year == year]
        arr = [float(x) for x in segment.tolist() if math.isfinite(float(x))]
        if not arr: continue
        m = statistics.fmean(arr); v = statistics.pstdev(arr) if len(arr) > 1 else 0.0
        yearly.append({"year": year, "observations": len(arr), "pnl": sum(arr),
                       "pnl_implied_sharpe": (m / v * math.sqrt(252.0)) if v else None})
    points = [{"date": str(idx.date()), "pnl": float(v)} for idx, v in cumulative.items()]
    return {"available": True, "members": ids, "weights": ws, "observations": len(vals),
            "start": str(daily.index[0].date()), "end": str(daily.index[-1].date()),
            "combined_cumulative_pnl": float(cumulative.iloc[-1]), "max_drawdown": max_dd,
            "daily_mean_pnl": mean, "daily_pnl_volatility": vol, "pnl_implied_sharpe": sharpe,
            "positive_days": pos / len(vals), "negative_days": neg / len(vals),
            "component_contributions": component, "yearly": yearly, "points": points,
            "note": "Measured from the weighted sum of aligned BRAIN daily PnL increments. It is not an average of individual alpha Sharpes."}


def test_period_evidence() -> dict:
    """Compare full-period and test-period runs for the same expression/configuration.

    This is a holdout diagnostic, not a claim of true out-of-sample performance. The newest
    result for each period wins so reruns remain reproducible and understandable.
    """
    with SessionLocal() as db:
        rows = db.scalars(select(M.SimResult).order_by(desc(M.SimResult.created_at))).all()
    groups = defaultdict(dict)
    for r in rows:
        key = (r.expression, r.region, r.delay, r.universe, r.neutralization)
        period = r.test_period or "P0Y0M0D"
        groups[key].setdefault(period, r)
    out = []
    for key, periods in groups.items():
        base = periods.get("P0Y0M0D") or periods.get("P0Y")
        if not base:
            continue
        for period, hold in periods.items():
            if period in {"P0Y0M0D", "P0Y"}:
                continue
            ratio = (hold.sharpe / base.sharpe) if base.sharpe not in (None, 0) and hold.sharpe is not None else None
            if hold.sharpe is None or hold.sharpe <= 0: label = "failed direction"
            elif ratio is not None and ratio >= .8: label = "strong retention"
            elif ratio is not None and ratio >= .6: label = "moderate retention"
            else: label = "weak retention"
            out.append({"expression": key[0], "region": key[1], "delay": key[2],
                        "universe": key[3], "neutralization": key[4], "test_period": period,
                        "baseline_alpha_id": base.alpha_id, "test_alpha_id": hold.alpha_id,
                        "baseline_sharpe": base.sharpe, "test_sharpe": hold.sharpe,
                        "baseline_fitness": base.fitness, "test_fitness": hold.fitness,
                        "sharpe_retention": round(ratio, 3) if ratio is not None else None,
                        "assessment": label})
    return {"comparisons": out, "count": len(out)}


def alpha_pnl(alpha_id: str, refresh: bool = False) -> dict:
    """Load an alpha dossier once, then serve it from SQLite on later visits.

    Summary metrics are already stored with every simulation. PnL and yearly recordsets are
    larger and are fetched lazily the first time a user opens the result. Caching them here makes
    the complete Results screen available without repeatedly contacting BRAIN.
    """
    with SessionLocal() as db:
        row = db.scalar(select(M.SimResult).where(M.SimResult.alpha_id == alpha_id)
                        .order_by(desc(M.SimResult.created_at)))
        evidence = json.loads(row.evidence_json or "{}") if row else {}
        cached = evidence.get("pnl_cache")
        if cached and not refresh:
            return {**cached, "source": "local"}
    pnl = engine.alpha_pnl(alpha_id)
    yearly = engine.alpha_yearly(alpha_id)
    payload = {"pnl": pnl, "yearly": yearly}
    if row:
        with SessionLocal() as db:
            # Serialize read/modify/write against a concurrent evidence refresh.
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            current = db.get(M.SimResult, row.id)
            if current:
                evidence = json.loads(current.evidence_json or "{}")
                previous = evidence.get("pnl_cache") or {}
                if not (pnl or {}).get("points") and (previous.get("pnl") or {}).get("points"):
                    payload["pnl"] = previous["pnl"]
                if not yearly and previous.get("yearly"):
                    payload["yearly"] = previous["yearly"]
                evidence["pnl_cache"] = payload
                current.evidence_json = json.dumps(evidence)
                db.commit()
    return {**payload, "source": "brain"}


def prod_corr_check(alpha_ids: list, threshold: float = 0.7, progress=None) -> dict:
    """Run BRAIN's PRODUCTION-correlation test for each alpha. This is the true submission gate:
    an alpha is submittable only if its prod-corr is below the threshold. BRAIN accepts ONE
    submission at a time, so this is judged PER ALPHA — not as a group. The measured value is
    written back onto the stored result so the Results screen's verdict becomes authoritative."""
    ids = list(dict.fromkeys(a.strip() for a in alpha_ids if a.strip()))
    if not ids:
        raise RuntimeError("Give at least one alpha id.")
    out = []
    for i, aid in enumerate(ids):
        if progress:
            progress(message=f"prod-corr {i + 1}/{len(ids)} · {aid}", total=len(ids), done=i)
        r = engine.prod_corr(aid, threshold)
        out.append(r)
        val = r.get("value")
        if val is not None:
            # Persist onto the most recent stored result for this alpha so its verdict updates.
            with SessionLocal() as db:
                row = db.scalar(select(M.SimResult).where(M.SimResult.alpha_id == aid)
                                .order_by(desc(M.SimResult.created_at)))
                if row is not None:
                    row.prod_corr = float(val)
                    db.commit()
    submittable = [r["alpha_id"] for r in out if r.get("submittable")]
    return {"threshold": threshold, "results": out, "submittable": submittable,
            "n_submittable": len(submittable)}


def evidence_check(alpha_ids: list, threshold: float = .7, progress=None) -> dict:
    """Fetch all available correlation/check evidence independently for each alpha."""
    from .evidence import merge_refresh, summarize

    ids = list(dict.fromkeys(x.strip() for x in alpha_ids if x.strip()))
    out = []
    owner = engine.cached_user_profile().get("user_id") or ""
    generation = engine.get_session_generation()
    for i, aid in enumerate(ids):
        if progress: progress(message=f"evidence {i + 1}/{len(ids)} · {aid}", total=len(ids), done=i)
        if generation != engine.get_session_generation() or owner != (engine.cached_user_profile().get("user_id") or ""):
            raise RuntimeError("Session changed during evidence checks.")
        with SessionLocal() as db:
            owners = set(db.scalars(select(M.SimResult.alpha_owner).where(M.SimResult.alpha_id == aid)))
        if owners and owner not in owners:
            out.append(merge_refresh(None, None, {"alpha_id": aid, "threshold": threshold,
                "submission_tests": [{"name": "RESULT_OWNER_UNVERIFIED", "result": "ERROR"}]}))
            if progress: progress(total=len(ids), done=i + 1)
            continue
        try:
            response = engine.alpha_correlations(aid, threshold)
        except (engine.SessionExpired, AssertionError):
            raise
        except Exception as exc:
            response = {"self": {"error": type(exc).__name__}, "production": {"error": type(exc).__name__},
                        "submission_tests": [{"name": "SUBMISSION_CHECKS", "result": "ERROR"}]}
        if (response.get("alpha_id", aid) != aid or generation != engine.get_session_generation()
                or owner != (engine.cached_user_profile().get("user_id") or "")):
            raise RuntimeError("Evidence response does not match the requested alpha or session.")
        with SessionLocal() as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = db.scalar(select(M.SimResult).filter_by(alpha_id=aid, alpha_owner=owner)
                            .order_by(desc(M.SimResult.created_at), desc(M.SimResult.id)))
            out.append(merge_refresh(db, row, {**response, "alpha_id": aid, "threshold": threshold}))
            db.commit()
        if progress: progress(total=len(ids), done=i + 1)
    return {"results": out, "count": len(out), "threshold": threshold, "summary": summarize(out)}


def experiment_ledger() -> dict:
    """Multiple-testing tracker: how many alphas have been simulated per region (and per dataset),
    so a result found only after a wide sweep can be treated with suspicion."""
    with SessionLocal() as db:
        total = db.scalar(select(func.count()).select_from(M.SimResult)) or 0
        by_region = db.execute(
            select(M.SimResult.region, func.count()).group_by(M.SimResult.region)).all()
        # variants per dataset (from the usage table, which credits fields/datasets on simulate)
        ds = db.execute(
            select(M.Usage.key, func.sum(M.Usage.count)).where(M.Usage.kind == "dataset")
            .group_by(M.Usage.key)).all()
    top_ds = sorted([{"dataset": k, "variants": int(v or 0)} for k, v in ds],
                    key=lambda x: -x["variants"])[:12]
    return {"total_simulated": total,
            "by_region": [{"region": r or "?", "simulated": n} for r, n in by_region],
            "by_dataset": top_ds}


def clear_results() -> dict:
    """Delete ALL stored simulation results."""
    with SessionLocal() as db:
        n = db.query(M.SimResult).delete()
        db.commit()
    return {"deleted": int(n or 0)}


def prune_bad_results(min_sharpe: float = 0.5, min_fitness: float = 0.5) -> dict:
    """Delete weak positive results while retaining strong negative inversion candidates."""
    from sqlalchemy import func
    with SessionLocal() as db:
        # Keep a row if its current direction is useful OR its inverse is worth testing.
        bad = db.query(M.SimResult).filter(
            func.coalesce(M.SimResult.sharpe, 0.0) < min_sharpe,
            func.coalesce(M.SimResult.fitness, 0.0) < min_fitness,
            func.coalesce(M.SimResult.sharpe, 0.0) > -min_sharpe,
            func.coalesce(M.SimResult.fitness, 0.0) > -min_fitness,
        )
        n = bad.delete(synchronize_session=False)
        db.commit()
    return {"deleted": int(n or 0), "min_sharpe": min_sharpe, "min_fitness": min_fitness}


def reset_all() -> dict:
    """Wipe everything the studio has LEARNED or GENERATED — results, usage, prompts, saved research
    sessions, and the catalogued datasets/fields. Does NOT touch the Operator Lab (seeded reference)
    or your BRAIN session/API keys."""
    out = {}
    with SessionLocal() as db:
        for label, model in (("results", M.SimResult), ("usage", M.Usage),
                             ("prompt_revisions", M.PromptRevision), ("prompts", M.Prompt),
                             ("template_revisions", M.TemplateRevision), ("templates", M.TemplateAsset),
                             ("portfolio_genomes", M.PortfolioGenome), ("portfolio_runs", M.PortfolioRun), ("meta_alpha_proposals", M.MetaAlphaProposal),
                             ("evolution_individuals", M.EvolutionIndividual), ("evolution_runs", M.EvolutionRun),
                             ("hypotheses", M.SavedHypothesis), ("collections", M.ResearchCollection),
                             ("research_sessions", M.ResearchSession),
                             ("account_alphas", M.AccountAlphaSnapshot), ("account_syncs", M.AccountResearchSync),
                             ("catalog_tasks", M.CatalogSyncTask), ("catalog_runs", M.CatalogSyncRun),
                             ("field_availability", M.FieldAvailability), ("field_concepts", M.FieldConcept),
                             ("dataset_availability", M.DatasetAvailability), ("dataset_concepts", M.DatasetConcept),
                             ("datasets", M.Dataset), ("fields", M.Field)):
            try:
                out[label] = int(db.query(model).delete() or 0)
            except Exception:
                out[label] = 0
        db.commit()
    return out


def passed_alpha_ids(limit: int = 40) -> list:
    with SessionLocal() as db:
        rows = db.scalars(select(M.SimResult.alpha_id)
                          .where(M.SimResult.passed_gate.is_(True), M.SimResult.alpha_id != "")
                          .order_by(desc(M.SimResult.created_at)).limit(limit)).all()
        return list(dict.fromkeys(rows))

# ── Experiment-intelligence evidence dashboard ──────────────────────────────────────

def experiment_intelligence(limit: int = 5000) -> dict:
    """Evidence-centric analytics over the normalized experiment kernel.

    Everything here is descriptive: strategy/prompt/operator associations are not causal
    effects.  The point is to expose evidence debt, search spend and downstream yield so
    the studio can decide what to test next instead of only ranking backtests.
    """
    def loads(text, default):
        try: return json.loads(text or "")
        except Exception: return default
    with SessionLocal() as db:
        trials = db.scalars(select(M.Trial).order_by(desc(M.Trial.created_at)).limit(max(1, limit))).all()
        proposals = db.scalars(select(M.ProposalEvent).order_by(desc(M.ProposalEvent.created_at)).limit(max(1, limit * 2))).all()
        evidence = db.scalars(select(M.Evidence).order_by(desc(M.Evidence.created_at)).limit(max(1, limit * 2))).all()
        candidates = {x.fingerprint: x for x in db.scalars(select(M.Candidate)).all()}
        features = {x.candidate_fingerprint: loads(x.payload_json, {}) for x in db.scalars(
            select(M.CandidateFeature).where(M.CandidateFeature.version == "structural-v1")).all()}
        lineages = db.scalars(select(M.CandidateLineage).order_by(desc(M.CandidateLineage.created_at)).limit(max(1, limit * 2))).all()

    trial_by_candidate: dict[str, list] = defaultdict(list)
    completed = 0; cache_hits = 0; fresh_cost = 0.0
    context_counts = Counter()
    family_counts = Counter()
    family_pass = Counter()
    for t in trials:
        trial_by_candidate[t.candidate_fingerprint].append(t)
        completed += int(t.status == "done")
        cache_hits += int(bool(t.cache_hit))
        fresh_cost += float(t.cost or 0.0) if not t.cache_hit else 0.0
        result = loads(t.result_json, {})
        passed = bool(result.get("passed_gate") or result.get("passed"))
        feat = features.get(t.candidate_fingerprint, {})
        # Stable coarse structural family: grammar + operator/field complexity + TS/group/vector mix.
        fam = (feat.get("operator_count", 0), feat.get("field_tokens", 0), feat.get("ts_operators", 0),
               feat.get("group_operators", 0), feat.get("vector_operators", 0))
        family_counts[fam] += 1; family_pass[fam] += int(passed)
        context_counts[(result.get("region", ""), result.get("delay", ""), result.get("universe", ""))] += 1

    strategy = defaultdict(lambda: {"proposals": 0, "accepted": 0, "simulated": 0, "passed": 0,
                                    "fitness_sum": 0.0, "fitness_n": 0})
    for p in proposals:
        arm = p.strategy or "unknown"; d = strategy[arm]
        d["proposals"] += 1; d["accepted"] += int(bool(p.accepted))
        seen = trial_by_candidate.get(p.candidate_fingerprint, []) if p.candidate_fingerprint else []
        if seen:
            d["simulated"] += 1
            # Attribute candidate outcome once per proposal to its latest normalized trial.
            r = loads(seen[0].result_json, {})
            d["passed"] += int(bool(r.get("passed_gate") or r.get("passed")))
            if r.get("fitness") is not None:
                d["fitness_sum"] += float(r["fitness"]); d["fitness_n"] += 1
    strategy_rows=[]
    for arm,d in strategy.items():
        n=max(1,d["proposals"]); accepted=max(1,d["accepted"]); simulated=max(1,d["simulated"])
        # Beta(1,1) posterior mean avoids presenting tiny samples as certainties.
        strategy_rows.append({"strategy":arm, **{k:v for k,v in d.items() if not k.endswith("_sum") and k!="fitness_n"},
            "acceptance_rate":round(d["accepted"]/n,4),
            "acceptance_posterior_mean":round((d["accepted"]+1)/(d["proposals"]+2),4),
            "simulation_rate":round(d["simulated"]/accepted,4),
            "pass_rate":round(d["passed"]/simulated,4),
            "pass_posterior_mean":round((d["passed"]+1)/(d["simulated"]+2),4),
            "mean_fitness":round(d["fitness_sum"]/d["fitness_n"],4) if d["fitness_n"] else None})
    strategy_rows.sort(key=lambda x:(x["pass_posterior_mean"],x["acceptance_posterior_mean"],x["proposals"]),reverse=True)

    ev_by_kind=defaultdict(lambda:{"available":0,"unavailable":0,"other":0})
    candidate_ev=defaultdict(set)
    for e in evidence:
        state = "available" if e.status == "available" else "unavailable" if e.status == "unavailable" else "other"
        ev_by_kind[e.kind][state]+=1
        if e.status == "available": candidate_ev[e.subject_fingerprint].add(e.kind)
    expected={"baseline","ablation","settings_sensitivity","temporal_holdout","delay_transfer","region_transfer","correlation","pnl_statistics"}
    debt=Counter()
    for fp in trial_by_candidate:
        have=candidate_ev.get(fp,set())
        for kind in expected-have: debt[kind]+=1

    lineage_ops=Counter(x.operation or x.strategy or "unknown" for x in lineages)
    family_rows=[]
    for fam,n in family_counts.most_common(40):
        family_rows.append({"family":{"operator_count":fam[0],"field_tokens":fam[1],"ts":fam[2],"group":fam[3],"vector":fam[4]},
                            "trials":n,"passed":family_pass[fam],"pass_posterior_mean":round((family_pass[fam]+1)/(n+2),4)})
    return {
        "completed_trials":completed,"cache_hits":cache_hits,
        "cache_hit_rate":round(cache_hits/max(1,completed),4),"fresh_evaluation_cost":round(fresh_cost,3),
        "unique_candidates":len(trial_by_candidate),"strategy_yield":strategy_rows,
        "evidence":{k:v for k,v in sorted(ev_by_kind.items())},
        "evidence_debt":[{"kind":k,"candidates_missing":v} for k,v in debt.most_common()],
        "family_exposure":family_rows,"lineage_operations":[{"operation":k,"count":v} for k,v in lineage_ops.most_common(30)],
        "contexts":[{"region":k[0],"delay":k[1],"universe":k[2],"trials":v} for k,v in context_counts.most_common(60)],
        "note":"Associations and posterior summaries are descriptive research telemetry, not causal estimates."
    }
