from math import isfinite

from app.heuristics.is_protocol import ISSchedule
from .errors import CampaignError
from .identity import digest
from .pool import version


def preview(profile, pool, draft, *, offline_available, paired_available=False):
    schedule = profile["periods"]
    try:
        ISSchedule(schedule["train"], schedule["validation"], schedule["final"])
    except (ValueError, KeyError, TypeError):
        raise CampaignError("INVALID_SCHEDULE", "Verified Train, Validation and Final periods required.") from None
    minimums = profile["thresholds"]
    if not all(type(minimums.get(key)) in {int, float} and isfinite(minimums[key])
               for key in ("sharpe", "fitness")):
        raise CampaignError("UNVERIFIED_GATES", "Quality thresholds are missing.")
    steps = {name: draft[name] for name in ("pilot", "rescue", "robustness")}
    directions = draft.get("direction_plan")
    if directions:
        steps["search"] = directions["sim_cap"]
    cap = draft["budget"]
    if sum(steps.values()) > cap or steps["pilot"] < 1:
        raise CampaignError("INVALID_BUDGET", "Step limits must fit the total budget.", status=400)
    blocks = []
    if not pool["expressions"]:
        blocks.append("EMPTY_POOL")
    if not offline_available:
        blocks.append("OFFLINE_PROVIDER_UNAVAILABLE")
    paired = draft["mode"] == "AB"
    if directions and (paired or not paired_available):
        blocks.append("DIRECTIONS_REQUIRE_SINGLE_DURABLE")
    if paired:
        from .arms import BUDGET, VERSION, design

        if cap != BUDGET or (profile["region"], profile["settings"].get("universe"),
                            profile["settings"].get("delay")) != ("TWN", "TOP500", 1):
            blocks.append("TWN_D1_TOP500_40_REQUIRED")
        if not paired_available:
            blocks.append("AB_DURABLE_FIXTURE_REQUIRED")
        expressions = list(dict.fromkeys(pool["expressions"]))
        manual = (pool.get("comparison") or {}).get("a_order")
        if not isinstance(manual, list) or any(not isinstance(expr, str) for expr in manual) or (
            len(manual) != len(expressions) or set(manual) != set(expressions)
        ):
            blocks.append("BASELINE_ORDER_REQUIRED")
    # Candidate outcome and the required robustness variants are only known after pilot.
    result = {
        "source_version": version(profile, pool), "settings": profile["settings"], "schedule": schedule,
        "candidate_count": len(pool["expressions"]), "budget": cap, "limits": steps,
        "reserved": steps["rescue"] + steps["robustness"] + steps.get("search", 0), "max_groups": 1,
        "required_new_sends_known": 0, "conditional_steps": ["rescue", "robustness", "native_check"],
        "blocked": blocks,
    }
    if paired:
        result["comparison"] = {"protocol": VERSION, "per_arm": BUDGET, "physical_cap": 2 * BUDGET,
                                "designs": design(steps)}
    if directions:
        from .search import compatibility
        result["directions"] = compatibility(profile, pool, directions)
        result["conditional_steps"].insert(1, "search")
        if policy := directions.get("allocation"):
            result["allocation"] = policy
    if snapshot := pool.get("proposal_pool"):
        result["proposal_pool"] = {"digest": snapshot["digest"], "accepted": len(snapshot["candidates"]),
                                   "rejected": len(snapshot["rejected"]), "reserves": len(snapshot["reserves"])}
    if proof := pool.get("playbook"):
        result["playbook"] = proof
    result["digest"] = digest([draft, result])
    result["quality_thresholds"] = {key: profile.get("thresholds", {}).get(key) for key in ("fitness", "sharpe")}
    return result
