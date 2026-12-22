"""Bounded Train-only proposals from verified Memetic Gen1 terms."""
from collections import defaultdict
from random import Random
from math import isfinite

import numpy as np
from wqtool import is_validation, memetic, production_search

from . import probes

MIXED_DAYS = 754


def verified(raws, profile, target="HEURISTICS"):
    records, issues, seen = [], [], set()
    for raw in raws:
        terms, failures = probes.validate_terms([raw], profile, target)
        issues.extend(item["reason"] for item in failures)
        if not terms or terms[0]["field"] in seen:
            continue
        row = terms[0]
        seen.add(row["field"])
        records.append({**row, "metrics": raw.get("train_metrics") or {}})
    return records, issues


def propose(cfg, profile, raws, rng, cap):
    rows, issues = verified(raws, profile)
    groups = defaultdict(list)
    for row in rows:
        groups[row["dataset"]].append(row)
    mixed = cfg["kind"] == "MEMETIC_NEWORDER" and cfg.get("mixed", False)
    if mixed and len(groups) < 2:
        return [], 0, [*issues, "MIXED_POOL_REQUIRED"]
    if not groups:
        return [], 0, [*issues, "GEN1_REQUIRED"]
    ranked = sorted(groups.values(), key=lambda items: (-len(items), items[0]["dataset"]))
    selected = ranked[0] + ranked[1] if mixed else ranked[0]
    if len(selected) < memetic.K_MIN:
        return [], 0, [*issues, "INSUFFICIENT_GEN1_TERMS"]
    all_days = profile["periods"]["train"]
    maps = [is_validation._daily_pnl({"kind": "daily", "rows": item["pnl"]}, all_days, None) for item in selected]
    common = set.intersection(*(set(values) for values in maps))
    minimum = MIXED_DAYS if mixed else probes.minimum_days(profile, "HEURISTICS")
    if len(common) < minimum:
        return [], 0, [*issues, "INSUFFICIENT_COMMON_TRAIN"]
    days = [day for day in all_days if day in common]
    bank = []
    for item, values in zip(selected, maps, strict=True):
        vector = np.array([values[day] for day in days], dtype=float)
        turnover = item["metrics"].get("turnover")
        if turnover is not None and (type(turnover) not in (int, float) or not isfinite(turnover) or turnover < 0):
            continue
        deviation = float(vector.std())
        if deviation > 0 and (turnover is not None or cfg["kind"] != "MEMETIC_LEGACY"):
            bank.append(memetic.Term(item["expression"], item["field"], "gen1", 0, vector / deviation,
                                     memetic.sharpe(vector), turnover if turnover is not None else 1.0, item["dataset"]))
    if len(bank) < memetic.K_MIN or mixed and len({term.dataset for term in bank}) < 2:
        return [], 0, [*issues, "INSUFFICIENT_TRAIN_METRICS"]

    amounts = []
    seed_count = min(cfg["seed_count"], production_search.MAX_SEARCH_SEEDS, cap)
    if not seed_count:
        return [], 0, [*issues, "LOCAL_CAP"]
    # Keep deterministic one-process execution at the campaign checkpoint boundary.
    processes = production_search.search_worker_count(seed_count, min(1, cfg["max_workers"]))
    per_seed, remainder = divmod(cap, seed_count)
    before = {item["expression"]: item for item in selected}
    for index in range(seed_count):
        n = per_seed + (index < remainder)
        seed = rng.randrange(2**32)
        engine = memetic.Search(bank, [], rng=Random(seed), budget=n, require_mixed=mixed,
                                train_only=True, strict_budget=True, retain_pnl=False,
                                objective="h" if cfg["kind"] == "MEMETIC_LEGACY" else "sharpe")
        current = None
        for pos in range(n):
            # Revisit a local move from the best member with periodic seeded restarts.
            ensemble = engine.random_ens() if current is None or pos % 4 == 0 else engine.mutate(current.ens)
            record = engine.H(ensemble)
            if current is None or record.search_score > current.search_score:
                current = record
        amounts.append((seed, engine))
    records = [(record, seed) for seed, engine in amounts for record in engine.cache.values()
               if isfinite(record.search_score)]
    records.sort(key=lambda pair: (-pair[0].search_score, -len(pair[0].ens.terms), pair[0].ens.terms, pair[0].ens.decay))
    result = []
    variants = variants_for(records, cfg, before, mixed)
    for ensemble, seed, operation, before_terms in variants:
        expression = ensemble.expr()
        if operation == "SMOOTH":
            expression = f"ts_mean({expression},5)"
        terms = [dict(role="GEN1", ref=before[key]["term_id"], dataset=before[key]["dataset"],
                      expression=key, sign=sign) for key, sign in ensemble.terms]
        decay_levels = profile.get("domains", {}).get("decay", {}).get("levels", [])
        decay = ensemble.decay if ensemble.decay in decay_levels else profile["settings"]["decay"]
        result.append({"expression": expression, "settings": {**profile["settings"], "decay": decay},
                       "operation": operation, "parents": terms,
                       "changes": {"seed": seed, "seed_count": seed_count, "processes": processes,
                                   "common_days": len(days), "before_terms": before_terms, "after_terms": list(ensemble.terms)}})
    return result, sum(engine.evals for _, engine in amounts), list(dict.fromkeys(issues))


def variants_for(records, cfg, before, mixed):
    variants = [(record.ens, seed, "COMBINE", []) for record, seed in records[:cfg["per_line"]]]
    if not records:
        return variants
    best, seed = records[0]
    if cfg.get("mutation"):
        variants.insert(1, (best.ens, seed, "SMOOTH", list(best.ens.terms)))
    if cfg.get("drop_term"):
        for record, seed in records:
            if len(record.ens.terms) <= memetic.K_MIN:
                continue
            reduced = memetic.Ens(record.ens.terms[:-1], record.ens.decay)
            if not mixed or len({before[key]["dataset"] for key, _ in reduced.terms}) >= 2:
                variants.insert(2, (reduced, seed, "DROP_TERM", list(record.ens.terms)))
                break
    return variants
