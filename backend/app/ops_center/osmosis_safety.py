"""Pure Spec 027 Osmosis ordering, lock-cycle and SPC preview calculations."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ORDER_VERSION = "027-osmosis-order-v1"
_CAP = 100_000
_ZONE = "America/New_York"
_FALLBACK = "US_EASTERN_POST_2007_V1"
_FALLBACK_YEARS = range(2007, 2031)
_STANDARD = timezone(timedelta(hours=-5))
_DAYLIGHT = timezone(timedelta(hours=-4))


def _valid_points(points):
    return points is None or (type(points) is int and points >= 0)


def order_changes(before, target, *, native_cap=_CAP, protected=(), unwritable=(), minimums=None,
                  scope_verified=True):
    """Order changes over the entire verified scope, including non-writable holdings.

    Maps contain native integer points or verified native nulls. Native rule
    validation stays with the source; supplied per-alpha minimums apply to the final plan.
    """
    result = dict(order_version=ORDER_VERSION, status="INCOMPLETE", reasons=[], order_changes=[],
                  total_before=None, total_after_reductions=None, total_target=None, effective_cap=None,
                  protected_points=None, brain_calls=0)
    if (scope_verified is not True or not isinstance(before, Mapping) or not isinstance(target, Mapping)
            or type(native_cap) is not int or native_cap <= 0
            or any(not isinstance(key, str) or not key for key in (*before, *target))
            or not all(map(_valid_points, (*before.values(), *target.values())))):
        return {**result, "reasons": ["SCOPE_POINTS_OR_CAP_UNVERIFIED"]}
    cap = min(_CAP, native_cap)
    if before.keys() != target.keys():
        return {**result, "status": "INVALID", "reasons": ["SCOPE_MEMBERSHIP_MISMATCH"], "effective_cap": cap}
    protected = set(protected)
    frozen = protected | set(unwritable)
    minimums = {} if minimums is None else minimums
    if (not isinstance(minimums, Mapping) or not (frozen | minimums.keys()) <= before.keys()
            or any(type(value) is not int or value < 0 for value in minimums.values())):
        return {**result, "reasons": ["SCOPE_RULES_UNVERIFIED"], "effective_cap": cap}
    total_before = sum(points or 0 for points in before.values())
    total_target = sum(points or 0 for points in target.values())
    result.update(total_before=total_before, total_target=total_target, effective_cap=cap,
                  protected_points=sum(before[key] or 0 for key in protected))
    reasons = []
    if any(before[key] != target[key] for key in frozen):
        reasons.append("PROTECTED_OR_UNWRITABLE_CHANGE")
    if any((target[key] or 0) < minimum for key, minimum in minimums.items()):
        reasons.append("FINAL_MINIMUM_VIOLATED")
    if max(total_before, total_target) > cap:
        reasons.append("SCOPE_CAP_EXCEEDED")
    if reasons:
        return {**result, "status": "INVALID", "reasons": reasons}
    reductions, increases = [], []
    for key in sorted(before):
        old, new = before[key], target[key]
        if old != new:
            phase = reductions if new is None or (new or 0) < (old or 0) else increases
            phase.append(key)
    subtotal = total_before
    for phase, keys in (("REDUCTION", reductions), ("INCREASE", increases)):
        for key in keys:
            old, new = before[key], target[key]
            after = subtotal - (old or 0) + (new or 0)
            if not 0 <= after <= cap:
                return {**result, "status": "INVALID", "reasons": ["INTERMEDIATE_CAP_VIOLATION"]}
            result["order_changes"].append(dict(alpha_id=key, phase=phase, before_points=old, target_points=new,
                                                total_before=subtotal, total_after=after))
            subtotal = after
        if phase == "REDUCTION":
            result["total_after_reductions"] = subtotal
    return {**result, "status": "VALID"}


def preview_order(region, scope_key, plan, *, clock, holding_job=None):
    """Build a scoped preview from a locally verified sealed 023 plan projection."""
    if (plan.get("verified") is not True or not _matches_scope(region, scope_key)
            or plan.get("scope_key") != scope_key or not _identifier(plan.get("plan_ref"))
            or not _identifier(plan.get("plan_hash"))):
        return {**order_changes(None, None), "region": region, "scope_key": scope_key,
                "reasons": ["PLAN_SCOPE_OR_SEAL_UNVERIFIED"], "lock": None}
    ordered = order_changes(plan.get("before"), plan.get("target"), native_cap=plan.get("native_cap"),
                            protected=plan.get("protected", ()), unwritable=plan.get("unwritable", ()),
                            minimums=plan.get("minimums"), scope_verified=plan.get("scope_verified"))
    lock = lock_status(clock, region=region, scope_key=scope_key, holding_job=holding_job)
    if lock["reason"] and ordered["status"] == "VALID":
        ordered.update(status="INCOMPLETE", reasons=[lock["reason"]])
    return {**ordered, "region": region, "scope_key": scope_key, "action": plan.get("action"),
            "plan_ref": plan["plan_ref"], "plan_hash": plan["plan_hash"], "lock": lock}


def _identifier(value):
    return isinstance(value, str) and bool(value.strip())


def _matches_scope(region, scope_key):
    return (isinstance(region, str) and isinstance(scope_key, str)
            and re.fullmatch(r"[A-Z0-9_]+/D(?:0|[1-9][0-9]*)", scope_key) is not None
            and scope_key.split("/")[0] == region)


def _nth_sunday(year, month, n):
    first = date(year, month, 1)
    return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))


def _fallback_offset(utc):
    year = utc.year
    # A UTC instant just after Jan 1 midnight can still be in the previous local year.
    if utc.month == 1 and utc.day == 1 and utc.hour < 5:
        year -= 1
    if year not in _FALLBACK_YEARS:
        raise ValueError("Eastern fallback year unavailable.")
    start = datetime.combine(_nth_sunday(year, 3, 2), time(7), timezone.utc)
    end = datetime.combine(_nth_sunday(year, 11, 1), time(6), timezone.utc)
    return _DAYLIGHT if start <= utc < end else _STANDARD


def _fallback_lock(day):
    if day.year not in _FALLBACK_YEARS:
        raise ValueError("Eastern fallback year unavailable.")
    # The lock wall time is unambiguous and after the transition on both Sundays.
    summer = _nth_sunday(day.year, 3, 2) <= day < _nth_sunday(day.year, 11, 1)
    return datetime.combine(day, time(23, 59), _DAYLIGHT if summer else _STANDARD)


def _utc_iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def lock_status(clock, *, region=None, scope_key=None, holding_job=None):
    """Project the next cycle from an injected aware instant or clock callable."""
    now = clock() if callable(clock) else clock
    result = dict(region=region, scope_key=scope_key, observed_at=None, timezone=_ZONE, timezone_source=None,
                  next_lock_local=None, next_lock_utc=None, remaining_seconds=None, warning_under_six_hours=None,
                  effective_date=None, holding_job=holding_job, reason=None, brain_calls=0)
    if not isinstance(now, datetime) or now.utcoffset() is None:
        return {**result, "reason": "CLOCK_INSTANT_UNVERIFIED"}
    utc = now.astimezone(timezone.utc)
    result["observed_at"] = _utc_iso(utc)
    if (region is not None or scope_key is not None) and not _matches_scope(region, scope_key):
        return {**result, "reason": "INVALID_SCOPE"}
    try:
        zone = ZoneInfo(_ZONE)
    except ZoneInfoNotFoundError:
        zone = None
    result["timezone_source"] = "ZONEINFO" if zone is not None else _FALLBACK
    try:
        local = utc.astimezone(zone if zone is not None else _fallback_offset(utc))
        day = local.date() + timedelta(days=(6 - local.weekday()) % 7)
        if day == local.date() and local.time() >= time(23, 59):
            day += timedelta(days=7)
        lock = datetime.combine(day, time(23, 59), zone) if zone is not None else _fallback_lock(day)
        seconds = (lock.astimezone(timezone.utc) - utc).total_seconds()
        effective = day + timedelta(days=8)
    except (ValueError, OverflowError):
        return {**result, "reason": "TIMEZONE_COVERAGE_UNAVAILABLE"}
    return {**result, "next_lock_local": lock.isoformat(timespec="microseconds"), "next_lock_utc": _utc_iso(lock),
            "remaining_seconds": seconds, "warning_under_six_hours": seconds < 6 * 3600,
            "effective_date": effective.isoformat()}


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def preview_spc_weight(entry, target_weight, unit, *, region, entry_id):
    """Dry-run a requested weight against the exact verified submitted entry."""
    result = dict(region=region, entry_id=entry_id, as_of=None, source=None, before_weight=None,
                  target_weight=target_weight if _finite(target_weight) else None, unit=unit if _identifier(unit) else None,
                  minimum_weight=None, maximum_weight=None, prompt=None, model=None, frequency=None,
                  withdrawal_intent=False, status="INCOMPLETE", reasons=[], brain_calls=0)
    if (not isinstance(entry, Mapping) or entry.get("verified") is not True or entry.get("submitted") is not True
            or not _identifier(entry_id) or not _identifier(region)
            or entry.get("entry_id") != entry_id or entry.get("region") != region):
        return {**result, "reasons": ["SUBMITTED_ENTRY_UNVERIFIED"]}
    result.update({key: entry.get(key) for key in ("as_of", "source", "prompt", "model", "frequency")})
    missing = ["IMMUTABLE_ENTRY_FIELDS_MISSING"] if not all(
        key in entry for key in ("prompt", "model", "frequency")
    ) else []
    for key in ("before_weight", "minimum_weight", "maximum_weight"):
        if _finite(entry.get(key)):
            result[key] = entry[key]
        else:
            missing.append(f"{key.upper()}_UNAVAILABLE")
    if not _identifier(entry.get("unit")):
        missing.append("WEIGHT_UNIT_UNAVAILABLE")
    invalid = []
    if not _finite(target_weight):
        invalid.append("INVALID_TARGET_WEIGHT")
    if _identifier(entry.get("unit")) and unit != entry["unit"]:
        invalid.append("WEIGHT_UNIT_MISMATCH")
    if not missing:
        lower, upper = result["minimum_weight"], result["maximum_weight"]
        if lower > upper or not lower <= result["before_weight"] <= upper:
            invalid.append("INVALID_SUBMITTED_WEIGHT_DOMAIN")
        elif _finite(target_weight) and not lower <= target_weight <= upper:
            invalid.append("TARGET_WEIGHT_OUT_OF_DOMAIN")
    status = "INVALID" if invalid else "INCOMPLETE" if missing else "VALID"
    return {**result, "status": status, "reasons": [*missing, *invalid],
            "withdrawal_intent": status == "VALID" and target_weight == 0}
