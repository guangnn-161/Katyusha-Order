"""What the user's own simulation history teaches - shared by every research panel.

* operator_priors   - which operators tend to appear in passing alphas (smoothed, so thin evidence
                      stays near the baseline). Alpha Lab, AutoPilot and Template Studio use it to
                      order exploration, never to stop exploring.
* weekly_learning   - "what we learned": pass rate trend, best settings, operators and fields with
                      evidence, invert leads, and next hypotheses to send to Alpha Lab.
* since_report      - everything that finished since a timestamp (the morning report).
* shortlist         - passing alphas ranked for submission by quality and uniqueness versus the
                      submitted portfolio (BRAIN self-correlation), one per idea.
All figures are descriptive associations from local results, not causal attributions.
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict

from sqlalchemy import desc, select

from app.db import models as M
from app.db.base import SessionLocal

_RECENT_LIMIT = 20000


def _rows(region: str = "", delay: int | None = None, since: float = 0.0, limit: int = _RECENT_LIMIT):
    with SessionLocal() as db:
        q = select(M.SimResult).order_by(desc(M.SimResult.created_at))
        if region:
            q = q.where(M.SimResult.region == region)
        if delay is not None:
            q = q.where(M.SimResult.delay == int(delay))
        if since:
            q = q.where(M.SimResult.created_at >= float(since))
        return db.scalars(q.limit(limit)).all()


def _shrunk(passes: int, n: int, base: float, k: float = 10.0) -> float:
    return (passes + base * k) / (n + k)


def operator_priors(region: str = "", delay: int | None = None, rows=None) -> dict[str, dict]:
    """Per-operator smoothed pass rate and mean |Sharpe| from local results."""
    from app.generation.service import _operators_in
    rows = _rows(region, delay) if rows is None else rows
    stats: dict[str, dict] = defaultdict(lambda: {"n": 0, "passes": 0, "abs_sharpe": 0.0})
    for r in rows:
        try:
            ops = set(_operators_in(r.expression or ""))
        except Exception:
            continue
        for op in ops:
            st = stats[op]; st["n"] += 1; st["passes"] += int(bool(r.passed_gate)); st["abs_sharpe"] += abs(float(r.sharpe or 0))
    total = sum(s["n"] for s in stats.values()); passes = sum(s["passes"] for s in stats.values())
    base = (passes + 1) / (total + 10) if total else .05
    out = {}
    for op, st in stats.items():
        rate = _shrunk(st["passes"], st["n"], base)
        out[op] = {"n": st["n"], "passes": st["passes"], "pass_rate": round(rate, 4),
                   "lift": round(rate / base, 3) if base else 1.0, "mean_abs_sharpe": round(st["abs_sharpe"] / max(1, st["n"]), 3)}
    return out


def boosted_operators(region: str = "", delay: int | None = None, min_lift: float = 1.15, min_n: int = 5) -> set[str]:
    """Operators whose evidence beats the baseline; used to *order* exploration, not restrict it."""
    try:
        return {op for op, x in operator_priors(region, delay).items() if x["n"] >= min_n and x["lift"] >= min_lift}
    except Exception:
        return set()


def _summary(rows) -> dict:
    n = len(rows); passed = sum(1 for r in rows if r.passed_gate)
    invert = sum(1 for r in rows if r.inversion_candidate)
    best = sorted(rows, key=lambda r: -(abs(float(r.sharpe or 0)) * 10 + abs(float(r.fitness or 0))))[:5]
    return {"simulations": n, "passed": passed, "pass_rate": round(passed / n, 4) if n else 0.0, "invert_leads": invert,
            "top": [{"alpha_id": r.alpha_id, "expression": r.expression, "region": r.region, "delay": r.delay,
                     "universe": r.universe, "neutralization": r.neutralization, "sharpe": r.sharpe, "fitness": r.fitness,
                     "passed": bool(r.passed_gate), "invert": bool(r.inversion_candidate)} for r in best]}


def weekly_learning(days: int = 7) -> dict:
    now = time.time(); start = now - days * 86400; prev_start = start - days * 86400
    recent = _rows(since=start)
    previous = [r for r in _rows(since=prev_start) if r.created_at < start]
    out = {"days": days, "this_period": _summary(recent), "previous_period": _summary(previous)}
    # Best settings per region/delay seen in the period (from all history, so evidence accumulates).
    settings = []
    for region, delay in sorted({(r.region, int(r.delay)) for r in recent}):
        groups: dict[tuple, list] = defaultdict(list)
        for r in _rows(region, delay):
            groups[(r.universe, r.neutralization)].append(r)
        base = (sum(1 for g in groups.values() for r in g if r.passed_gate) + 1) / (sum(len(g) for g in groups.values()) + 10)
        ranked = sorted(((_shrunk(sum(1 for r in g if r.passed_gate), len(g), base), len(g), u, nn) for (u, nn), g in groups.items()), reverse=True)
        if ranked:
            rate, count, universe, neutralization = ranked[0]
            settings.append({"region": region, "delay": delay, "universe": universe, "neutralization": neutralization,
                             "pass_rate": round(rate, 4), "evidence": count, "baseline": round(base, 4)})
    out["best_settings"] = settings
    priors = operator_priors(rows=_rows())
    ops = sorted((dict(op=o, **x) for o, x in priors.items() if x["n"] >= 5), key=lambda x: -x["lift"])
    out["operators_working"] = ops[:8]
    out["operators_not_working"] = [x for x in sorted(ops, key=lambda x: x["lift"]) if x["lift"] < .8][:6]
    try:
        from app.catalog.service import field_outcomes
        fields = field_outcomes(limit=8)
        out["fields_working"] = [f for f in fields.get("fields", []) if f.get("n", 0) >= 3][:8]
    except Exception:
        out["fields_working"] = []
    hypotheses = []
    for x in out["operators_working"][:3]:
        hypotheses.append(f"Build new ideas around {x['op']} (pass rate {x['pass_rate']:.0%} over {x['n']} results, {x['lift']:.1f}x baseline) "
                          "on datasets you have not combined it with yet.")
    for f in out["fields_working"][:2]:
        hypotheses.append(f"Explore different mechanisms on {f['field_id']} (passes {f['passes']} of {f['n']}); vary horizon and normalisation.")
    if out["this_period"]["invert_leads"]:
        hypotheses.append(f"Test the {out['this_period']['invert_leads']} strong negative result(s) negated - they carry signal in the opposite direction.")
    for s in settings[:2]:
        hypotheses.append(f"In {s['region']} D{s['delay']}, {s['universe']} / {s['neutralization']} has your best pass rate ({s['pass_rate']:.0%}); "
                          "screen new ideas there first.")
    out["next_hypotheses"] = hypotheses
    out["notice"] = "Descriptive associations from your own results, not causal attributions."
    return out


def since_report(since: float) -> dict:
    rows = _rows(since=float(since or 0))
    report = _summary(rows)
    failures = [r for r in rows if not r.passed_gate and not r.inversion_candidate]
    reasons: dict[str, int] = defaultdict(int)
    is_counts = Counter()
    for r in failures:
        try:
            recorded = json.loads(r.gate_reasons or "[]")
        except (TypeError, ValueError):
            continue
        if not isinstance(recorded, list):
            continue
        for reason in dict.fromkeys(str(x).strip() for x in recorded if x):
            match = re.fullmatch(r"(\d+) IS test fail", reason)
            if match:
                is_counts[int(match[1])] += 1
            else:
                label = reason if reason in {"no Fitness", "no Sharpe", "submission check FAIL"} else reason.partition(" ")[0]
                reasons[label] += 1
    report["is_test_failures"] = [{"failed": n, "count": count} for n, count in is_counts.most_common()]
    report["common_failures"] = sorted(({"reason": k, "count": v} for k, v in reasons.items()), key=lambda x: -x["count"])[:5]
    report["since"] = float(since or 0)
    return report


def shortlist(region: str = "", delay: int | None = None, n: int = 20) -> dict:
    """Passing alphas for submission: quality x uniqueness, one per idea, unknown correlation flagged."""
    from app.generation import operator_plan as P
    from app.generation.service import _leaf_idents
    rows = [r for r in _rows(region, delay) if r.passed_gate and r.alpha_id]
    picked, ideas = [], set()
    scored = []
    for r in rows:
        sharpe = float(r.sharpe or 0); fitness = float(r.fitness or 0)
        quality = .6 * min(1.0, sharpe / 3) + .4 * min(1.0, fitness / 2.5)
        corr = r.self_corr if r.self_corr is not None else None
        uniqueness = 1 - max(0.0, float(corr)) if corr is not None else None
        score = quality * (uniqueness if uniqueness is not None else .6)   # unknown correlation is discounted, not hidden
        scored.append((score, r, quality, uniqueness))
    scored.sort(key=lambda x: -x[0])
    for score, r, quality, uniqueness in scored:
        try: fields = set(_leaf_idents(r.expression or ""))
        except Exception: fields = set()
        key = P.idea_key(r.expression or "", fields)
        if key in ideas:
            continue          # same idea in another configuration or window: keep the best one
        ideas.add(key)
        picked.append({"alpha_id": r.alpha_id, "expression": r.expression, "region": r.region, "delay": r.delay,
                       "universe": r.universe, "neutralization": r.neutralization, "sharpe": r.sharpe, "fitness": r.fitness,
                       "self_corr": r.self_corr, "prod_corr": r.prod_corr, "quality": round(quality, 3),
                       "uniqueness": None if uniqueness is None else round(uniqueness, 3), "score": round(score, 4),
                       "needs_evidence": r.self_corr is None})
        if len(picked) >= n:
            break
    return {"shortlist": picked, "candidates": len(rows),
            "notice": "Uniqueness uses BRAIN self-correlation against your submitted alphas; run Check evidence where it is unknown."}
