from __future__ import annotations

import hashlib
import json
import math
import statistics
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any


_Record = dict[str, Any]
_PnlPoint = dict[str, Any] | list[Any]
_METRICS = ("sharpe", "fitness", "turnover", "returns", "drawdown")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _is_date(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _window(value: Any) -> tuple[str, str] | None:
    if isinstance(value, dict):
        start, end = value.get("start"), value.get("end")
        if _is_date(start) and _is_date(end) and start <= end:
            return start, end
    return None


@dataclass(frozen=True)
class ISSchedule:
    train_dates: list[str]
    validation_dates: list[str]
    final_dates: list[str]
    train_window: dict[str, str] | None = None
    validation_window: dict[str, str] | None = None
    final_window: dict[str, str] | None = None

    def __post_init__(self) -> None:
        previous_end: str | None = None
        for phase in ("train", "validation", "final"):
            dates = list(getattr(self, f"{phase}_dates"))
            if not dates or any(not _is_date(day) for day in dates):
                raise ValueError(f"{phase}_dates requires nonempty YYYY-MM-DD dates")
            if any(a >= b for a, b in zip(dates, dates[1:])):
                raise ValueError(f"{phase}_dates must be strictly ascending")
            supplied = getattr(self, f"{phase}_window")
            bounds = (dates[0], dates[-1]) if supplied is None else _window(supplied)
            if bounds is None or bounds[0] > dates[0] or bounds[1] < dates[-1]:
                raise ValueError(f"{phase}_window must contain its dates")
            if previous_end is not None and previous_end >= bounds[0]:
                raise ValueError("IS windows must be disjoint and ordered train < validation < final")
            previous_end = bounds[1]
            object.__setattr__(self, f"{phase}_dates", dates)
            object.__setattr__(self, f"{phase}_window", dict(zip(("start", "end"), bounds)))


def validate_is_schedule(
    train_dates: list[str] | ISSchedule,
    validation_dates: list[str] | None = None,
    final_dates: list[str] | None = None,
    *,
    train_window: dict[str, str] | None = None,
    validation_window: dict[str, str] | None = None,
    final_window: dict[str, str] | None = None,
) -> ISSchedule:
    if isinstance(train_dates, ISSchedule):
        schedule = train_dates
        return ISSchedule(
            schedule.train_dates, schedule.validation_dates, schedule.final_dates,
            schedule.train_window, schedule.validation_window, schedule.final_window,
        )
    return ISSchedule(
        train_dates, validation_dates or [], final_dates or [],
        train_window, validation_window, final_window,
    )


def _finite(value: Any) -> float | None:
    if not isinstance(value, (float, int)) or isinstance(value, bool):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def slice_pnl_series(pnl_points: list[_PnlPoint], allowed_dates: set[str]) -> list[_Record]:
    """Project daily observations onto the explicit date allowlist."""
    sliced: list[_Record] = []
    for point in pnl_points:
        if isinstance(point, dict):
            day = point.get("date")
            value = next((point[key] for key in ("pnl", "value", "return", "returns") if key in point), None)
        elif isinstance(point, (list, tuple)) and len(point) >= 2:
            day, value = point[:2]
        else:
            continue
        number = _finite(value)
        if isinstance(day, str) and day in allowed_dates and number is not None:
            sliced.append({"date": day, "pnl": number})
    return sorted(sliced, key=lambda point: point["date"])


def _daily(pnl_points: list[_PnlPoint], allowed_dates: set[str] | None) -> dict[str, float]:
    if allowed_dates is None:
        allowed_dates = {
            day for point in pnl_points
            if _is_date(day := (point.get("date") if isinstance(point, dict) else point[0] if point else None))
        }
    values: dict[str, float] = {}
    conflicts: set[str] = set()
    for point in slice_pnl_series(pnl_points, allowed_dates):
        day, value = point["date"], point["pnl"]
        if day in values and values[day] != value:
            conflicts.add(day)
        values[day] = value
    return {day: value for day, value in values.items() if day not in conflicts}


def compute_slice_metrics(
    pnl_points: list[_PnlPoint],
    target_dates: list[str],
    *,
    source: str = "saved_pnl",
    turnover: float | None = None,
    fitness: float | None = None,
) -> _Record:
    """Measure daily returns/PnL in input units. Supplied turnover and fitness are slice-scoped."""
    dates = set(target_dates)
    daily = _daily(pnl_points, dates)
    values = list(daily.values())
    metrics: _Record = dict.fromkeys(_METRICS)
    reason = "no_pnl" if not values else None
    if values:
        scale = max(map(abs, values)) or 1.0
        scaled = [value / scale for value in values]
        volatility = statistics.stdev(scaled) if len(values) > 1 else 0.0
        sharpe = _finite(math.sqrt(252) * statistics.mean(scaled) / volatility) if volatility else None
        cumulative = peak = drawdown = 0.0
        for value in scaled:
            cumulative += value
            peak = max(peak, cumulative)
            drawdown = max(drawdown, peak - cumulative)
        returns = _finite(math.fsum(scaled) * scale)
        turnover = _finite(turnover)
        fitness = _finite(fitness)
        if fitness is None and sharpe is not None and returns is not None and turnover is not None:
            fitness = _finite(sharpe * math.sqrt(abs(returns) / max(turnover, 0.125)))
        metrics.update(sharpe=sharpe, fitness=fitness, turnover=turnover,
                       returns=returns, drawdown=_finite(drawdown * scale))
        if len(daily) < len(dates):
            reason = "partial_pnl"
        elif sharpe is None:
            reason = "insufficient_days" if len(values) == 1 else "undefined_sharpe"
        elif any(value is None for value in metrics.values()):
            reason = "missing_metrics"
    metrics["coverage"] = {
        "days": len(daily), "start": min(daily, default=None), "end": max(daily, default=None),
        "source": source, "missing_reason": reason,
    }
    return metrics


def compute_overlap_correlation(
    pnl_a: list[_PnlPoint], pnl_b: list[_PnlPoint], allowed_dates: set[str] | None = None
) -> tuple[float | None, int, str | None]:
    a, b = _daily(pnl_a, allowed_dates), _daily(pnl_b, allowed_dates)
    days = sorted(a.keys() & b.keys())
    if len(days) < 2:
        return None, len(days), "insufficient_overlap"
    x, y = [a[day] for day in days], [b[day] for day in days]
    x_scale, y_scale = max(map(abs, x)) or 1.0, max(map(abs, y)) or 1.0
    try:
        corr = statistics.correlation([v / x_scale for v in x], [v / y_scale for v in y])
    except statistics.StatisticsError:
        return None, len(days), "zero_variance"
    value = _finite(corr)
    if value is None:
        return None, len(days), "non_finite_correlation"
    return max(-1.0, min(1.0, value)), len(days), None


def _enum(value: Any) -> str:
    return value.upper().replace("-", "_").replace(" ", "_") if isinstance(value, str) else ""


def _phase_metrics(candidate: _Record, phase: str) -> _Record:
    metrics = candidate.get("metrics") or {}
    result = metrics.get(phase, candidate.get(phase)) or {}
    labels = (result.get(key) for key in ("is_slice", "slice", "scope", "phase", "window"))
    if any(_enum(label) not in ("", phase.upper()) for label in labels):
        return {}
    return result


def _candidate_id(candidate: _Record) -> str | None:
    return candidate.get("candidate_id") or candidate.get("id")


def build_shortlist(
    candidates: list[_Record], shortlist_cap: int, selection_rule: str = "validation_sharpe"
) -> tuple[list[_Record], str]:
    metric = selection_rule.removeprefix("validation_")
    if not selection_rule.startswith("validation_") or metric not in _METRICS:
        raise ValueError(f"Unknown shortlist rule: {selection_rule}")
    if shortlist_cap < 0:
        raise ValueError("shortlist_cap must be nonnegative")

    ranked: list[tuple[tuple[float, float, str, str], tuple[Any, ...]]] = []
    for candidate in candidates:
        candidate_id = _candidate_id(candidate)
        if (not candidate_id or _enum(candidate.get("decision")) == "REJECTED"
                or _enum(candidate.get("status")) in {"EXCLUDED", "REJECTED"}):
            continue
        validation = _finite(_phase_metrics(candidate, "validation").get(metric))
        if validation is None:
            continue
        train = _finite(_phase_metrics(candidate, "train").get(metric))
        direction = 1 if metric in {"drawdown", "turnover"} else -1
        identity = (candidate_id, candidate.get("candidate_key"), candidate.get("expression"),
                    candidate.get("selection"), candidate.get("combo"), candidate.get("settings", {}))
        ranked.append(((direction * validation, direction * train if train is not None else math.inf,
                        candidate_id, _canonical_json(identity)), identity))
    seen: set[str] = set()
    locked: list[tuple[Any, ...]] = []
    for _, identity in sorted(ranked, key=lambda row: row[0]):
        if len(locked) == shortlist_cap:
            break
        if identity[0] not in seen:
            seen.add(identity[0])
            locked.append((len(locked) + 1, *identity))
    keys = ("rank", "candidate_id", "candidate_key", "expression", "selection", "combo", "settings")
    return [dict(zip(keys, deepcopy(item))) for item in locked], hashlib.sha256(
        _canonical_json(locked).encode("utf-8")
    ).hexdigest()


def detect_final_leakage(
    probe_terms: list[_Record], schedule: ISSchedule, *, extra_reasons: list[str] | None = None
) -> tuple[bool, list[str]]:
    reasons = list(extra_reasons or [])
    final_dates = set(schedule.final_dates)
    for index, term in enumerate(probe_terms, 1):
        label = term.get("term_id") or str(index)
        raw = term.get("provenance")
        metadata = raw if isinstance(raw, dict) else {}
        state = _enum(metadata.get("status") or metadata.get("label") or metadata.get("state")
                      or metadata.get("classification") or raw)
        window = _window(metadata.get("evidence_window", term.get("evidence_window")))
        pnl_dates = term.get("pnl_dates", metadata.get("pnl_dates")) or []
        if state == "FINAL_EXPOSED":
            reasons.append(f"{label}: final_exposed")
        elif state != "CLEAN":
            reasons.append(f"{label}: unverified_provenance")
        if window is None:
            reasons.append(f"{label}: missing_evidence_window")
        if final_dates.intersection(pnl_dates) or (
            window is not None and any(window[0] <= day <= window[1] for day in final_dates)
        ):
            reasons.append(f"{label}: overlaps_final_dates")
    return bool(reasons), list(dict.fromkeys(reasons))


def can_read_final(
    is_phase: str, shortlist_locked_at: datetime | str | None, *, arm_shortlist_hash: str | None = None
) -> bool:
    return (_enum(is_phase) in {"SHORTLIST_LOCKED", "FINAL_REPORTED"}
            and bool(shortlist_locked_at) and bool(arm_shortlist_hash and arm_shortlist_hash.strip()))


def _final_label(value: Any) -> bool:
    return _enum(value) in {"FINAL", "FINAL_IS", "FULL_IS", "WHOLE_IS", "ALL_IS"}


def redact_final_payload(payload: _Record, allow_final: bool) -> _Record:
    if allow_final:
        return deepcopy(payload)

    omitted = object()
    final_windows: list[tuple[str, str]] = []

    def collect_schedule(value: Any) -> None:
        if not isinstance(value, dict):
            return
        dates = value.get("final_dates")
        if isinstance(dates, list):
            final_windows.extend((day, day) for day in dates if _is_date(day))
        for name in ("final", "final_is", "final_window"):
            if bounds := _window(value.get(name)):
                final_windows.append(bounds)
        for name in ("preview", "schedule", "study"):
            collect_schedule(value.get(name))

    def overlaps(bounds: tuple[str, str]) -> bool:
        return any(bounds[0] <= end and start <= bounds[1] for start, end in final_windows)

    scope_keys = ("slice", "is_slice", "phase", "scope", "window", "stage", "pnl_slice", "period")

    def exposed(value: _Record) -> bool:
        return (
            any(_final_label(value.get(key)) for key in scope_keys)
            or any(value.get(key) is True for key in ("contains_final", "includes_final", "final_exposed"))
            or any(overlaps(bounds) for key in ("window", "evidence_window", "coverage")
                   if (bounds := _window(value.get(key))) is not None)
            or any(_is_date(day) and overlaps((day, day))
                   for day in [value.get("date"), *(value.get("pnl_dates") or [])])
        )

    def clean(value: Any, path: tuple[str, ...], scoped: bool = False) -> Any:
        if isinstance(value, (list, tuple)):
            if scoped and value and _is_date(value[0]) and overlaps((value[0], value[0])):
                return omitted
            return [item for child in value if (item := clean(child, path, scoped)) is not omitted]
        if not isinstance(value, dict):
            return deepcopy(value)
        if exposed(value) or any(
            isinstance(value.get(key), dict) and exposed(value[key])
            for key in ("evidence", "provenance")
        ):
            return omitted
        scoped = scoped or any(_enum(value.get(key)) in {"TRAIN", "VALIDATION"} for key in scope_keys)
        unscoped = not scoped and any(_enum(value.get(key)) == "UNSCOPED" for key in scope_keys)

        answer = {}
        for key, child in value.items():
            label = _enum(key)
            if unscoped and label in {"METRICS", "COVERAGE", "CHECKS", "EVIDENCE", "VALUE", *map(str.upper, _METRICS)}:
                continue
            if label == "FINAL_DATES":
                if (not path or path[-1] in {"preview", "schedule", "study"}) and isinstance(child, list):
                    answer[key] = [day for day in child if _is_date(day)]
                continue
            if ((label in {"FINAL", "FINAL_IS", "FINAL_WINDOW"} and path and path[-1] == "schedule")
                    or (label == "FINAL_WINDOW" and not path)):
                if bounds := _window(child):
                    answer[key] = dict(zip(("start", "end"), bounds))
                continue
            if (_final_label(label) or any(tag in f"_{label}_" for tag in ("_FINAL_", "_FULL_IS_", "_WHOLE_IS_"))
                    or label in {"IS", "IS_METRICS", "IS_PNL", "FULLIS", "FINALIS", "ALL_IS_METRICS"}):
                continue
            child_scoped = scoped or label in {"TRAIN", "VALIDATION", "TRAIN_PNL", "VALIDATION_PNL"}
            if label in {"PNL", "PNL_POINTS", "PNL_SERIES", "DAILY_PNL", "PNL_DATES"} and not child_scoped:
                continue
            cleaned = clean(child, (*path, key), child_scoped)
            if cleaned is not omitted:
                answer[key] = cleaned
        return answer

    collect_schedule(payload)
    result = clean(payload, ())
    return {} if result is omitted else result


def _arm_ids(record: _Record) -> set[str]:
    if record.get("arm_ids") is not None:
        return set(record["arm_ids"])
    return {record["arm_id"]} if record.get("arm_id") else set()


def _check_status(candidate: _Record) -> tuple[str, bool]:
    status = _enum(candidate.get("native_status") or candidate.get("check_status") or candidate.get("status"))
    checks = [check for check in candidate.get("checks", []) if check.get("required", True)]
    states = {_enum(check.get("status")) for check in checks}
    incomplete = bool(states - {"PASS", "FAIL", "WARNING"})
    if status == "FAIL" or "FAIL" in states:
        return "FAIL", incomplete
    if not incomplete and status == "PASS":
        return "PASS", False
    return "PENDING", True


def _receipt_key(entry: _Record) -> tuple[Any, ...] | None:
    account = entry.get("account_id")
    child_id = entry.get("provider_child_id") or entry.get("receipt_id")
    if child_id:
        return account, "child", child_id
    return _group_child_key(entry)


def _group_child_key(entry: _Record) -> tuple[Any, ...] | None:
    group_id = entry.get("provider_group_id")
    child_index = entry.get("child_index")
    if group_id and child_index is not None:
        return entry.get("account_id"), "group_child", group_id, child_index
    return None


def _account_ledger(
    entries: list[_Record], candidates: dict[str, _Record], arm_ids: set[str]
) -> tuple[dict[str, _Record], int, bool]:
    counts: dict[str, _Record] = {
        arm_id: {"shared": 0, "reused": 0, "pending": 0, "reconciling": 0, "fresh_received": 0,
                 "fresh_credit": 0.0, "fresh_pass_credit": 0.0}
        for arm_id in arm_ids
    }
    received: dict[tuple[Any, ...], list[_Record]] = {}
    waiting: dict[tuple[Any, ...], list[_Record]] = {}
    reused: set[tuple[str, str | None]] = set()
    received_owners: set[tuple[Any, ...]] = set()
    child_aliases: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    shared_arms: dict[str, set[str]] = {}
    for candidate in candidates.values():
        if owner := candidate.get("simulation_owner_id"):
            shared_arms.setdefault(owner, set()).update(_arm_ids(candidate))
    for entry in entries:
        group_key, receipt = _group_child_key(entry), _receipt_key(entry)
        if group_key is not None and receipt is not None and group_key != receipt:
            child_aliases[group_key] = receipt
    for entry in entries:
        state = _enum(entry.get("state"))
        candidate_id = _candidate_id(entry)
        candidate = candidates.get(candidate_id or "", {})
        owner = entry.get("simulation_owner_id") or candidate.get("simulation_owner_id") or candidate_id
        attempt = (entry.get("account_id"), owner, entry.get("attempt_no", 0))
        fresh_map = entry.get("fresh_credit_by_arm") or {}
        linked = (_arm_ids(entry) | _arm_ids(candidate) | set(fresh_map)
                  | shared_arms.get(owner, set())) & arm_ids
        attributed = {**entry, "arm_ids": sorted(linked), "candidate_id": candidate_id}
        receipt = _receipt_key(entry)
        if receipt is not None:
            receipt = child_aliases.get(receipt, receipt)
        if state == "REUSED" or entry.get("reused_from_study_id"):
            reused.update((arm, candidate_id) for arm in linked)
        elif state == "RECEIVED" and receipt is not None:
            received.setdefault(receipt, []).append(attributed)
            if owner:
                received_owners.add(attempt)
        elif state in {"RESERVED", "RECEIVED", "PENDING", "RECONCILING", "RELEASED"}:
            group = ("attempt", *attempt) if owner else ("receipt", receipt)
            waiting.setdefault(group, []).append(attributed)

    for arm, _ in reused:
        counts[arm]["reused"] += 1

    provisional = False
    for group, records in waiting.items():
        if ((group[0] == "attempt" and group[1:] in received_owners)
                or (group[0] == "receipt" and group[1] in received)
                or any(_enum(record["state"]) == "RELEASED" for record in records)):
            continue
        provisional = True
        state = "reconciling" if any(_enum(record["state"]) in {"RECONCILING", "RECEIVED"}
                                     for record in records) else "pending"
        for arm in {arm for record in records for arm in record["arm_ids"]}:
            counts[arm][state] += 1

    for records in received.values():
        arms = {arm for record in records for arm in record["arm_ids"]}
        states = [_check_status(candidates.get(record.get("candidate_id") or "", {})) for record in records]
        ledger_pass = any(
            (_finite(value) or 0) > 0 for record in records
            for value in (record.get("fresh_pass_credit_by_arm") or {}).values()
        )
        failed = any(status == "FAIL" for status, _ in states)
        passed = not failed and (ledger_pass or any(status == "PASS" for status, _ in states))
        pending = (not passed and not failed) or any(
            status == "FAIL" and incomplete for status, incomplete in states
        )
        provisional |= pending and bool(arms)
        credit = 1 / len(arms) if arms else 0.0
        for arm in arms:
            row = counts[arm]
            row["fresh_received"] += 1
            row["fresh_credit"] += credit
            row["fresh_pass_credit"] += credit if passed else 0.0
            row["shared"] += int(len(arms) > 1)
            row["pending"] += int(pending and not failed)
    return counts, len(received), provisional


def _family_count(candidates: list[_Record], name: str) -> int:
    families: set[str] = set()
    for candidate in candidates:
        value = candidate.get(f"{name}_families") or candidate.get(f"{name}_family")
        if isinstance(value, str):
            families.add(value)
        elif isinstance(value, (list, tuple, set)):
            families.update(item for item in value if isinstance(item, str))
    return len(families)


def _final_summary(
    shortlist: list[_Record], arm: _Record
) -> tuple[_Record, list[_PnlPoint]]:
    sharpe: list[float] = []
    series: list[dict[str, float]] = []
    dates = arm.get("final_dates")
    allowed_dates = set(dates) if dates is not None else None
    for candidate in shortlist:
        metrics = _phase_metrics(candidate, "final_is")
        coverage = metrics.get("coverage") or {}
        value = _finite(metrics.get("sharpe"))
        if value is not None and coverage.get("days", 1) > 0:
            sharpe.append(value)
        slices = candidate.get("pnl_slices") or {}
        points = metrics.get("pnl") or slices.get("final_is") or candidate.get("final_is_pnl") or []
        series.append(_daily(points, allowed_dates))
    median = None
    if sharpe:
        ordered = sorted(sharpe)
        mid = len(ordered) // 2
        median = ordered[mid] if len(ordered) % 2 else ordered[mid - 1] / 2 + ordered[mid] / 2
    days = set.intersection(*(set(daily) for daily in series)) if series else set()
    portfolio = [{"date": day, "pnl": statistics.mean(daily[day] for daily in series)}
                 for day in sorted(days)]
    return ({
        "covered": len(sharpe), "missing": len(shortlist) - len(sharpe), "median_sharpe": median,
        "pnl_correlation": None, "overlap_days": 0,
    }, portfolio)


def compute_ab_comparison(
    arms_data: list[_Record],
    candidates_data: list[_Record],
    ledger_entries: list[_Record],
    *,
    allow_final: bool,
    exploratory: bool,
    pilot_sharpe_tolerance: float = 0.05,
) -> _Record:
    """Build contract rows from locked lists and the study's receipt ledger."""
    _check_tolerance(pilot_sharpe_tolerance)
    candidates = {key: candidate for candidate in candidates_data if (key := _candidate_id(candidate))}
    arm_ids = {arm.get("arm_id") or arm["id"] for arm in arms_data}
    if len(arm_ids) > 2:
        raise ValueError("A comparison accepts at most two arms")
    if not allow_final:
        candidates = {
            key: (redact_final_payload(candidate, False) or {"candidate_id": key})
            for key, candidate in candidates.items()
        }
    accounting, total, provisional = _account_ledger(ledger_entries, candidates, arm_ids)
    rows: list[_Record] = []
    memberships: list[set[str]] = []
    portfolios: list[list[_PnlPoint]] = []
    for arm in arms_data:
        arm_id = arm.get("arm_id") or arm["id"]
        selected: dict[str, _Record] = {}
        for item in arm.get("shortlist") or []:
            entry = item if isinstance(item, dict) else {"candidate_id": item}
            if key := _candidate_id(entry):
                selected.setdefault(key, {**candidates.get(key, {}), **entry})
        pool_ids = set(arm.get("candidate_ids") or []) | selected.keys()
        pool_ids.update(key for key, candidate in candidates.items() if arm_id in _arm_ids(candidate))
        pool = [candidates[key] for key in sorted(pool_ids) if key in candidates]
        shortlist = list(selected.values())
        statuses = [_check_status(candidate) for candidate in shortlist]
        provisional |= any(incomplete for _, incomplete in statuses)
        counts = accounting[arm_id]
        row = {
            "arm_id": arm_id, "pool_size": len(pool_ids), "shortlist_size": len(shortlist),
            "shortlist_pass": sum(status == "PASS" for status, _ in statuses),
            "shortlist_fail": sum(status == "FAIL" for status, _ in statuses),
            "shortlist_pending": sum(status == "PENDING" for status, _ in statuses),
            **counts,
            "pass_per_100_fresh": (100 * counts["fresh_pass_credit"] / counts["fresh_credit"]
                                   if counts["fresh_credit"] else None),
            "field_families": _family_count(pool, "field"),
            "template_families": _family_count(pool, "template"),
            "local_eval_ms": arm.get("local_eval_ms", sum(candidate.get("local_eval_ms", 0) for candidate in pool)),
        }
        if allow_final and isinstance(arm.get("shortlist_hash"), str) and arm["shortlist_hash"].strip():
            row["final_is"], portfolio = _final_summary(shortlist, arm)
            portfolios.append(portfolio)
        memberships.append({
            entry.get("candidate_key") or entry.get("evaluation_key")
            or entry.get("simulation_owner_id") or key for key, entry in selected.items()
        })
        rows.append(row)
    if len(portfolios) == 2:
        correlation, days, _ = compute_overlap_correlation(*portfolios)
        for row in rows:
            row["final_is"].update(pnl_correlation=correlation, overlap_days=days)
    return {
        "rows": rows, "shortlist_overlap": len(set.intersection(*memberships)) if len(memberships) == 2 else 0,
        "fresh_received_total": total, "provisional": provisional, "exploratory": exploratory,
    }


def _check_tolerance(tolerance: float) -> None:
    if _finite(tolerance) is None or tolerance < 0:
        raise ValueError("pilot_sharpe_tolerance must be finite and nonnegative")


def evaluate_pilot_gate(
    pilot_scopes: list[_Record] | None = None, *, pilot_sharpe_tolerance: float = 0.05
) -> _Record:
    """Evaluate SC-007 from authorized, paired live pilot summaries and their locked budgets."""
    _check_tolerance(pilot_sharpe_tolerance)
    scopes = pilot_scopes or []
    scope_ids = sorted({scope["scope_id"] for scope in scopes if scope.get("scope_id")})
    result = {"decision": "not_run", "scope_ids": scope_ids, "reason": "no_live_pilot", "pending_checks": 0}
    if not scopes:
        return result

    distinct_profiles: set[str] = set()
    distinct_pools: set[str] = set()
    complete = True
    improvement = True
    for scope in scopes:
        comparison = scope.get("comparison") or {}
        rows = comparison.get("rows") or []
        result["pending_checks"] += scope.get(
            "pending_checks", sum(max(row.get("pending", 0), row.get("shortlist_pending", 0)) for row in rows)
        )
        if (
            _enum(scope.get("execution_mode")) != "LIVE"
            or not (scope.get("live_confirmed_at") or scope.get("live_authorized") is True)
            or _enum(scope.get("design")) != "CONTROLLED_AB"
            or scope.get("exploratory")
            or comparison.get("exploratory")
            or comparison.get("provisional", True)
            or len(rows) != 2
        ):
            complete = False
            continue
        control = next((row for row in rows if row["arm_id"] == scope.get("baseline_arm_id")
                        or _enum(row.get("role")) == "CONTROL"), None)
        if control is None:
            complete = False
            continue
        treatment = next(row for row in rows if row is not control)
        budgets = scope.get("brain_sim_cap_by_arm") or {}
        control_cap, treatment_cap = budgets.get(control["arm_id"]), budgets.get(treatment["arm_id"])
        if control_cap is None and treatment_cap is None:
            same_budget = scope.get("same_budget") is True
        else:
            same_budget = control_cap == treatment_cap and (_finite(control_cap) or 0) > 0
        rates = [_finite(row.get("pass_per_100_fresh")) for row in (control, treatment)]
        finals = [row.get("final_is") or {} for row in (control, treatment)]
        sharpes = [_finite(final.get("median_sharpe")) for final in finals]
        if (not same_budget or any((_finite(row.get("fresh_credit")) or 0) <= 0 for row in rows)
                or any(final.get("missing") or not final.get("covered") for final in finals)
                or None in rates or None in sharpes):
            complete = False
            continue
        control_rate, treatment_rate = rates
        control_sharpe, treatment_sharpe = sharpes
        assert control_rate is not None and treatment_rate is not None
        assert control_sharpe is not None and treatment_sharpe is not None
        control_credit = control.get("fresh_pass_credit", control_rate * control["fresh_credit"] / 100)
        treatment_credit = treatment.get("fresh_pass_credit", treatment_rate * treatment["fresh_credit"] / 100)
        improvement &= (treatment_rate > control_rate and treatment_credit > control_credit
                        and treatment_sharpe >= control_sharpe - pilot_sharpe_tolerance)
        if scope.get("profile_key"):
            distinct_profiles.add(scope["profile_key"])
        if scope.get("pool_id"):
            distinct_pools.add(scope["pool_id"])
    if not complete or result["pending_checks"] or max(len(distinct_profiles), len(distinct_pools)) < 2:
        result.update(decision="insufficient_data", reason="incomplete_paired_live_evidence")
    elif improvement:
        result.update(decision="recommend_change", reason="higher_fresh_pass_rate_within_final_sharpe_tolerance")
    else:
        result.update(decision="keep_default", reason="pilot_criteria_not_met")
    return result
