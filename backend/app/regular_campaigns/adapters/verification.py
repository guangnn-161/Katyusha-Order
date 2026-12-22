from app.rescue_tuner import robustness
from app.submission_hub.staging import evaluate_staging_admission


def plan(candidate, profile, calendar, *, budget):
    bounds = (calendar[0], calendar[-1])
    scope = {"account_id": profile["owner"], "region": profile["region"]}
    domains = profile.get("domains", {})
    initial = robustness.generate_variants(candidate["expression"], candidate["settings"],
                                           scope=scope, domains=domains, holdout_period=bounds, send_cap=budget)
    reasons = {p["id"]: profile.get("rationales", {}).get(p["id"], "") for p in initial["parameters"]}
    return robustness.generate_variants(
        candidate["expression"], candidate["settings"], scope=scope, domains=domains,
        holdout_period=bounds, send_cap=budget, rationales=reasons,
        rationale_fingerprint=initial["fingerprint"],
    )


def evaluate(plan, baseline, variants, *, calendar, years, seed):
    return robustness.judge(plan, baseline, variants, calendar_dates=calendar, complete_years=years, seed=seed)


def staging(account, region, native, robustness_result, active):
    if robustness_result.get("verdict") != "PASS":
        return {"status": "BLOCKED", "reasons": ["ROBUSTNESS_" + robustness_result.get("verdict", "INCOMPLETE")]}
    if native["verdict"] != "PASS" or not native.get("alpha_id"):
        return {"status": "BLOCKED", "reasons": ["NATIVE_CHECK_UNVERIFIED"]}
    classification = {
        "alpha_id": native["alpha_id"], "account_id": account, "region": region,
        "native_checks": native["checks"], "track_results": {"REGULAR": {"eligible": True}},
        "ac10_submit_locked": native.get("ac10_submit_locked", True),
    }
    result = evaluate_staging_admission(classification, "REGULAR", active, account_id=account)
    return {
        "status": "ELIGIBLE" if result.get("admitted") else "BLOCKED",
        "reasons": [blocker["code"] for blocker in result.get("blockers", [])],
    }
