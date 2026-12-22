"""Offline daily-PnL forecasts and deterministic combo cycle selection."""

from __future__ import annotations

from datetime import datetime
from math import isfinite, sqrt
from statistics import StatisticsError, mean, stdev

from app.quality_guards import ast_dedup as ast
from app.submission_hub.os_pool import (
    compute_pairwise_daily_corr,
    compute_snapshot_freshness,
    daily_increments_from_series,
)
from app.submission_hub.service import canonical_sha256

from .clinic import final_signal, finite_number, fitness, preflight_eligible


MIN_COMMON_INTERVALS = 250
MAX_RAW_RHO = 0.30
VETO_ABS_RHO = 0.70
MAX_MERGE_TERMS = 4
MAX_MERGES_PER_CYCLE = 10
MAX_LINEAGES_PER_COMPANION = 3
DEFAULT_WEIGHTS = (0.25, 0.50, 1.00)
DEFAULT_SIGNS = (1, -1)
_GRADES = {"GOOD", "EXCELLENT", "SPECTACULAR"}


def daily_intervals(series, calendar_dates, period):
    """Restrict 024 evidence to a frozen trading calendar and explicit period.

    Native daily evidence binds both endpoints via verified_daily_intervals
    or verified records with previous_date. Cumulative levels use 024 diff.
    """
    missing = daily_increments_from_series({})
    if not calendar_dates:
        return {**missing, "reason": "TRADING_CALENDAR_MISSING"}
    if not period or len(period) != 2 or not all(isinstance(day, str) for day in period) or period[0] >= period[1]:
        return {**missing, "reason": "MEASUREMENT_PERIOD_MISSING_OR_INVALID"}
    series = series or {}
    if series.get("status") in {"MISSING", "UNKNOWN"}:
        return {**missing, "status": series["status"], "reason": series.get("reason") or "PNL_UNAVAILABLE"}
    normalized = daily_increments_from_series(series, calendar_dates)
    if normalized["status"] != "OK":
        return normalized
    start, end = period
    calendar = normalized["calendar_dates"]
    if start not in calendar or end not in calendar:
        return {**normalized, "status": "UNKNOWN", "reason": "PERIOD_ENDPOINTS_OUTSIDE_CALENDAR", "increments": {}}
    increments = {pair: value for pair, value in normalized["increments"].items() if start <= pair[0] < pair[1] <= end}
    if normalized["kind"] == "daily":
        verified = {tuple(pair) for pair in series.get("verified_daily_intervals", ())}
        for container in (series, series.get("daily"), series.get("recordset")):
            rows = container.get("records", container.get("points", ())) if isinstance(container, dict) else container
            for row in rows or ():
                if isinstance(row, dict) and row.get("verified") is True:
                    verified.add((row.get("previous_date"), row.get("date")))
        increments = {pair: value for pair, value in increments.items() if pair in verified}
    expected = {pair for pair in zip(calendar, calendar[1:]) if start <= pair[0] < pair[1] <= end}
    return {**normalized, "increments": increments, "window_start": start, "window_end": end,
            "missing_intervals": sorted(expected - increments.keys()),
            "status": "OK" if increments else "UNKNOWN",
            "reason": None if increments else "NO_VERIFIED_DAILY_INTERVALS_IN_PERIOD"}


def daily_sharpe(values):
    if len(values) < 2 or not all(map(isfinite, values)):
        return None
    try:
        spread = stdev(values)
        value = sqrt(252) * (mean(values) / spread) if spread else None
    except (OverflowError, StatisticsError):
        return None
    return value if value is not None and isfinite(value) else None


def _metrics(row, period):
    metrics = row.get("metrics") or {}
    if (metrics.get("verified") is not True or tuple(metrics.get("period") or ()) != tuple(period)
            or not metrics.get("capital_convention")):
        return {}, None
    return {key: finite_number(metrics.get(key)) for key in ("returns", "turnover", "fitness")}, metrics["capital_convention"]


def forecast_combo(parent, companion, *, scope, period, calendar_dates, mode="STANDARDIZED", weight=1.0, sign=1):
    """Forecast one method. Parent and companion carry pnl and period-matched metrics."""
    weight = finite_number(weight)
    if (mode not in {"STANDARDIZED", "WEIGHTED"} or type(sign) is not int or sign not in {-1, 1}
            or weight is None or weight <= 0 or (mode == "STANDARDIZED" and (sign != 1 or weight != 1))):
        raise ValueError("Invalid forecast method, weight or sign")
    result = dict(scope=scope, period=period, mode=mode, weight=weight, sign=sign, estimate_label="Ước tính",
                  assumptions=["252_TRADING_DAYS", "SAMPLE_STANDARD_DEVIATION", "ORDER_NETTING_UNMEASURED"],
                  raw_rho=None, signed_rho=None, parent_sharpe=None, signed_companion_sharpe=None,
                  theoretical_sharpe=None, curve_sharpe=None, predicted_sharpe=None, returns=None,
                  turnover=None, fitness=None, fitness_delta=None, turnover_reduction=None, coefficients=None,
                  curve=[], overlap_days=0, coverage={}, target_met=None, reasons=[], brain_calls=0)
    if not scope or any(row.get("scope", scope) != scope for row in (parent, companion)):
        return {**result, "status": "MISSING", "reasons": ["SAME_SCOPE_PNL_REQUIRED"]}
    left, right = (daily_intervals(row.get("pnl"), calendar_dates, period) for row in (parent, companion))
    correlation = compute_pairwise_daily_corr(left, right, min_pairs=MIN_COMMON_INTERVALS)
    pairs = sorted(left["increments"].keys() & right["increments"].keys())
    result.update(overlap_days=correlation["overlap_days"], coverage={
        "minimum": MIN_COMMON_INTERVALS, "parent_intervals": len(left["increments"]),
        "companion_intervals": len(right["increments"]), "parent_gaps": left.get("missing_intervals", []),
        "companion_gaps": right.get("missing_intervals", []),
        "observed_period": [pairs[0][0], pairs[-1][1]] if pairs else None,
    })
    if correlation["status"] != "OK":
        return {**result, "status": correlation["status"], "reasons": [correlation["reason"]]}
    x, y = ([item["increments"][pair] for pair in pairs] for item in (left, right))
    raw_rho = correlation["value"]
    signed_rho = sign * raw_rho
    sx, sy = daily_sharpe(x), daily_sharpe([sign * value for value in y])
    denominator = sqrt(2 + 2 * signed_rho)
    theoretical = (sx + sy) / denominator if denominator and sx is not None and sy is not None else None
    theoretical = finite_number(theoretical)
    result.update(raw_rho=raw_rho, signed_rho=signed_rho, parent_sharpe=sx,
                  signed_companion_sharpe=sy, theoretical_sharpe=theoretical)
    if theoretical is None:
        result["reasons"].append("THEORETICAL_SHARPE_UNDEFINED")
    try:
        if mode == "STANDARDIZED":
            x_sd, y_sd = stdev(x), stdev(y)
            a, b = 1 / x_sd, 1 / y_sd
            x_mean, y_mean = mean(x), mean(y)
            curve = [(u - x_mean) / x_sd + (v - y_mean) / y_sd for u, v in zip(x, y)]
        else:
            a, b = 1.0, sign * weight
            curve = [u + b * v for u, v in zip(x, y)]
    except (OverflowError, StatisticsError, ZeroDivisionError):
        return {**result, "status": "UNKNOWN", "reasons": [*result["reasons"], "UNDEFINED_DAILY_CURVE"]}
    if not all(map(isfinite, (a, b, *curve))):
        return {**result, "status": "UNKNOWN", "reasons": [*result["reasons"], "NONFINITE_DAILY_CURVE"]}
    curve_sharpe = daily_sharpe(curve)
    predicted = theoretical if mode == "STANDARDIZED" else curve_sharpe
    result.update(coefficients=[a, b], curve_sharpe=curve_sharpe, predicted_sharpe=predicted,
                  curve=[dict(previous_date=p, current_date=c, increment=v) for (p, c), v in zip(pairs, curve)])
    if curve_sharpe is None:
        result["reasons"].append("CURVE_SHARPE_UNDEFINED")
    base, base_capital = _metrics(parent, period)
    other, other_capital = _metrics(companion, period)
    if base_capital is None or base_capital != other_capital or any(
        metrics.get("returns") is None or metrics.get("turnover") is None or metrics["turnover"] < 0
        for metrics in (base, other)
    ):
        result["reasons"].append("COMPARABLE_RETURNS_AND_TURNOVER_REQUIRED")
    else:
        scale = max(abs(a), abs(b))
        aa, bb = a / scale, b / scale
        capital = abs(aa) + abs(bb)
        returns = finite_number((aa / capital) * base["returns"] + (bb / capital) * other["returns"])
        turnover = finite_number((abs(aa) / capital) * base["turnover"] + (abs(bb) / capital) * other["turnover"])
        estimate = fitness(predicted, returns, turnover)
        delta = finite_number(estimate - base["fitness"]) if estimate is not None and base["fitness"] is not None else None
        result.update(returns=returns, turnover=turnover, fitness=estimate, fitness_delta=delta,
                      target_met=estimate >= 2.0 if estimate is not None else None,
                      turnover_reduction=base["turnover"] - turnover if turnover is not None else None)
        if estimate is None:
            result["reasons"].append("PREDICTED_FITNESS_UNDEFINED")
        if delta is None:
            result["reasons"].append("FITNESS_DELTA_UNDEFINED")
    return {**result, "status": "UNKNOWN" if result["reasons"] else "OK"}


def count_additive_terms(expression):
    signal = final_signal(ast.parse_fastexpr(expression).root)
    if signal is None:
        raise ValueError("FINAL_SIGNAL_MISSING")
    pending = [signal]
    count = 0
    while pending:
        node = pending.pop()
        if node.kind == "binary" and node.value in {"+", "-"}:
            pending.extend(node.children)
        else:
            count += 1
    return count


def _peak_key(row):
    return -row["fitness"], -row["sharpe"], row["alpha_id"]


def rank_lineage_peaks(lineages):
    """Return the best qualified peak for each complete, verified lineage."""
    result = []
    for lineage in sorted(lineages, key=lambda item: item.get("root_id") or ""):
        root = lineage.get("root_id")
        reasons = []
        ranked = []
        if not root or lineage.get("verified") is not True or lineage.get("complete") is not True:
            reasons.append("LINEAGE_MEMBERSHIP_UNVERIFIED")
        for row in lineage.get("members", ()):
            if row.get("grade_verified") is not True or row.get("grade") is None:
                reasons.append("GRADE_UNVERIFIED")
                continue
            if row["grade"] not in _GRADES:
                continue
            fitness_value, sharpe = map(finite_number, (row.get("fitness"), row.get("sharpe")))
            if None in (fitness_value, sharpe) or row.get("metrics_verified") is not True or not row.get("alpha_id"):
                reasons.append("PEAK_RANK_EVIDENCE_MISSING")
                continue
            ranked.append({**row, "fitness": fitness_value, "sharpe": sharpe, "root_id": root})
        if not ranked:
            reasons.append("NO_QUALIFIED_PEAK")
        if len({row["alpha_id"] for row in ranked}) != len(ranked):
            reasons.append("CONFLICTING_OR_DUPLICATE_PEAK_EVIDENCE")
        result.append({**lineage, "peak": min(ranked, key=_peak_key) if not reasons else None,
                       "reasons": sorted(set(reasons))})
    return result


def cross_lineage_pair(lineages):
    if len(lineages) != 2:
        raise ValueError("Exactly two lineages are required")
    roots = rank_lineage_peaks(lineages)
    reasons = [reason for root in roots for reason in root["reasons"]]
    if any(root.get("ancestry_verified") is not True or root.get("ancestor_ids") is None for root in roots):
        reasons.append("LINEAGE_INDEPENDENCE_UNVERIFIED")
    elif ({roots[0]["root_id"], *roots[0]["ancestor_ids"]} & {roots[1]["root_id"], *roots[1]["ancestor_ids"]}):
        reasons.append("LINEAGES_SHARE_ANCESTRY")
    peaks = sorted((root["peak"] for root in roots if root["peak"] is not None), key=_peak_key)
    counts = []
    for peak in peaks:
        try:
            counts.append(count_additive_terms(peak.get("expression", "")))
        except (TypeError, ValueError):
            counts.append(None)
            reasons.append("PEAK_EXPRESSION_INVALID")
    return dict(parents=peaks, lineages=[peak["root_id"] for peak in peaks], term_counts=counts,
                lineage_independent=not reasons, reasons=sorted(set(reasons)))


def _os_comparators(snapshot, scope, now):
    if snapshot is None:
        return "MISSING", [], "OS_POOL_MISSING"
    if (not scope or snapshot.get("account_id") != scope.get("account_id")
            or snapshot.get("region") != scope.get("region")):
        return "MISSING", [], "OS_POOL_SCOPE_UNVERIFIED"
    try:
        as_of = snapshot["as_of"]
        as_of = datetime.fromisoformat(as_of) if isinstance(as_of, str) else as_of
        if not isinstance(now, datetime) or not isinstance(as_of, datetime):
            raise ValueError("Explicit snapshot and decision timestamps required")
        freshness = compute_snapshot_freshness(as_of, snapshot["ttl_hours"], now)
    except (KeyError, TypeError, ValueError, OverflowError):
        return "MISSING", [], "OS_POOL_TTL_UNVERIFIED"
    if freshness["expired"]:
        return "EXPIRED", [], "OS_POOL_EXPIRED"
    if freshness["age_seconds"] < 0:
        return "MISSING", [], "OS_POOL_AS_OF_IN_FUTURE"
    members = snapshot.get("alphas_json")
    complete = snapshot.get("status") == "COMPLETE" and snapshot.get("coverage_json", {}).get("pagination_complete") is True
    if not isinstance(members, list):
        return "PARTIAL", [], "OS_POOL_MEMBERSHIP_UNVERIFIED"
    rows = []
    seen = set()
    pnl = snapshot.get("pnl_json") or {}
    for member in members:
        alpha_id = member.get("alpha_id")
        if (not alpha_id or alpha_id in seen or member.get("stage") != "OS"
                or member.get("account_id") != scope["account_id"] or member.get("region") != scope["region"]):
            complete = False
            continue
        seen.add(alpha_id)
        rows.append({"id": alpha_id, "source": member.get("source", snapshot.get("source")), "pnl": pnl.get(alpha_id)})
    if not complete:
        return "PARTIAL", rows, "OS_POOL_INCOMPLETE"
    return "COMPLETE" if rows else "VERIFIED_EMPTY", rows, None


def _curve_intervals(row, period):
    curve = row.get("curve") or ()
    increments = {}
    if period:
        for point in curve:
            start, end = point["previous_date"], point["current_date"]
            if period[0] <= start < end <= period[1]:
                value = finite_number(point["increment"])
                if value is None:
                    return dict(increments={}, status="UNKNOWN", reason="INVALID_DERIVED_CURVE")
                increments[start, end] = value
    return dict(increments=increments, status="OK" if increments else "MISSING",
                reason=None if increments else "DERIVED_CURVE_MISSING")


def _compare(candidate, members, kind, calendar_dates, period, scope):
    results = []
    for row in sorted(members, key=lambda item: item["id"]):
        if row.get("scope", scope) != scope:
            series = {"status": "MISSING", "reason": "COMPARATOR_SCOPE_UNVERIFIED", "increments": {}}
        elif kind == "CYCLE_CHILD":
            series = _curve_intervals(row, period)
        else:
            series = daily_intervals(row.get("pnl"), calendar_dates, period)
        result = compute_pairwise_daily_corr(candidate, series, min_pairs=MIN_COMMON_INTERVALS)
        rho = result["value"]
        overlap = sorted(candidate["increments"].keys() & series["increments"].keys())
        status = result["status"] if rho is None else "VETO" if abs(rho) >= VETO_ABS_RHO else "CLEAR"
        results.append(dict(kind=kind, id=row["id"], source=row.get("source", kind), status=status,
                            rho=rho, abs_rho=result["abs_value"], overlap_days=result["overlap_days"],
                            period=[overlap[0][0], overlap[-1][1]] if overlap else None,
                            threshold=VETO_ABS_RHO, comparator=">=", minimum_overlap=MIN_COMMON_INTERVALS,
                            reason="CORRELATION_VETO" if status == "VETO" else result["reason"]))
    return results


def _candidate_order(row):
    predicted = finite_number(row.get("fitness"))
    sharpe = finite_number(row.get("predicted_sharpe"))
    return (-(predicted if predicted is not None else float("-inf")),
            -(sharpe if sharpe is not None else float("-inf")),
            tuple(sorted(parent["alpha_id"] for parent in row["parents"])),
            row["mode"], row["weight"], row["sign"])


def select_cycle(candidates, *, scope, calendar_dates, os_snapshot, now, selected=(), other_lineage_peaks=None,
                 max_lineages=MAX_LINEAGES_PER_COMPANION, max_children=MAX_MERGES_PER_CYCLE,
                 max_parent_rho=MAX_RAW_RHO):
    """Select against frozen OS evidence and the caller's current cycle revision.

    Supply all eligible other-lineage peaks for complementary plans. An empty
    list certifies an empty set, while None leaves coverage unknown.
    """
    if any(type(cap) is not int or cap < 0 for cap in (max_lineages, max_children)):
        raise ValueError("Cycle caps must be nonnegative integers")
    os_status, os_rows, os_reason = _os_comparators(os_snapshot, scope, now)
    children = list(selected)
    selected_ids = {row["id"] for row in children}
    rows = []
    for rank, row in enumerate(sorted(candidates, key=_candidate_order), 1):
        parents, kind, period = row["parents"], row["kind"], row.get("period")
        if len(parents) != 2 or kind not in {"COMPLEMENTARY", "CROSS_LINEAGE"}:
            raise ValueError("Invalid combo candidate")
        parent, companion = parents
        root = parent.get("root_id")
        companion_id = companion["alpha_id"]
        candidate_id = row.get("id") or canonical_sha256((scope, period, kind, parent["alpha_id"], companion_id,
                                                          row["mode"], row["weight"], row["sign"]))
        candidate = _curve_intervals(row, period)
        comparators = _compare(candidate, os_rows, "OS", calendar_dates, period, scope)
        comparators.extend(_compare(candidate, children, "CYCLE_CHILD", calendar_dates, period, scope))
        if kind == "COMPLEMENTARY" and other_lineage_peaks is not None:
            peaks = [{**peak, "id": peak["alpha_id"]} for peak in other_lineage_peaks if peak.get("root_id") != root]
            comparators.extend(_compare(candidate, peaks, "OTHER_LINEAGE", calendar_dates, period, scope))
        reasons = [os_reason] if os_reason else []
        if kind == "COMPLEMENTARY" and (other_lineage_peaks is None or not root):
            reasons.append("OTHER_LINEAGE_COVERAGE_UNVERIFIED")
        veto = any(item["status"] == "VETO" for item in comparators)
        if veto:
            reasons.append("CORRELATION_VETO")
        if any(item["status"] in {"MISSING", "UNKNOWN"} for item in comparators):
            reasons.append("MANDATORY_COMPARATOR_UNDEFINED")
        targets = {child.get("target_root") for child in children if child.get("kind") == "COMPLEMENTARY"
                   and child.get("companion_id") == companion_id}
        if kind == "COMPLEMENTARY" and root not in targets and len(targets) >= max_lineages:
            reasons.append("COMPANION_LINEAGE_CAP")
        try:
            terms = [count_additive_terms(item.get("expression", "")) for item in parents]
        except (TypeError, ValueError):
            terms = []
            reasons.append("ADDITIVE_TERMS_UNVERIFIED")
        if sum(terms) > MAX_MERGE_TERMS:
            reasons.append("MERGE_TERM_CAP")
        if len(children) >= max_children:
            reasons.append("CYCLE_CHILD_CAP")
        if candidate_id in selected_ids:
            reasons.append("ALREADY_SELECTED")
        if kind == "CROSS_LINEAGE" and row.get("lineage_independent") is not True:
            reasons.append("LINEAGE_INDEPENDENCE_UNVERIFIED")
        if kind == "COMPLEMENTARY":
            rho, delta = map(finite_number, (row.get("raw_rho"), row.get("fitness_delta")))
            if rho is None or rho > max_parent_rho:
                reasons.append("COMPLEMENTARITY_RHO_INELIGIBLE")
            if delta is None or delta <= 0:
                reasons.append("STRICT_FITNESS_GAIN_REQUIRED")
        if (row.get("scope") != scope or row.get("status") != "OK" or candidate["status"] != "OK"
                or any(finite_number(row.get(key)) is None for key in ("fitness", "predicted_sharpe", "turnover", "returns"))):
            reasons.append("FORECAST_EVIDENCE_INCOMPLETE")
        try:
            root_node = ast.parse_fastexpr(row.get("expression", "")).root
            if final_signal(root_node) is None or any(node.signature_error for node in ast.walk(root_node)):
                raise ValueError("INVALID_FASTEXPR")
        except (TypeError, ValueError):
            reasons.append("CONCRETE_FASTEXPR_REQUIRED")
        if (row.get("settings_verified") is not True or not row.get("settings")
                or row["settings"].get("region") != scope.get("region") or row.get("rendering_verified") is not True):
            reasons.append("VERIFIED_SETTINGS_AND_RENDERING_REQUIRED")
        if not preflight_eligible(row.get("preflight")):
            reasons.append("PREFLIGHT_INELIGIBLE_OR_MISSING")
        fitness_value = finite_number(row.get("fitness"))
        target = fitness_value >= 2.0 if fitness_value is not None else None
        status = "SELECTED" if not reasons else "VETOED" if veto else "BLOCKED"
        decision = {**row, "id": candidate_id, "selection_rank": rank, "comparators": comparators,
                    "term_counts": terms, "target_root": root, "companion_id": companion_id, "target_met": target,
                    "target_grade": "EXCELLENT" if target else None, "status": status,
                    "reasons": [*row.get("reasons", ()), *reasons]}
        rows.append(decision)
        if status == "SELECTED":
            children.append(decision)
            selected_ids.add(candidate_id)
    return dict(candidates=rows, os_status=os_status, os_reason=os_reason,
                selected_child_ids=[child["id"] for child in children], selected_count=len(children), brain_calls=0)
