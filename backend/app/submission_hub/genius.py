"""Offline Genius competition ranks, scenario gains and research steering."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from math import isfinite
from statistics import median
from typing import Any

from .staging import PYRAMID_CATEGORIES, PYRAMID_TIER_TARGETS

# Signs transform each dimension to ascending, best-first order.
DIMENSIONS = {
    "operatorCount": -1, "fieldCount": -1, "operatorAvg": 1, "fieldAvg": 1,
    "communityActivity": -1, "maxSimulationStreak": -1,
}
_COUNT_DIMENSIONS = {"operatorCount", "fieldCount", "maxSimulationStreak"}
_COMBINED = (
    "combinedAlphaPerformance", "combinedSelectedAlphaPerformance",
    "combinedPowerPoolAlphaPerformance", "combinedOsmosisPerformance",
)
# alphaCount, pyramidCount, max_combined, quota cap, quota percent.
TIERS = {
    "EXPERT": (20, 10, Fraction(1, 2), 675, 20),
    "MASTER": (120, 30, Fraction(1), 250, 8),
    "GRANDMASTER": (220, 60, Fraction(2), 75, 2),
}
Row = dict[str, Any]


def _number(value: Any) -> Fraction | None:
    if type(value) not in (int, float, Decimal):
        return None
    try:
        return Fraction(str(value)) if isfinite(value) else None
    except (OverflowError, ValueError):
        return None


def _json_number(number: Fraction | None) -> int | float | None:
    if number is None:
        return None
    return int(number) if number.denominator == 1 else float(number)


def _nonnegative(value: Any, *, integer: bool = False) -> Fraction | None:
    number = _number(value)
    return number if number is not None and number >= 0 and (not integer or number.denominator == 1) else None


def _tier_key(tier: str) -> str:
    key = tier.upper() if isinstance(tier, str) else None
    if key not in TIERS:
        raise ValueError("tier must be EXPERT, MASTER or GRANDMASTER")
    return key


def _id(value: Any) -> str | None:
    if type(value) is int or isinstance(value, str) and value.strip():
        return str(value)
    return None


def _board(snapshot: Row) -> Row:
    board = snapshot.get("board_json", snapshot)
    if not isinstance(board, dict):
        raise ValueError("board_json must be an object")
    return board


@dataclass(frozen=True)
class _Domain:
    minimum: Fraction
    maximum: Fraction | None
    step: Fraction | None

    def allows(self, value: Fraction, *, on_step: bool = True) -> bool:
        return (
            value >= self.minimum and (self.maximum is None or value <= self.maximum)
            and (not on_step or self.step is not None and (value - self.minimum) % self.step == 0)
        )


def _domains(board: Row) -> dict[str, _Domain]:
    supplied = board.get("domains", {})
    if not isinstance(supplied, dict) or supplied.keys() - DIMENSIONS.keys():
        raise ValueError("domains must be keyed by Genius dimension")
    domains = {}
    for name in DIMENSIONS:
        raw = supplied.get(name, {})
        if not isinstance(raw, dict):
            raise ValueError(f"invalid domain for {name}")
        integer = name in _COUNT_DIMENSIONS
        minimum = _nonnegative(raw.get("min", 0), integer=integer)
        maximum = _nonnegative(raw.get("max"), integer=integer)
        step = _nonnegative(raw.get("step", 1 if integer else None), integer=integer)
        if (
            minimum is None or ("max" in raw and (maximum is None or maximum < minimum))
            or ("step" in raw and (step is None or step <= 0)) or (integer and step != 1)
        ):
            raise ValueError(f"invalid domain for {name}")
        domains[name] = _Domain(minimum, maximum, step)
    return domains


def _gain_bounds(bounds: Row | None, domains: dict[str, _Domain]) -> dict[str, tuple[Fraction, Fraction | None]]:
    if bounds is None:
        bounds = {}
    if not isinstance(bounds, dict) or bounds.keys() - DIMENSIONS.keys():
        raise ValueError("gain_bounds must be keyed by Genius dimension")
    limits = {}
    for name, domain in domains.items():
        raw = bounds.get(name, {})
        if not isinstance(raw, dict) or raw.keys() - {"min", "max"} or (name in bounds and not raw):
            raise ValueError(f"invalid gain bounds for {name}")
        low = _number(raw["min"]) if "min" in raw else domain.minimum
        high = _number(raw["max"]) if "max" in raw else domain.maximum
        if (
            low is None or ("min" in raw and not domain.allows(low))
            or ("max" in raw and (high is None or not domain.allows(high)))
            or (high is not None and low > high)
        ):
            raise ValueError(f"invalid gain bounds for {name}")
        limits[name] = low, high
    return limits


def _combined(row: Row) -> Fraction | None:
    if not any(key in row for key in _COMBINED):
        return _number(row.get("combinedPerformance"))
    values = [_number(row.get(key)) for key in _COMBINED]
    return max(values) if None not in values else None


def _eligibility(row: Row, tier: str) -> bool | None:
    values = (
        _nonnegative(row.get("alphaCount"), integer=True),
        _nonnegative(row.get("pyramidCount"), integer=True), _combined(row),
    )
    if any(value is not None and value < threshold for value, threshold in zip(values, TIERS[tier][:3])):
        return False
    return None if None in values else True


def _board_rows(board: Row) -> tuple[dict[str, Row], list[str]]:
    raw = board.get("rows")
    if not isinstance(raw, list):
        return {}, ["BOARD_ROWS_MISSING"]
    rows: dict[str, Row] = {}
    reasons = set()
    coverage = board.get("coverage") or {}
    if board.get("complete") is False or coverage.get("complete") is False:
        reasons.add("BOARD_COVERAGE_INCOMPLETE")
    for row in raw:
        user_id = _id(row.get("user_id", row.get("id"))) if isinstance(row, dict) else None
        if user_id is None or row.get("verified", True) is not True:
            reasons.add("BOARD_ROW_UNVERIFIED")
        elif user_id in rows and rows[user_id] != row:
            reasons.add("BOARD_ROW_CONFLICT")
        else:
            rows[user_id] = row
    return rows, sorted(reasons)


def _ranks(values: dict[str, Fraction], direction: int = 1) -> dict[str, int]:
    ordered = sorted(values, key=lambda user_id: direction * values[user_id])
    ranks: dict[str, int] = {}
    last = None
    for index, user_id in enumerate(ordered, start=1):
        value = values[user_id]
        if value != last:
            rank = index
        ranks[user_id], last = rank, value
    return ranks


def _measure(row: Row, name: str, domain: _Domain) -> Fraction | None:
    value = _nonnegative(row.get(name), integer=name in _COUNT_DIMENSIONS)
    return value if value is not None and domain.allows(value, on_step=domain.step is not None) else None


@dataclass
class _TierResult:
    report: Row
    values: dict[str, dict[str, Fraction]]
    medians: dict[str, Fraction]
    user_id: str | None


def _evaluate_tier(
    rows: dict[str, Row], tier: str, user_id: str | None,
    domains: dict[str, _Domain], board_reasons: list[str],
) -> _TierResult:
    _, _, _, cap, percent = TIERS[tier]
    alpha_counts = [_nonnegative(row.get("alphaCount"), integer=True) for row in rows.values()]
    denominator = sum(count >= 40 for count in alpha_counts if count is not None)
    denominator = None if board_reasons or None in alpha_counts else denominator
    quota = min(cap, percent * denominator // 100) if denominator is not None else None

    eligibility = {key: _eligibility(row, tier) for key, row in rows.items()}
    cohort = sorted(key for key, eligible in eligibility.items() if eligible is True)
    cohort_complete = not board_reasons and None not in eligibility.values()
    values: dict[str, dict[str, Fraction]] = {}
    rank_by_dimension = {}
    incomplete_dimensions = []
    for name, direction in DIMENSIONS.items():
        valid = {}
        for key in cohort:
            value = _measure(rows[key], name, domains[name])
            if value is not None:
                valid[key] = value
        values[name] = valid
        if len(valid) != len(cohort):
            incomplete_dimensions.append(name)
        rank_by_dimension[name] = _ranks(valid, direction) if cohort_complete and len(valid) == len(cohort) else {}

    standings_complete = cohort_complete and not incomplete_dimensions
    totals = {
        key: sum(ranks[key] for ranks in rank_by_dimension.values()) for key in cohort
    } if standings_complete else {}
    positions = _ranks(totals)
    group_sizes = Counter(totals.values())
    tie_ends = {key: positions[key] + group_sizes[total] - 1 for key, total in totals.items()}
    ties_at_quota = sorted(
        key for key in totals if quota is not None and positions[key] <= quota < tie_ends[key]
    )
    ordered = sorted(cohort, key=lambda key: (positions.get(key, len(cohort) + 1), key))
    medians = {}
    if quota == 0:
        median_reason = "QUOTA_ZERO"
    elif quota is None:
        median_reason = "QUOTA_UNDETERMINED"
    elif not standings_complete:
        median_reason = "STANDINGS_INCOMPLETE"
    elif ties_at_quota:
        median_reason = "QUOTA_BOUNDARY_TIE"
    elif not cohort:
        median_reason = "COHORT_EMPTY"
    else:
        inside = ordered[:quota]
        medians = {name: median(values[name][key] for key in inside) for name in DIMENSIONS}
        median_reason = None

    standings = []
    for key in ordered:
        position = positions.get(key)
        tie_end = tie_ends.get(key)
        if quota == 0:
            qualified = False
        elif quota is None or position is None or key in ties_at_quota:
            qualified = None
        else:
            qualified = tie_end <= quota
        boundary_known = position is not None and quota is not None and not ties_at_quota
        standings.append({
            "user_id": key, "values": {name: _json_number(values[name].get(key)) for name in DIMENSIONS},
            "ranks": {name: rank_by_dimension[name].get(key) for name in DIMENSIONS},
            "rank_sum": totals.get(key), "position": position, "tie_end_position": tie_end,
            "quota_qualified": qualified, "at_quota_boundary_tie": key in ties_at_quota,
            "positions_to_spare": max(quota - position, 0) if boundary_known else None,
            "positions_short": max(position - quota, 0) if boundary_known else None,
        })

    return _TierResult({
        "tier": tier, "n_eligible": denominator, "estimated_quota": quota, "quota_label": "Ước tính quota",
        "cohort_size": len(cohort) if cohort_complete else None, "standings": standings,
        "user": next((row for row in standings if row["user_id"] == user_id), None),
        "user_tier_eligible": eligibility.get(user_id), "quota_boundary_tie": ties_at_quota,
        "median_inside_quota": {name: _json_number(value) for name, value in medians.items()} or None,
        "median_inside_quota_reason": median_reason,
        "coverage": {
            "cohort_complete": cohort_complete, "standings_complete": standings_complete,
            "board_reasons": board_reasons,
            "unknown_eligibility_user_ids": sorted(key for key, value in eligibility.items() if value is None),
            "incomplete_dimensions": incomplete_dimensions,
        },
    }, values, medians, user_id)


def analyze_genius_board(snapshot: Row, *, tier: str | None = None, user_id: str | None = None) -> Row:
    """Analyze saved board_json.rows and board_json.user_id for one tier or all three."""
    board = _board(snapshot)
    account_user = _id(user_id if user_id is not None else board.get("user_id"))
    rows, reasons = _board_rows(board)
    domains = _domains(board)
    if tier is not None:
        return _evaluate_tier(rows, _tier_key(tier), account_user, domains, reasons).report
    return {key: _evaluate_tier(rows, key, account_user, domains, reasons).report for key in TIERS}


def _gain(
    current: Fraction, direction: int, domain: _Domain, limits: tuple[Fraction, Fraction | None],
    qualifies: Callable[[Fraction], bool], already_reason: str,
) -> Row:
    if qualifies(current):
        return {"gain": None, "reason": already_reason}
    step = domain.step
    if step is None:
        return {"gain": None, "reason": "VERIFIED_STEP_MISSING"}
    low, high = limits
    if direction == -1 and high is None:
        return {"gain": None, "reason": "FINITE_GAIN_BOUND_MISSING"}

    near, far = (low - current, high - current) if direction == -1 else (
        current - high if high is not None else Fraction(0), current - low,
    )
    first = max(1, -(-near // step))
    last = far // step
    if last < first or not qualifies(current - direction * last * step):
        return {"gain": None, "reason": "UNACHIEVABLE_WITHIN_DOMAIN"}
    while first < last:
        middle = (first + last) // 2
        if qualifies(current - direction * middle * step):
            last = middle
        else:
            first = middle + 1
    gain = first * step
    return {"gain": _json_number(gain), "steps": first,
            "target_value": _json_number(current - direction * gain), "reason": None}


def _dimension_gains(
    result: _TierResult, domains: dict[str, _Domain], limits: dict[str, tuple[Fraction, Fraction | None]],
) -> Row:
    report, user = result.report, result.report["user"]
    quota = report["estimated_quota"]
    peer_totals = {row["user_id"]: row["rank_sum"] for row in report["standings"] if row is not user}
    if quota == 0:
        quota_reason = "QUOTA_ZERO"
    elif quota is None:
        quota_reason = "QUOTA_UNDETERMINED"
    elif not report["coverage"]["standings_complete"]:
        quota_reason = "STANDINGS_INCOMPLETE"
    elif user is None:
        quota_reason = "USER_NOT_IN_TIER" if report["user_tier_eligible"] is False else "USER_EVIDENCE_MISSING"
    else:
        quota_reason = None

    gains = {}
    for name, direction in DIMENSIONS.items():
        current = result.values[name].get(result.user_id)
        domain = domains[name]
        bounds = limits[name]
        enter = {"gain": None, "reason": quota_reason}
        if quota_reason is None:
            peer_scores = {key: value * direction for key, value in result.values[name].items() if key in peer_totals}
            ordered_scores = sorted(peer_scores.values())
            # Only the changed dimension can move a peer's rank, by one place.
            adjusted = [
                (score, peer_totals[key] - (current * direction < score)) for key, score in peer_scores.items()
            ]
            other_ranks = user["rank_sum"] - user["ranks"][name]

            def inside(target: Fraction) -> bool:
                score = target * direction
                new_total = other_ranks + 1 + bisect_left(ordered_scores, score)
                tie_end = 1 + sum(total + (score < peer_score) <= new_total for peer_score, total in adjusted)
                return tie_end <= quota

            enter = _gain(current, direction, domain, bounds, inside, "ALREADY_QUALIFIED")

        target_median = result.medians.get(name)
        if target_median is None or current is None:
            beat = {"gain": None, "reason": report["median_inside_quota_reason"] or "USER_EVIDENCE_MISSING"}
        else:
            beat = _gain(
                current, direction, domain, bounds,
                lambda target: target * direction < target_median * direction, "ALREADY_BEATS_MEDIAN",
            )
        gains[name] = {
            "current_value": _json_number(current), "step": _json_number(domain.step),
            "min": _json_number(bounds[0]), "max": _json_number(bounds[1]),
            "enter_quota": enter, "beat_median_inside_quota": beat,
        }
    return gains


def compute_dimension_gains(
    snapshot: Row, tier: str, *, user_id: str | None = None, gain_bounds: Row | None = None,
) -> Row:
    """Find exact single-dimension gains to enter quota or beat its current dimension median."""
    tier = _tier_key(tier)
    board = _board(snapshot)
    rows, reasons = _board_rows(board)
    domains = _domains(board)
    limits = _gain_bounds(gain_bounds, domains)
    account_user = _id(user_id if user_id is not None else board.get("user_id"))
    return _dimension_gains(_evaluate_tier(rows, tier, account_user, domains, reasons), domains, limits)


def build_research_steering(
    analysis: Row,
    dimension_gains: Row | None = None,
    *,
    pyramid_matrix: Row | None = None,
    source: str | None = None,
    quarter_date: str | None = None,
    research_evidence: Row | None = None,
) -> Row:
    """Convert ranked gaps and verified Pyramid coverage to research targets."""
    tier = _tier_key(analysis["tier"])
    provenance = {"source": source, "quarter_date": quarter_date, "target_tier": tier}
    user = analysis.get("user") or {}
    dimension_gains = dimension_gains or {}
    research_evidence = research_evidence or {}
    medians = analysis.get("median_inside_quota") or {}
    bottlenecks = []
    for name, direction in DIMENSIONS.items():
        rank = user.get("ranks", {}).get(name)
        if rank is None:
            continue
        median_value = _number(medians.get(name))
        median_rank = None
        if median_value is not None:
            values = [_number(peer["values"].get(name)) for peer in analysis["standings"]]
            median_rank = 1 + sum(value * direction < median_value * direction for value in values if value is not None)
        rank_gap = max(rank - median_rank, 0) if median_rank is not None else None
        gain = dimension_gains.get(name, {}).get("enter_quota", {})
        if rank_gap == 0 and gain.get("gain") is None:
            continue
        hint = {
            **provenance, "dimension": name, "rank": rank, "rank_gap_to_quota_median": rank_gap,
            "enter_quota": deepcopy(gain) or None, "research_path": "/evolution",
        }
        if name == "operatorAvg":
            target = _number(gain.get("target_value"))
            current = _number(user.get("values", {}).get(name))
            if target is None and median_value is not None and current is not None and median_value < current:
                target = median_value
            sample_count = _nonnegative(research_evidence.get("operator_avg_sample_count"), integer=True)
            cap = None
            if (
                target is not None and current is not None and sample_count
                and research_evidence.get("operator_avg_sample_count_verified") is True
            ):
                cap = (target * (sample_count + 1) - current * sample_count) // 1
            hint.update(
                target_operator_avg=_json_number(target), max_operators=cap if cap is not None and cap >= 0 else None,
                max_operators_reason=(
                    "OPERATOR_AVERAGE_TARGET_MISSING" if target is None else
                    "VERIFIED_OPERATOR_SAMPLE_COUNT_MISSING" if cap is None else
                    "TARGET_UNREACHABLE_WITH_ONE_ALPHA" if cap < 0 else None
                ),
            )
        if name in ("fieldCount", "operatorCount"):
            key = "unused_fields" if name == "fieldCount" else "unused_operators"
            entries = research_evidence.get(key)
            verified = research_evidence.get(f"{key}_verified") is True and isinstance(entries, list)
            hint.update({key: deepcopy(entries) if verified else None,
                         "unused_items_reason": None if verified else "VERIFIED_UNUSED_ITEMS_MISSING"})
        bottlenecks.append(hint)

    bottlenecks.sort(key=lambda hint: (
        -(hint["rank_gap_to_quota_median"] or 0),
        (hint["enter_quota"] or {}).get("steps", float("inf")),
        -hint["rank"], hint["dimension"],
    ))

    pyramid_matrix = pyramid_matrix or {}
    categories = pyramid_matrix.get("categories", {})
    uncovered = [
        category for category in PYRAMID_CATEGORIES
        if category in pyramid_matrix.get("uncovered_categories", ())
        and type(categories.get(category, {}).get("total_unique_count")) is int
        and categories[category]["total_unique_count"] == 0
    ]
    gaps = {
        kind: {
            name: _json_number(_nonnegative(pyramid_matrix.get(f"gaps_{kind}", {}).get(name)))
            for name in PYRAMID_TIER_TARGETS
        }
        for kind in ("submitted", "projected")
    }
    coverage_known = all(
        type(categories.get(category, {}).get("total_unique_count")) is int for category in PYRAMID_CATEGORIES
    )
    return {
        **provenance, "bottlenecks": bottlenecks, "median_reason": analysis.get("median_inside_quota_reason"),
        "uncovered_categories": uncovered if uncovered or coverage_known else None, "verified_gaps": gaps,
        "pyramid_reason": (
            pyramid_matrix.get("pyramid_count_projected_reason") if pyramid_matrix else "PYRAMID_EVIDENCE_MISSING"
        ),
        "pyramid_targets": [
            {**provenance, "category": category, "research_path": "/results?source=all",
             "filters": {"pyramid": category}}
            for category in uncovered
        ],
    }


def simulate_genius_what_if(
    snapshot: Row,
    tier: str,
    changes: Row,
    *,
    user_id: str | None = None,
    gain_bounds: Row | None = None,
    pyramid_matrix: Row | None = None,
) -> Row:
    """Apply validated replacements to a copy of the saved board and rank both scenarios.

    board_json contains rows, user_id, and optional domains keyed by dimension.
    A domain accepts min, max and step. Counts and streak use step one. The
    saved metadata must supply a decimal step for changes to the other dimensions.
    """
    tier = _tier_key(tier)
    saved = deepcopy(snapshot)
    board = _board(saved)
    domains = _domains(board)
    limits = _gain_bounds(gain_bounds, domains)
    rows, reasons = _board_rows(board)
    account_user = _id(user_id if user_id is not None else board.get("user_id"))
    if not isinstance(changes, dict) or not changes or changes.keys() - DIMENSIONS.keys():
        raise ValueError("changes must contain one or more Genius dimensions")
    if account_user not in rows:
        raise ValueError("the current user is missing from the board")
    for name, raw in changes.items():
        value = _number(raw)
        if value is None or not domains[name].allows(value):
            raise ValueError(f"{name} must be finite and on its saved domain and step")

    baseline = _evaluate_tier(rows, tier, account_user, domains, reasons)
    baseline_gains = _dimension_gains(baseline, domains, limits)
    rows[account_user].update(changes)
    scenario = _evaluate_tier(rows, tier, account_user, domains, reasons)
    gains = _dimension_gains(scenario, domains, limits)

    old_user = baseline.report["user"] or {}
    new_user = scenario.report["user"] or {}

    def delta(before: int | None, after: int | None) -> int | None:
        return after - before if before is not None and after is not None else None

    steering = build_research_steering(
        scenario.report, gains, source=saved.get("source", board.get("source")),
        quarter_date=saved.get("quarter_date", board.get("quarter_date")),
        pyramid_matrix=pyramid_matrix, research_evidence=board.get("research_evidence"),
    )
    return {
        "snapshot_id": saved.get("id"), "tier": tier, "what_if": True,
        "baseline": {**baseline.report, "dimension_gains": baseline_gains},
        "scenario": scenario.report,
        "deltas": {
            "ranks": {name: delta(old_user.get("ranks", {}).get(name), new_user.get("ranks", {}).get(name))
                      for name in DIMENSIONS},
            "rank_sum": delta(old_user.get("rank_sum"), new_user.get("rank_sum")),
            "position": delta(old_user.get("position"), new_user.get("position")),
            "quota_qualified_before": old_user.get("quota_qualified"),
            "quota_qualified_after": new_user.get("quota_qualified"),
        },
        "dimension_gains": gains, "steering_json": steering,
    }
