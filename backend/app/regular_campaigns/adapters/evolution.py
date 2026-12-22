"""Train feedback for the existing Regular parameter TPE and MAP-Elites map."""
from app.evolution import maps, service
from app.heuristics import catalog_guard
from . import probes
from ..evidence import quality_pass
from .memetic import verified


def gen1(profile, raws, target="EVOLUTION"):
    records, issues = verified(raws, profile, target)
    result = []
    for item in records[:4]:
        if not quality_pass(item["metrics"], profile["thresholds"]):
            issues.append("GEN1_TRAIN_QUALITY_REQUIRED")
            continue
        days = item["pnl_dates"]
        result.append({"ref": item["term_id"], "role": "GEN1", "expression": item["expression"],
                       "settings": profile["settings"], "dataset": item["dataset"],
                       "train": {"metrics": item["metrics"], "dates": days,
                                 "period": [days[0], days[-1]], "pnl_points": item["pnl"]}})
    return result, list(dict.fromkeys(issues))


def train_catalog(profile):
    market = probes.matching_profile(profile)
    typed = profile.get("probe_fields", {})
    return catalog_guard.default_catalog_snapshot(market, fields={
        key: {"field_type": row["type"], "dataset_id": row["dataset"]}
        for key, row in typed.items() if row.get("verified") is True
    })


def propose(cfg, profile, parents, rng, cap):
    if not parents or not cap:
        return [], 0, ["NO_TRAIN_PARENT"]
    settings = profile["settings"]
    observations = [
        {"alpha_id": item["ref"], "status": "done", "expression": item["expression"], "settings": item["settings"],
         "fitness": item["train"]["metrics"].get("fitness"), "turnover": item["train"]["metrics"].get("turnover"),
         "complexity": service._complexity(item["expression"]), "ordinal": i}
        for i, item in enumerate(parents)
    ]
    archive = maps.elite_map("campaign", "regular_live", observations)
    leaders = [parents[entry["trial_id"]] for entry in archive["elites"]] or parents
    levels = profile.get("domains", {}).get("decay", {})
    decays = levels.get("levels", [settings["decay"]]) if levels.get("verified") else [settings["decay"]]
    protocol = {**settings, "neutralizations": [settings["neutralization"]],
                "speed_profile": "deep", "direction": {"decay_values": decays}}
    count = min(cap, max(1, cfg["per_line"]))
    seed = rng.randrange(2**32)
    samples = service.proposals(protocol, observations, count, seed)
    result = []
    windows = (5, 10, 22, 44, 88, 176)
    for i, sample in enumerate(samples):
        parent = leaders[i % len(leaders)]
        # Use the incumbent as the only leading parent for this proposal branch.
        window = rng.choice(windows)
        expr = f"ts_mean({parent['expression']},{window})"
        result.append({"expression": expr, "settings": {**parent["settings"], **sample["settings"]},
                       "parents": [{"ref": parent["ref"], "role": parent.get("role", "LEADING")}],
                       "operation": "EVOLUTION_TPE_MAP",
                       "changes": {"window": window, "map_cells": archive["occupied"], "tpe": sample["mode"],
                                   "trained_on": sample["observations"], "seed": seed}})
    return result, len(result), []
