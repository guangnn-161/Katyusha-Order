"""Expose proposal operators from Heuristic 022 without invoking its transport."""
from itertools import islice

from app.heuristics import path_relinking as path, vns
from . import evolution, probes


def propose(cfg, profile, parents, rng, cap, *, terms=()):
    if not parents or cap <= 0:
        return [], 0, ["NO_TRAIN_PARENT"]
    if cfg["kind"] == "PATH":
        return relink(cfg, profile, parents, cap)
    parent = parents[0]
    catalog = evolution.train_catalog(profile)
    market = profile["periods"]["train"]
    policy = vns.build_vns_policy(vns.VnsConfig(local_eval_cap=cap, cross_dataset=cfg["mixed"]))
    tokens = {term["term_id"]: {"field_id": term["field"], "dataset_id": term["dataset"],
                              "pnl_dates": term["pnl_dates"], "ref": term["term_id"]} for term in terms}
    origin_keys = [key for key, value in tokens.items() if value["field_id"] in parent["fields"]]
    rows = []
    for group in policy["neighborhood_order"]:
        smooth = (parent["train"]["metrics"].get("turnover") or 0) >= policy["high_turnover_threshold"]
        edits = vns._edits(parent["expression"], group, origin_keys, tokens, catalog, policy, set(market), smooth)
        for change in islice(edits, min(policy["group_caps"][group], cap - len(rows))):
            expression = parent["expression"]
            rows.append({
                "expression": expression[:change.start] + change.after + expression[change.end:],
                "settings": parent["settings"], "operation": "VNS",
                "parents": [{"ref": parent["ref"], "role": parent.get("role", "LEADING")}, *(
                    [{"ref": change.term_id, "role": "DONOR"}] if change.term_id else [])],
                "changes": {"field": change.field, "before": expression[change.start:change.end],
                            "after": change.after, "neighborhood": group},
            })
    return rows, len(rows), [] if rows else ["NO_NEW_NEIGHBORHOOD"]


def relink(cfg, profile, parents, cap):
    if len(parents) < 2:
        return [], 0, ["TWO_TRAIN_PARENTS_REQUIRED"]
    start, end = parents[:2]
    market = probes.matching_profile(profile)
    def endpoint(item):
        return {**item, "profile": market, "train_quality": item["train"]["metrics"].get("fitness"),
                "train_pnl": item["train"]["pnl_points"]}
    policy = path.PathRelinkingConfig(cross_dataset=cfg["mixed"], step_cap=min(cap, 8),
                                     min_overlap_days=20, quality_floor=profile["thresholds"]["fitness"])
    gate = path.evaluate_pair_eligibility(endpoint(start), endpoint(end), profile=market,
                                          schedule_train_dates=profile["periods"]["train"], config=policy)
    if not gate.eligible:
        return [], 0, [gate.reason.upper() if gate.reason else "PAIR_UNVERIFIED"]
    steps = path.generate_path_steps(start["expression"], end["expression"], step_cap=policy.step_cap)
    return [{"expression": step["expression"], "settings": start["settings"], "operation": "PATH_RELINK",
             "parents": [{"ref": start["ref"], "role": "LEADING"}, {"ref": end["ref"], "role": "DONOR"}],
             "changes": step["changed_component"]} for step in steps], len(steps), []
