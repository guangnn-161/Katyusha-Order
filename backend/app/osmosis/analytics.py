"""Date-aligned Osmosis PnL and evaluation of sealed portfolios."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from copy import deepcopy
from datetime import date, datetime, timezone
from fractions import Fraction
from math import floor, isfinite, sqrt

import numpy as np


_DIMENSIONS = ("dataset", "dataset_tags", "neutralization", "family", "primary_field", "type")
_BUCKETS = ("<500", "500-1k", "1-2k", "2-5k", "5-10k", "10-20k", ">20k")
_SOURCES = ("platform", "pnl", "code_signature", "missing")


def _date_key(value) -> str:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(timezone.utc)
    return stamp.date().isoformat()


def _pnl_records(entry):
    """Resolve daily pairs or BRAIN recordsets with named columns."""
    kind = entry.get("kind", entry.get("type", entry.get("series_type")))
    if "daily" in entry:
        kind, payload = "daily", entry["daily"]
    elif "cumulative" in entry:
        kind, payload = "cumulative", entry["cumulative"]
    else:
        payload = entry.get("recordset", entry)

    if isinstance(payload, Mapping):
        if "dates" in payload and "values" in payload:
            return kind or "daily", zip(payload["dates"], payload["values"], strict=True)
        rows = payload.get("records", ())
        properties = payload.get("schema", {}).get("properties", ())
        columns = [item["name"].lower() for item in properties]
        if kind is None:
            explicit_daily = "dailypnl" in columns or "daily_pnl" in columns
            kind = "cumulative" if "records" in payload and not explicit_daily else "daily"
        if columns:
            date_column = columns.index("date")
            value_column = next(
                columns.index(name) for name in ("cumulativepnl", "dailypnl", "daily_pnl", "pnl", "value")
                if name in columns
            )
            rows = (
                (row[date_column], row[value_column]) if not isinstance(row, Mapping) else row
                for row in rows
            )
        return kind, rows
    return kind or "daily", payload


def _pnl_metadata(entry):
    yield entry
    for key in ("metadata", "manifest", "daily", "cumulative", "recordset"):
        value = entry.get(key)
        if isinstance(value, Mapping):
            yield value


def _row_value(row):
    if isinstance(row, Mapping):
        value = next(
            (row[key] for key in ("value", "pnl", "dailyPnl", "cumulativePnl", "daily_pnl") if key in row),
            None,
        )
        return row["date"], None if row.get("missing") is True or row.get("verified") is False else value
    day, value = row
    return day, value


def normalize_pnl_series(pnl_entry: dict, window_start: str | None, window_end: str | None) -> dict:
    """Return finite observed daily values and date-level normalization evidence.

    A cumulative difference may use a predecessor before the window. Without a
    verified trading calendar, only adjacent UTC calendar dates prove adjacency.
    """
    start = _date_key(window_start) if window_start is not None else date.min.isoformat()
    end = _date_key(window_end) if window_end is not None else date.max.isoformat()
    if start > end:
        raise ValueError("PnL window start must be on or before its end")
    values, rejected = {}, {}
    conflicts, missing, calendar = set(), set(), set()
    reasons = set()
    kind = "daily"
    try:
        kind, rows = _pnl_records(pnl_entry)
        if kind not in ("daily", "cumulative"):
            raise ValueError("Unknown PnL series kind")
        for metadata in _pnl_metadata(pnl_entry):
            trading_dates = metadata.get("verified_trading_dates")
            if trading_dates is None and metadata.get("calendar_verified") is not False:
                trading_dates = metadata.get("trading_dates")
            calendar.update(_date_key(day) for day in trading_dates or ())
            for key in ("missing_dates", "missing_trading_dates", "missing_date_markers"):
                missing.update(_date_key(day) for day in metadata.get(key) or ())
        for row in rows:
            try:
                raw_day, raw_value = _row_value(row)
                day = _date_key(raw_day)
            except (KeyError, TypeError, ValueError):
                reasons.add("INVALID_PNL_RECORD")
                continue
            if day > end or (kind == "daily" and day < start):
                continue
            if isinstance(row, Mapping) and (row.get("missing") is True or row.get("verified") is False):
                missing.add(day)
            try:
                value = float(raw_value)
            except (OverflowError, TypeError, ValueError):
                value = float("nan")
            if not isfinite(value):
                rejected[day] = "MISSING_PNL" if raw_value is None else "NON_FINITE_PNL"
                continue
            if day in values and values[day] != value:
                conflicts.add(day)
            values[day] = value
    except (IndexError, KeyError, StopIteration, TypeError, ValueError):
        reasons.add("INVALID_PNL_SERIES")

    dropped = {day: reason for day, reason in rejected.items() if day not in values}
    dropped.update(dict.fromkeys(missing, "MISSING_PNL"))
    dropped.update(dict.fromkeys(conflicts, "CONFLICTING_DUPLICATE"))
    if any(start <= day <= end for day in conflicts):
        reasons.add("CONFLICTING_DUPLICATE")
    for day in dropped:
        values.pop(day, None)

    if kind == "cumulative":
        previous = None
        sorted_calendar = sorted(calendar | dropped.keys())
        positions = {day: index for index, day in enumerate(sorted_calendar)}
        daily = {}
        for day, value in sorted(values.items()):
            if day >= start:
                if previous is None:
                    dropped[day] = "NO_CUMULATIVE_PREDECESSOR"
                else:
                    previous_day, previous_value = previous
                    if calendar:
                        adjacent = (
                            previous_day in calendar and day in calendar
                            and positions[day] == positions[previous_day] + 1
                        )
                    else:
                        adjacent = (date.fromisoformat(day) - date.fromisoformat(previous_day)).days == 1
                    if not adjacent:
                        dropped[day] = "UNVERIFIED_TRADING_GAP"
                    elif isfinite(value - previous_value):
                        daily[day] = value - previous_value
                    else:
                        dropped[day] = "NON_FINITE_PNL"
            previous = day, value
        values = daily

    dates = sorted(day for day in values if start <= day <= end)
    if not dates:
        reasons.add("NO_OBSERVED_PNL")
    return {
        "kind": kind,
        "dates": dates,
        "values": [values[day] for day in dates],
        "valid": not reasons,
        "reasons": sorted(reasons),
        "dropped_dates": {day: dropped[day] for day in sorted(dropped) if start <= day <= end},
    }


def _native_points(scope_state):
    points = {}
    for alpha_id, row in scope_state.items():
        if not isinstance(row, Mapping):
            points[alpha_id] = row
        elif "osmosis_points" in row and row.get("points_present") is not False:
            points[alpha_id] = row["osmosis_points"]
    return points


def _options(config):
    return {**config.get("parameters", {}), **config}


def _passes_hard_gates(entry):
    eligible = entry.get("compensated_eligible", entry.get("eligible")) is True
    return eligible and entry.get("writable", True) is True and entry.get("hard_gate_pass", True) is True


def build_pnl_manifest(scope_state: dict, eligibility_by_id: dict, pnl_json: dict, as_of: str, config: dict) -> dict:
    """Lock cohort and dates. Keep Test values outside the manifest and Train data."""
    options = _options(config)
    end = _date_key(options.get("window_end") or as_of)
    as_of = _date_key(as_of)
    if end > as_of:
        raise ValueError("PnL window cannot extend after as_of")
    end_date = date.fromisoformat(end)
    start = options.get("window_start")
    if start is None:
        year = end_date.year - options.get("window_years", 2)
        try:
            start = end_date.replace(year=year)
        except ValueError:
            if end_date.month != 2 or end_date.day != 29:
                raise
            start = end_date.replace(year=year, day=28)
    start = _date_key(start)
    if start > end:
        raise ValueError("PnL window start must be on or before its end")

    held = {
        alpha_id for alpha_id, row in scope_state.items()
        if ((row.get("osmosis_points") if isinstance(row, Mapping) else row) or 0) > 0
    }
    eligible = {
        alpha_id for alpha_id in scope_state
        if _passes_hard_gates(eligibility_by_id.get(alpha_id, {}))
    }
    normalized = {
        alpha_id: normalize_pnl_series(pnl_json.get(alpha_id) or {}, start, end)
        for alpha_id in sorted(eligible | held)
    }
    observed = set().union(*(set(series["dates"]) for series in normalized.values()))
    coverage_by_id, pnl_by_id = {}, {}
    qualified, missing_baseline = set(), []
    for alpha_id, series in normalized.items():
        days = series["dates"]
        count = len(days)
        coverage = count / len(observed) if observed else 0.0
        reasons = list(series["reasons"])
        if count < options.get("min_obs_per_alpha", 100):
            reasons.append("INSUFFICIENT_OBSERVATIONS")
        if coverage < options.get("min_coverage", 0.85):
            reasons.append("INSUFFICIENT_COVERAGE")
        coverage_by_id[alpha_id] = {
            "obs_count": count, "coverage": coverage, "valid": series["valid"],
            "first_date": days[0] if days else None, "last_date": days[-1] if days else None,
            "observed_dates": days, "missing_dates": sorted(observed.difference(days)),
            "dropped_dates": series["dropped_dates"], "reasons": reasons,
        }
        if reasons:
            if alpha_id in held:
                missing_baseline.append(alpha_id)
        elif alpha_id in eligible:
            qualified.add(alpha_id)
        pnl_by_id[alpha_id] = dict(zip(days, series["values"], strict=True))

    cohort_ids = sorted(qualified | held)
    common = set(observed) if cohort_ids else set()
    for alpha_id in cohort_ids:
        common.intersection_update(pnl_by_id[alpha_id])
    common_dates = sorted(common)
    n_train = (3 * len(common_dates)) // 4
    train_dates, test_dates = common_dates[:n_train], common_dates[n_train:]
    min_common = options.get("min_common_dates", 120)
    blockers = []
    if missing_baseline:
        blockers.append({
            "code": "MISSING_BASELINE_PNL", "alpha_ids": missing_baseline,
            "coverage_by_id": {alpha_id: coverage_by_id[alpha_id] for alpha_id in missing_baseline},
        })
    if len(common_dates) < min_common:
        blockers.append({
            "code": "INSUFFICIENT_COMMON_DATES", "alpha_ids": cohort_ids,
            "actual": len(common_dates), "minimum": min_common,
        })
    manifest = {
        "as_of": as_of, "window_start": start, "window_end": end,
        "cohort_ids": cohort_ids, "eligible_ids": sorted(qualified), "baseline_ids": sorted(held),
        "observed_dates": sorted(observed), "coverage_by_id": coverage_by_id,
        "common_dates": common_dates, "train_dates": train_dates, "test_dates": test_dates,
        "n_train": n_train, "n_test": len(test_dates),
        "train_end_date": train_dates[-1] if train_dates else None,
        "blockers": blockers,
    }
    result = {"manifest": manifest}
    for period, dates in (("train", train_dates), ("test", test_dates)):
        by_id = {alpha_id: [pnl_by_id[alpha_id][day] for day in dates] for alpha_id in cohort_ids}
        result[f"{period}_pnl_by_id"] = by_id
        result[f"{period}_pnl_matrix"] = np.asarray(list(by_id.values()), dtype=float).reshape(
            len(cohort_ids), len(dates)
        ).T
    return result


def compute_sharpe(daily_returns: np.ndarray) -> tuple[float | None, str | None]:
    if len(daily_returns) < 2:
        return None, "INSUFFICIENT_OBSERVATIONS"
    with np.errstate(invalid="ignore", over="ignore"):
        std = float(np.std(daily_returns, ddof=1))
        if not isfinite(std) or std <= 1e-12:
            return None, "ZERO_VOLATILITY"
        sharpe = sqrt(252) * (float(np.mean(daily_returns)) / std)
    return (sharpe, None) if isfinite(sharpe) else (None, "NON_FINITE_SHARPE")


def portfolio_daily_series(
    points_by_id: dict[str, int | float | None], cohort_ids: list[str], pnl_matrix: np.ndarray,
) -> np.ndarray | None:
    weights = np.array([points_by_id.get(alpha_id) or 0.0 for alpha_id in cohort_ids], dtype=float)
    total = float(weights.sum())
    if total <= 0 or not isfinite(total):
        return None
    return pnl_matrix @ (weights / total)


def paired_block_bootstrap_sharpe_diff(
    proposed_series: np.ndarray, baseline_series: np.ndarray, *,
    block_size: int = 5, n_resamples: int = 1000, seed: int = 23,
) -> dict:
    proposed, baseline = np.asarray(proposed_series), np.asarray(baseline_series)
    if proposed.ndim != 1 or proposed.shape != baseline.shape:
        raise ValueError("Bootstrap requires two one-dimensional series on the same dates")
    if block_size < 1 or n_resamples < 1:
        raise ValueError("Bootstrap block size and resample count must be positive")

    proposed_sr, _ = compute_sharpe(proposed)
    baseline_sr, _ = compute_sharpe(baseline)
    observed = proposed_sr - baseline_sr if proposed_sr is not None and baseline_sr is not None else None
    result = dict(
        observed_diff=observed, ci_95_low=None, ci_95_high=None, ci_contains_zero=None,
        positive_diff_rate=None, finite_resamples=0, dropped_resamples=0,
        total_resamples=n_resamples, seed=seed, block_size=block_size, reason=None,
    )
    n_test = len(proposed)
    if n_test < block_size:
        return {**result, "reason": "INSUFFICIENT_TEST_DAYS_FOR_BOOTSTRAP"}

    rng = np.random.Generator(np.random.PCG64(seed))
    offsets = np.arange(block_size)
    n_blocks = (n_test + block_size - 1) // block_size
    deltas = []
    for _ in range(n_resamples):
        starts = rng.integers(n_test, size=n_blocks)
        indices = ((starts[:, None] + offsets) % n_test).ravel()[:n_test]
        left, _ = compute_sharpe(proposed[indices])
        right, _ = compute_sharpe(baseline[indices])
        if left is not None and right is not None and isfinite(left - right):
            deltas.append(left - right)
    result.update(finite_resamples=len(deltas), dropped_resamples=n_resamples - len(deltas))
    if observed is None:
        result["reason"] = "UNDEFINED_OBSERVED_SHARPE_DIFF"
    elif len(deltas) < 2:
        result["reason"] = "INSUFFICIENT_FINITE_RESAMPLES"
    else:
        low, high = map(float, np.percentile(deltas, (2.5, 97.5), method="linear"))
        result.update(
            ci_95_low=low, ci_95_high=high, ci_contains_zero=low <= 0 <= high,
            positive_diff_rate=sum(delta > 0 for delta in deltas) / len(deltas),
        )
    return result


def _memberships(alpha_id, scope_state, eligibility_by_id):
    state = scope_state.get(alpha_id)
    state = state if isinstance(state, Mapping) else {}
    entry = eligibility_by_id.get(alpha_id, {})
    groups = entry.get("groups")
    groups = groups if isinstance(groups, Mapping) else entry
    for dimension in _DIMENSIONS[:-1]:
        raw = groups.get(dimension, state.get(dimension))
        labels = (raw,) if isinstance(raw, str) else raw or ()
        yield dimension, {label.strip() for label in labels if isinstance(label, str) and label.strip()}
    kind = state.get("type") or state.get("alpha_type") or entry.get("type") or entry.get("alpha_type")
    yield "type", {(kind or "REGULAR").upper()}


def _bucket(points):
    for index, limit in enumerate((500, 1000, 2000, 5000, 10000)):
        if points < limit:
            return _BUCKETS[index]
    return "10-20k" if points <= 20000 else ">20k"


def compute_concentration_and_buckets(
    points_by_id: dict[str, int | None], before_points_by_id: dict[str, int | None],
    scope_state: dict, eligibility_by_id: dict,
) -> dict:
    total = sum(points or 0 for points in points_by_id.values())
    hhi = sum(((points or 0) / total) ** 2 for points in points_by_id.values()) if total else None
    buckets = dict.fromkeys(_BUCKETS, 0)
    groups = {dimension: {} for dimension in _DIMENSIONS}
    scope_ids = scope_state.keys() | before_points_by_id.keys() | points_by_id.keys()
    for alpha_id in sorted(scope_ids):
        points = points_by_id.get(alpha_id) or 0
        if points > 0:
            buckets[_bucket(points)] += 1
        for dimension, labels in _memberships(alpha_id, scope_state, eligibility_by_id):
            for label in sorted(labels or {"UNKNOWN"}):
                groups[dimension][label] = groups[dimension].get(label, 0) + points
    return {
        "total_points": total, "hhi": hhi, "effective_n": 1 / hhi if hhi else None,
        "groups": {
            dimension: {
                label: {"points": points, "share": points / total if total else None}
                for label, points in labels.items()
            }
            for dimension, labels in groups.items()
        },
        "buckets": buckets,
        "zero_count": sum(points == 0 for points in points_by_id.values()),
        "null_count": sum(points is None for points in points_by_id.values()),
        "missing_count": len(scope_ids.difference(points_by_id)),
        "one_way_points_moved": sum(
            max(0, (points or 0) - (before_points_by_id.get(alpha_id) or 0))
            for alpha_id, points in points_by_id.items()
        ),
    }


def fit_sensitivity_grid(
    method, cohort_ids, selected_ids, fixed_ids, scope_state, eligibility_by_id,
    train_pnl_matrix, quality_by_id, pair_correlations, clusters, policy, effective_rules, base_config, *,
    steps=(0.10, 0.25, 0.50), shrinkages=(0.0, 0.25, 0.50),
) -> list[dict]:
    """Fit and record every variant using only the locked Train inputs."""
    from .optimizers import compute_allocation_plan

    before = _native_points(scope_state)
    cells = []
    for step in steps:
        for shrinkage in shrinkages:
            plan = compute_allocation_plan(
                method, cohort_ids, selected_ids, fixed_ids, scope_state, eligibility_by_id,
                train_pnl_matrix, quality_by_id, pair_correlations, clusters, policy,
                effective_rules, {**base_config, "step": step, "shrinkage": shrinkage},
            )
            target = plan["target_state_json"]
            concentration = (
                compute_concentration_and_buckets(target, before, scope_state, eligibility_by_id)
                if target is not None else {}
            )
            cells.append({
                "step": step, "shrinkage": shrinkage, "feasibility": plan["feasibility"],
                "target_state_json": deepcopy(target), "diagnostics": deepcopy(plan["diagnostics"]),
                **{key: concentration.get(key) for key in ("one_way_points_moved", "hhi", "effective_n")},
            })
    return cells


def _cap_violations(weights, budget, rules, options, scope_state, eligibility_by_id):
    violations = []
    memberships = {
        alpha_id: dict(_memberships(alpha_id, scope_state, eligibility_by_id)) for alpha_id in weights
    }

    def check(code, member_ids, bound, group=None):
        share = sum(weights[alpha_id] for alpha_id in member_ids)
        if "max_share" in bound:
            max_share = Fraction(str(bound["max_share"]))
            allowed = floor(budget * max_share) / budget if budget else float(max_share)
        else:
            allowed = 1.0
        if "max" in bound and budget:
            allowed = min(allowed, bound["max"] / budget)
        if share > allowed + 1e-12:
            violations.append({
                "code": code, "alpha_ids": sorted(member_ids), "group": group,
                "actual_share": share, "max_share": allowed,
            })

    def check_count(code, member_ids, maximum, group=None):
        if maximum is not None and len(member_ids) > maximum:
            violations.append({
                "code": code, "alpha_ids": sorted(member_ids), "group": group,
                "actual_count": len(member_ids), "maximum": maximum,
            })

    check_count("ALPHA_COUNT_CAP", weights, rules.get("max_alphas"))
    type_bounds = rules.get("type_bounds", {})
    for kind in ("REGULAR", "SUPER"):
        members = [alpha_id for alpha_id, groups in memberships.items() if kind in groups["type"]]
        bounds = type_bounds.get(kind, {})
        check("TYPE_POINTS_CAP", members, bounds.get("points", {}), kind)
        max_count = bounds.get("alpha_count", {}).get("max", len(weights))
        if kind == "SUPER" and rules:
            max_count = min(max_count, rules.get("super_max_alpha_count", 6))
        check_count("TYPE_COUNT_CAP", members, max_count, kind)
        for alpha_id in members:
            check("TYPE_ALPHA_POINTS_CAP", [alpha_id], bounds.get("alpha_points", {}), kind)
    for alpha_id in weights:
        check("ALPHA_POINTS_CAP", [alpha_id], rules.get("alpha_bounds", {}).get(alpha_id, {}))
        if "method_max_point_share" in options:
            check("METHOD_SHARE_CAP", [alpha_id], {"max_share": options["method_max_point_share"]})
    for cap in rules.get("group_caps", ()):
        dimension, group = cap["dimension"], cap["group"]
        members = [
            alpha_id for alpha_id, groups in memberships.items()
            if group in (groups.get(dimension) or {"UNKNOWN"})
        ]
        bound = {key: cap[field] for key, field in (("max", "max_points"), ("max_share", "max_share")) if field in cap}
        check("GROUP_CAP", members, bound, f"{dimension}:{group}")
    return violations


def _positive_weights(points):
    positive = {alpha_id: float(value) for alpha_id, value in (points or {}).items() if (value or 0) > 0}
    total = sum(positive.values())
    return {alpha_id: value / total for alpha_id, value in positive.items()} if total else {}


def _correlation_counts(evidence):
    evidence = evidence or {}
    counts = evidence.get("provenance_counts")
    if counts is None:
        counts = Counter(
            pair.get("source", "missing") if isinstance(pair, Mapping) else "missing"
            for pair in evidence.get("pairs", evidence).values()
        )
    return {source: counts.get(source, 0) for source in _SOURCES}


def _difference(proposed, baseline):
    if proposed is None or baseline is None:
        return None
    return proposed - baseline


def evaluate_comparison_report(
    sealed_plan_allocation, sealed_target_state, theoretical_equal_weights, feasible_equal_target,
    current_points_by_id, sealed_sensitivity_cells, manifest, train_pnl_matrix, test_pnl_matrix,
    scope_state, eligibility_by_id, correlation_evidence, official_metrics_json, config, exploratory_reasons,
) -> dict:
    """Evaluate fixed allocations without exposing Test values to selection or fitting."""
    cohort = manifest["cohort_ids"]
    cohort_ids = set(cohort)
    options = _options(config)
    allocation = sealed_plan_allocation or {}
    proposed = allocation.get("projected_integer_by_id", sealed_target_state)
    before = current_points_by_id if current_points_by_id is not None else _native_points(scope_state)
    reasons = list(exploratory_reasons)

    def evaluate(points):
        weights = _positive_weights(points)
        missing = sorted(weights.keys() - cohort_ids)
        metrics = {"weights_by_id": weights, "missing_alpha_ids": missing}
        test_series = None
        for period, matrix in (("train", train_pnl_matrix), ("test", test_pnl_matrix)):
            count = len(manifest[f"{period}_dates"])
            reason = None
            series = None
            if missing:
                reason = "MISSING_PORTFOLIO_PNL"
            elif not weights:
                reason = "NO_PORTFOLIO_WEIGHTS"
            elif matrix is None:
                reason = "MISSING_PNL_MATRIX"
            elif matrix.shape != (count, len(cohort)):
                raise ValueError(f"{period} PnL matrix does not match the locked manifest")
            else:
                series = portfolio_daily_series(points, cohort, matrix)
            sharpe, reason = (
                compute_sharpe(series) if series is not None else (None, reason or "NO_PORTFOLIO_WEIGHTS")
            )
            metrics[period] = {"sharpe": sharpe, "reason": reason, "n_obs": count}
            if period == "test":
                test_series = series
        return metrics, test_series

    def concentration(points):
        if points is None:
            return None
        return compute_concentration_and_buckets(points, before, scope_state, eligibility_by_id)

    def compare(portfolio, series, baseline, baseline_series):
        delta = _difference(portfolio["test"]["sharpe"], baseline["test"]["sharpe"])
        bootstrap = None
        if series is not None and baseline_series is not None:
            bootstrap = paired_block_bootstrap_sharpe_diff(
                series, baseline_series,
                block_size=options.get("bootstrap_block_size", options.get("block_size", 5)),
                n_resamples=options.get("bootstrap_resamples", options.get("n_resamples", 1000)),
                seed=options.get("bootstrap_seed", options.get("seed", 23)),
            )
        return {"test_sharpe_diff": delta, "bootstrap": bootstrap}

    proposed_metrics, proposed_test = evaluate(proposed)
    equal, equal_test = evaluate(theoretical_equal_weights)
    rules = options.get("effective_rules", options.get("rules", options))
    budget = rules.get("total_points") or sum(value or 0 for value in (proposed or before).values())
    equal["cap_violations"] = _cap_violations(
        equal["weights_by_id"], budget, rules, options, scope_state, eligibility_by_id,
    )
    report = {
        "report_kind": "historical_pnl_estimate",
        "report_disclaimer": "Ước tính từ PnL lịch sử — không phải chỉ số Genius/Daily Osmosis Rank/COP chính thức của BRAIN",
        "exploratory": bool(reasons), "exploratory_reasons": deepcopy(reasons),
        "cohort_ids": list(cohort), "blockers": deepcopy(manifest.get("blockers", [])),
        "proposed": proposed_metrics, "equal_weight": equal,
        "comparisons": {"equal_weight": compare(proposed_metrics, proposed_test, equal, equal_test)},
        "concentration": {
            "before": concentration(before),
            "target": concentration(allocation.get("continuous_target_by_id", sealed_target_state)),
            "projected": concentration(proposed),
        },
        "sensitivity": [],
        "official_metrics": {"provenance": "BRAIN", "metrics": deepcopy(official_metrics_json or {})},
        "correlation_provenance": _correlation_counts(correlation_evidence),
    }

    equal_weights = equal["weights_by_id"]
    feasible_weights = _positive_weights(feasible_equal_target)
    if feasible_weights and (
        feasible_weights.keys() != equal_weights.keys()
        or any(abs(weight - equal_weights[alpha_id]) > 1e-12 for alpha_id, weight in feasible_weights.items())
    ):
        feasible, feasible_test = evaluate(feasible_equal_target)
        report["feasible_equal_weight"] = feasible
        report["comparisons"]["feasible_equal_weight"] = compare(
            proposed_metrics, proposed_test, feasible, feasible_test,
        )
    current = None
    if _positive_weights(before):
        current, current_test = evaluate(before)
        report["current"] = current
        report["comparisons"]["current"] = compare(proposed_metrics, proposed_test, current, current_test)

    for cell in sealed_sensitivity_cells or ():
        metrics, _ = evaluate(cell["target_state_json"])
        test_sharpe = metrics["test"]["sharpe"]
        report["sensitivity"].append({
            **deepcopy(cell), "train": metrics["train"], "test": metrics["test"],
            "test_sharpe_diff_vs_equal": _difference(test_sharpe, equal["test"]["sharpe"]),
            "test_sharpe_diff_vs_current": _difference(test_sharpe, current["test"]["sharpe"]) if current else None,
        })
    return report
