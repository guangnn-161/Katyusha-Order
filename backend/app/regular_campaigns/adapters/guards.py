from app.quality_guards.is_ladder import evaluate_is_ladder
from app.quality_guards.service import DEFAULT_POLICY, _evaluate_preflight


def preflight(candidates, profile, pool, safety):
    # Feed only the corpus saved for this pool. Current safety gates are checked
    # separately and never replaced by information learned from other work.
    policy = {**DEFAULT_POLICY, **safety.get("policy", {}), "region": profile["region"]}
    report, _ = _evaluate_preflight(candidates, pool.get("corpus", []),
                                    set(profile["fields"]), policy,
                                    safety.get("blocked_fields", []), safety.get("cores", []))
    return {item["candidate_id"]: item for item in report["results"]}


def ladder(metrics, profile):
    delay = profile["settings"]["delay"]
    return evaluate_is_ladder(
        {**metrics, "delay": delay}, weight_bands=profile.get("weight_bands"),
        sharpe_min={delay: profile["thresholds"]["sharpe"]},
        fitness_min={delay: profile["thresholds"]["fitness"]}, source="029/saved-train",
    )
