"""Staged ("auto-configured") simulation that compounds from the user's own results.

Manual mode simulates every expression in every chosen universe x neutralization. Staged mode:

1. Screen   - each expression once, in the configuration with the best track record for this region
              and delay (learned from stored results, smoothed toward a neutral prior).
2. Broaden  - only promising expressions (passed, or |Sharpe| / fitness above a bar) are tried in the
              next-best configurations. Strongly negative ones are retried negated.
3. Every result is stored as usual, so the priors improve with each run; later runs (and other
   panels) read the same evidence.

The configurations stay inside the universes and neutralizations the user allowed, and a budget caps
the total number of simulations.
"""
from __future__ import annotations

import math

from app.db import models as M
from app.db.base import SessionLocal


def config_priors(region: str, delay: int, universes: list[str], neutralizations: list[str]) -> list[dict]:
    """Rank allowed (universe, neutralization) pairs by smoothed historical success."""
    allowed = [(u, n) for u in universes for n in neutralizations]
    with SessionLocal() as db:
        rows = db.query(M.SimResult.universe, M.SimResult.neutralization, M.SimResult.passed_gate,
                        M.SimResult.sharpe, M.SimResult.fitness).filter(
            M.SimResult.region == region, M.SimResult.delay == int(delay),
            M.SimResult.universe.in_(universes), M.SimResult.neutralization.in_(neutralizations)).all()
    stats = {pair: {"n": 0, "passed": 0, "abs_sharpe": 0.0, "fitness": 0.0} for pair in allowed}
    for universe, neutralization, passed, sharpe, fitness in rows:
        st = stats.get((universe, neutralization))
        if st is None:
            continue
        st["n"] += 1; st["passed"] += int(bool(passed))
        st["abs_sharpe"] += abs(float(sharpe or 0)); st["fitness"] += max(0.0, float(fitness or 0))
    total_n = sum(s["n"] for s in stats.values())
    base_pass = (sum(s["passed"] for s in stats.values()) + 1) / (total_n + 10)
    base_sharpe = (sum(s["abs_sharpe"] for s in stats.values()) + 5) / (total_n + 10)
    k = 8  # pseudo-observations: little history stays close to the overall baseline
    ranked = []
    for order, ((universe, neutralization), st) in enumerate(stats.items()):
        n = st["n"]
        pass_rate = (st["passed"] + k * base_pass) / (n + k)
        mean_sharpe = (st["abs_sharpe"] + k * base_sharpe) / (n + k)
        score = pass_rate + 0.15 * mean_sharpe
        ranked.append({"universe": universe, "neutralization": neutralization, "evidence": n,
                       "pass_rate": round(pass_rate, 4), "mean_abs_sharpe": round(mean_sharpe, 3),
                       "score": round(score, 4), "_order": order})
    # Ties (e.g. no history at all) keep the user's own ordering of universes and neutralizations.
    ranked.sort(key=lambda x: (-x["score"], x["_order"]))
    for x in ranked:
        x.pop("_order", None)
    return ranked


def promising(row: dict, bar_sharpe: float, bar_fitness: float) -> str | None:
    """'keep' for a candidate worth broadening, 'invert' for a strong negative, else None."""
    sharpe = float(row.get("sharpe") or 0); fitness = float(row.get("fitness") or 0)
    if row.get("passed") or sharpe >= bar_sharpe or fitness >= bar_fitness:
        return "keep"
    if sharpe <= -bar_sharpe:
        return "invert"
    return None


def estimate(expressions: int, configurations: int, broaden: int, promote_share: float = .25, invert_share: float = .08) -> dict:
    manual = expressions * configurations
    staged = expressions + math.ceil(expressions * promote_share) * min(broaden, max(0, configurations - 1)) \
        + math.ceil(expressions * invert_share)
    return {"manual": manual, "staged_estimate": min(manual + math.ceil(expressions * invert_share), staged),
            "saving_pct": round(100 * (1 - min(manual, staged) / manual), 1) if manual else 0.0}


def run_staged(*, simulate, expressions: list[str], region: str, delay: int, universes: list[str],
               neutralizations: list[str], budget: int = 0, broaden: int = 2, bar_sharpe: float = 1.0,
               bar_fitness: float = .7, test_negations: bool = True, progress=lambda **_: None,
               should_cancel=lambda: False) -> dict:
    """`simulate(expressions, explicit_configs, stage)` runs one stage through the normal simulator."""
    exprs = list(dict.fromkeys(e.strip() for e in expressions if e.strip()))
    priors = config_priors(region, delay, universes, neutralizations)
    if not exprs or not priors:
        raise ValueError("Staged simulation needs expressions and at least one universe and neutralization.")
    budget = int(budget or 0) or estimate(len(exprs), len(priors), broaden)["staged_estimate"]
    anchor = priors[0]
    progress(message=f"Stage 1 · screening {len(exprs)} expression(s) on {anchor['universe']} / {anchor['neutralization']} "
                     f"(best track record: {anchor['evidence']} prior results)", phase="staged_screen")
    first_batch = exprs[:budget]
    stage1 = simulate(first_batch, [{"expr": e, "universe": anchor["universe"], "neutralization": anchor["neutralization"]}
                                    for e in first_batch], "screen")
    results = list(stage1.get("results") or [])
    used = len(first_batch); stage2_configs = []; negations = []
    if (not should_cancel() and not stage1.get("cancelled")
            and not set(stage1.get("failure_summary") or {}) - {"child_rejected"}):
        ranked = sorted(results, key=lambda r: -abs(float(r.get("sharpe") or 0)))
        others = priors[1:1 + max(0, int(broaden))]
        for row in ranked:
            verdict = promising(row, bar_sharpe, bar_fitness)
            if verdict == "keep":
                for cfg in others:
                    if used >= budget:
                        break
                    stage2_configs.append({"expr": row.get("expr"), "universe": cfg["universe"], "neutralization": cfg["neutralization"]})
                    used += 1
            elif verdict == "invert" and test_negations and used < budget:
                negated = f"-({row.get('expr')})"
                negations.append(negated)
                stage2_configs.append({"expr": negated, "universe": anchor["universe"], "neutralization": anchor["neutralization"]})
                used += 1
    stage2 = {}
    if stage2_configs and not should_cancel():
        progress(message=f"Stage 2 · broadening {len({c['expr'] for c in stage2_configs})} promising expression(s) "
                         f"into {len(stage2_configs)} configuration(s)", phase="staged_broaden")
        stage2 = simulate(list(dict.fromkeys(c["expr"] for c in stage2_configs)), stage2_configs, "broaden")
        results += list(stage2.get("results") or [])
    manual = len(exprs) * len(priors)
    merged = {**stage1, "results": results,
              "passed": sum(1 for r in results if r.get("passed")),
              "fresh_simulated": int(stage1.get("fresh_simulated") or 0) + int(stage2.get("fresh_simulated") or 0),
              "reused": int(stage1.get("reused") or 0) + int(stage2.get("reused") or 0),
              "completed_results": len(results),
              "configs": len(first_batch) + len(stage2_configs),
              "cancelled": bool(stage1.get("cancelled") or stage2.get("cancelled") or should_cancel()),
              "errors": list(dict.fromkeys((stage1.get("errors") or []) + (stage2.get("errors") or [])))[:20]}
    from collections import Counter
    for field in ("fresh_calls", "simulated", "cache_hits", "cache_misses"):
        merged[field] = sum(int(stage.get(field) or 0) for stage in (stage1, stage2))
    merged["missing"] = ((stage1.get("missing") or []) + (stage2.get("missing") or []))[:1000]
    merged["failure_summary"] = dict(Counter(stage1.get("failure_summary") or {})
                                     + Counter(stage2.get("failure_summary") or {}))
    merged["staged"] = {"anchor": anchor, "priors": priors[:8], "screened": len(first_batch),
                        "broadened": len(stage2_configs) - len(negations), "negations": len(negations),
                        "simulations": len(first_batch) + len(stage2_configs), "manual_equivalent": manual,
                        "saved": max(0, manual - len(first_batch) - len(stage2_configs)), "budget": budget,
                        "bar": {"sharpe": bar_sharpe, "fitness": bar_fitness}}
    return merged

def campaign_screen(expressions, settings):
    """Freeze the first stage for a single verified profile without loading global priors."""
    return [{"candidate_id": f"root-{index + 1}", "expression": expr, "settings": dict(settings)}
            for index, expr in enumerate(expressions) if expr.strip()]
