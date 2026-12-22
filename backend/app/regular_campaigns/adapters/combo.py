"""026 forecast and mandatory comparator gates for a campaign direction."""
from app.rescue_tuner import combo_planner
from app.rescue_tuner.service import RescueTunerService
from . import guards


def daily(points, dates):
    levels = dict(points)
    return {"kind": "daily", "verified": True, "records": [
        {"date": day, "previous_date": prev, "value": levels[day], "verified": True}
        for prev, day in zip(dates, dates[1:]) if prev in levels and day in levels
    ]}


def propose(profile, first, second, os_snapshot, now, *, pool=None, safety=None, selected=()):
    if first["settings"] != second["settings"] or first["train"]["period"] != second["train"]["period"]:
        return None, ["TRAIN_WINDOW_MISMATCH"]
    scope = {"account_id": profile["owner"], "region": profile["region"]}
    period = first["train"]["period"]
    dates = profile["periods"]["train"]

    def record(item, role):
        raw = item["train"]
        return {"alpha_id": item["ref"], "root_id": item.get("root", item["ref"]), "expression": item["expression"],
                "settings": item["settings"], "settings_verified": True, "scope": scope, "role": role,
                "pnl": daily(raw["pnl_points"], dates), "metrics": {
                    **raw["metrics"], "verified": True, "period": period,
                    "capital_convention": profile.get("train_capital_convention") or (
                        "fixture_equal_capital" if profile.get("synthetic") else None)}}

    left, right = record(first, "LEADING"), record(second, "COMPANION")
    forecast = combo_planner.forecast_combo(left, right, scope=scope, period=period, calendar_dates=dates)
    if forecast["status"] != "OK":
        return None, forecast["reasons"]
    if forecast["raw_rho"] > combo_planner.MAX_RAW_RHO or forecast["fitness_delta"] <= 0:
        return None, ["COMPLEMENTARITY_GAIN_OR_CORR"]
    expression, canonical_settings = RescueTunerService._render_combo(
        left, right, forecast, {"fields": list(profile["fields"])}, profile["region"])
    if expression is None or canonical_settings is None:
        return None, ["RENDERING_UNVERIFIED"]
    candidate = {"candidate_id": "combo-preflight", "expression": expression, "settings": first["settings"]}
    preflight = guards.preflight([candidate], profile, pool or {}, safety or {})["combo-preflight"]
    evaluated = dict(preflight, mandatory_evaluated=preflight["status"] == "PASS")
    row = {**forecast, "kind": "CROSS_LINEAGE", "parents": [left, right],
           "lineage_independent": not set(first.get("roots", [left["root_id"]])) & set(second.get("roots", [right["root_id"]])),
           "expression": expression, "settings": first["settings"], "settings_verified": True,
           "rendering_verified": True, "preflight": evaluated}
    decisions = combo_planner.select_cycle([row], scope=scope, calendar_dates=dates, os_snapshot=os_snapshot,
                                           now=now, selected=selected)
    verdict = decisions["candidates"][0]
    if verdict["status"] != "SELECTED":
        return None, verdict["reasons"]
    by_day = {item["current_date"]: item["increment"] for item in forecast["curve"]}
    path_points = [[dates[0], 0.0], *[[date, amount] for date, amount in by_day.items()]]
    return {
        "expression": expression, "settings": first["settings"], "operation": "COMPLEMENTARY_026",
        "parents": [{"ref": parent["alpha_id"], "role": parent["role"]} for parent in (left, right)],
        "forecast": {key: forecast[key] for key in ("fitness_delta", "raw_rho", "predicted_sharpe", "overlap_days")},
        "changes": {"mode": forecast["mode"], "coefficients": forecast["coefficients"],
                    "comparators": verdict["comparators"]},
        "comparator_curve": daily(path_points, dates), "cycle_row": verdict,
    }, []
