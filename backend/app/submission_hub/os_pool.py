"""Normalize submitted OS evidence and calculate local PnL correlations."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from math import isfinite
from statistics import correlation
from typing import Any, Literal, TypedDict


Pair = tuple[str, str]
PairStatus = Literal["OK", "MISSING", "UNKNOWN"]


class DailyIncrements(TypedDict):
    status: PairStatus
    reason: str | None
    kind: str
    calendar_dates: list[str]
    records: list[tuple[str, float]]
    missing_dates: list[str]
    increments: dict[Pair, float]
    window_start: str | None
    window_end: str | None


class PairwiseCorrelation(TypedDict):
    status: PairStatus
    value: float | None
    abs_value: float | None
    overlap_days: int
    reason: str | None


def normalize_region(region: str) -> str:
    """Return the uppercase three-letter scope code."""
    if not isinstance(region, str) or not re.fullmatch(r"[A-Za-z]{3}", region.strip()):
        raise ValueError("region must be a three-letter code")
    return region.strip().upper()


def compute_snapshot_freshness(
    as_of: datetime, ttl_hours: int = 24, now: datetime | None = None,
) -> dict[str, float | int | bool | datetime]:
    if type(ttl_hours) is not int or ttl_hours <= 0:
        raise ValueError("ttl_hours must be a positive integer")
    as_of = as_of if as_of.utcoffset() is not None else as_of.replace(tzinfo=timezone.utc)
    now = now if now is not None else datetime.now(timezone.utc)
    now = now if now.utcoffset() is not None else now.replace(tzinfo=timezone.utc)
    as_of = as_of.astimezone(timezone.utc)
    now = now.astimezone(timezone.utc)
    expires_at = as_of + timedelta(hours=ttl_hours)
    age_seconds = (now - as_of).total_seconds()
    return {
        "age_seconds": age_seconds, "age_hours": age_seconds / 3600,
        "ttl_hours": ttl_hours, "expired": now >= expires_at, "expires_at": expires_at,
    }


def _date_key(value: Any) -> str:
    if isinstance(value, datetime):
        return (value.astimezone(timezone.utc) if value.utcoffset() is not None else value).date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        return _date_key(datetime.fromisoformat(value))
    raise ValueError("Invalid trading date")


def _pnl_rows(entry: dict[str, Any]) -> tuple[str, Iterable[Any]]:
    kind = entry.get("kind", entry.get("series_type", entry.get("type")))
    payload = entry.get("recordset", entry)
    for explicit_kind in ("daily", "cumulative"):
        if explicit_kind in entry:
            if kind is not None and kind != explicit_kind:
                raise ValueError("Conflicting PnL kinds")
            kind, payload = explicit_kind, entry[explicit_kind]
    if kind not in (None, "daily", "cumulative"):
        raise ValueError("Unknown PnL kind")
    if not isinstance(payload, dict):
        return kind or "cumulative", payload
    if "dates" in payload and "values" in payload:
        return kind or "cumulative", zip(payload["dates"], payload["values"], strict=True)
    if ("daily" in entry or "cumulative" in entry) and not {"records", "schema", "points"} & payload.keys():
        return kind or "cumulative", payload.items()

    rows = payload.get("records", payload.get("points", ()))
    columns = [column["name"].lower() for column in payload.get("schema", {}).get("properties", ())]
    if not columns:
        return kind or "cumulative", rows
    daily_names = ("dailypnl", "daily_pnl")
    kind = kind or ("daily" if any(name in columns for name in daily_names) else "cumulative")
    value_names = (*daily_names, "pnl", "value") if kind == "daily" else ("cumulativepnl", "cumulative_pnl", "pnl", "value")
    date_index = columns.index("date")
    value_name = next((name for name in value_names if name in columns), None)
    if value_name is None:
        raise ValueError("No PnL column")
    value_index = columns.index(value_name)
    return kind, (row if isinstance(row, dict) else (row[date_index], row[value_index]) for row in rows)


def daily_increments_from_series(
    pnl_entry: dict[str, Any], calendar_dates: list[str] | None = None,
) -> DailyIncrements:
    """Normalize a recordset against an explicit calendar, retaining exact date pairs."""
    result: DailyIncrements = {
        "status": "MISSING", "reason": "PNL_MISSING", "kind": "cumulative",
        "records": [], "calendar_dates": [], "missing_dates": [], "increments": {},
        "window_start": None, "window_end": None,
    }
    if (not pnl_entry or pnl_entry.get("missing") is True or pnl_entry.get("verified") is False
            or pnl_entry.get("error") or pnl_entry.get("error_code")):
        return result

    metadata = [pnl_entry, *(pnl_entry.get(key) for key in ("metadata", "manifest", "recordset", "cumulative", "daily"))]
    manifests = [item for item in metadata if isinstance(item, dict)]
    if calendar_dates is None:
        for manifest in manifests:
            calendar_dates = manifest.get("verified_trading_dates")
            if calendar_dates is None and manifest.get("calendar_verified") is not False:
                calendar_dates = manifest.get("calendar_dates", manifest.get("trading_dates"))
            if calendar_dates is not None:
                break
    if pnl_entry.get("calendar_verified") is False:
        calendar_dates = None

    values: dict[str, float] = {}
    missing: set[str] = set()
    try:
        result["kind"], rows = _pnl_rows(pnl_entry)
        for manifest in manifests:
            for key in ("missing_dates", "missing_trading_dates"):
                missing.update(_date_key(day) for day in manifest.get(key, ()))
        for row in rows:
            if isinstance(row, dict):
                day = _date_key(row["date"])
                raw = next((row[key] for key in ("value", "pnl", "dailyPnl", "daily_pnl", "cumulativePnl", "cumulative_pnl") if key in row), None)
                if row.get("missing") is True or row.get("verified") is False:
                    missing.add(day)
                    continue
            else:
                raw_day, raw = row
                day = _date_key(raw_day)
            if raw is None:
                missing.add(day)
                continue
            value = float(raw)
            if isinstance(raw, bool) or not isfinite(value):
                return {**result, "status": "UNKNOWN", "reason": "INVALID_PNL_VALUE"}
            if day in values and values[day] != value:
                return {**result, "status": "UNKNOWN", "reason": "CONFLICTING_PNL_DATE"}
            values[day] = value
    except (IndexError, KeyError, OverflowError, TypeError, ValueError):
        return {**result, "status": "UNKNOWN", "reason": "INVALID_PNL_RECORD"}

    for day in missing:
        values.pop(day, None)
    result["records"] = sorted(values.items())
    result["missing_dates"] = sorted(missing)
    if not values:
        return result
    if not calendar_dates:
        return {**result, "reason": "TRADING_CALENDAR_MISSING"}
    try:
        if not isinstance(calendar_dates, (list, tuple)):
            raise ValueError("Expected a sequence of dates")
        calendar = sorted({_date_key(day) for day in calendar_dates})
    except (OverflowError, TypeError, ValueError):
        return {**result, "status": "UNKNOWN", "reason": "INVALID_TRADING_CALENDAR"}
    result["calendar_dates"] = calendar
    if values.keys() - set(calendar):
        return {**result, "status": "UNKNOWN", "reason": "PNL_DATE_OUTSIDE_CALENDAR"}

    try:
        for key in ("window_start", "window_end"):
            raw_bound = next((item[key] for item in manifests if item.get(key) is not None), None)
            bound = _date_key(raw_bound) if raw_bound is not None else None
            if key == "window_start":
                result["window_start"] = bound
            else:
                result["window_end"] = bound
        first = result["window_start"] or min(values)
        last = result["window_end"] or max(values)
        if first > last:
            raise ValueError("Inverted PnL window")
    except (OverflowError, TypeError, ValueError):
        return {**result, "status": "UNKNOWN", "reason": "INVALID_PNL_WINDOW"}
    result["missing_dates"] = [day for day in calendar if first <= day <= last and day not in values]
    daily = result["kind"] == "daily"
    increments: dict[Pair, float] = {}
    for previous, current in zip(calendar, calendar[1:]):
        if not first <= current <= last:
            continue
        if current not in values or (not daily and previous not in values):
            continue
        value = values[current] if daily else values[current] - values[previous]
        if not isfinite(value):
            return {**result, "status": "UNKNOWN", "reason": "NONFINITE_DAILY_INCREMENT"}
        increments[previous, current] = value
    if not increments:
        return {**result, "status": "UNKNOWN", "reason": "NO_VERIFIED_DAILY_INCREMENTS"}
    return {**result, "status": "OK", "reason": None, "increments": increments}


def _normalized_series(series: dict[str, Any]) -> DailyIncrements:
    if "increments" in series and "status" in series:
        return series
    if series.get("status") in ("MISSING", "UNKNOWN") and series.get("reason"):
        return {**daily_increments_from_series({}), "status": series["status"], "reason": series["reason"]}
    return daily_increments_from_series(series)


def _scaled(values: list[float]) -> list[float]:
    # Center at the first observation before scaling to preserve small changes.
    offsets = [value - values[0] for value in values]
    if not all(map(isfinite, offsets)):
        offsets = [value / 2 - values[0] / 2 for value in values]
    scale = max(map(abs, offsets))
    return [offset / scale for offset in offsets] if scale else offsets


def compute_pairwise_daily_corr(
    series_a: dict[str, Any], series_b: dict[str, Any], *, min_pairs: int = 2,
) -> PairwiseCorrelation:
    if type(min_pairs) is not int or min_pairs < 2:
        raise ValueError("min_pairs must be an integer of at least two")
    a, b = _normalized_series(series_a), _normalized_series(series_b)
    x, y = a["increments"], b["increments"]
    pairs = sorted(x.keys() & y.keys())
    empty: PairwiseCorrelation = {
        "status": "UNKNOWN", "value": None, "abs_value": None,
        "overlap_days": len(pairs), "reason": "INSUFFICIENT_OVERLAP",
    }
    for status in ("MISSING", "UNKNOWN"):
        failed = next((item for item in (a, b) if item["status"] == status), None)
        if failed is not None:
            return {**empty, "status": failed["status"], "reason": failed["reason"]}
    if len(pairs) < min_pairs:
        return empty
    left, right = [x[key] for key in pairs], [y[key] for key in pairs]
    if not all(map(isfinite, left + right)):
        return {**empty, "reason": "INVALID_PNL_VALUE"}
    if min(left) == max(left) or min(right) == max(right):
        return {**empty, "reason": "FLAT_PNL"}
    value = max(-1.0, min(1.0, correlation(_scaled(left), _scaled(right))))
    return {**empty, "status": "OK", "value": value, "abs_value": abs(value), "reason": None}


def _alpha_rows(payload: dict[str, Any]) -> Any:
    for key in ("alphas", "results", "rows", "items"):
        if key in payload:
            return payload[key]
    return None


def _track_evidence(alpha: dict[str, Any]) -> tuple[str | None, bool]:
    track = alpha.get("verified_track") or alpha.get("submitted_track", alpha.get("track"))
    if track is None and alpha.get("pyramid_verified") is True:
        track = alpha.get("pyramid")
    track = {"PP": "POWER_POOL", "POWERPOOL": "POWER_POOL", "ATOM": "ATOM", "REGULAR": "REGULAR"}.get(
        track.upper().replace("_", "").replace(" ", "") if isinstance(track, str) else "",
    )
    verified = (
        track is not None and alpha.get("track_verified") is not False
        and alpha.get("pyramid_verified") is not False
        and (alpha.get("track_verified") is True or alpha.get("pyramid_verified") is True
             or bool(alpha.get("verified_track")))
    )
    return track, verified


def build_os_pool_payload(
    account_id: str, region: str, pages_result: dict[str, Any], pnl_by_id: dict[str, Any], *,
    calendar_dates: list[str] | None = None,
) -> dict[str, Any]:
    """Build a deterministic, JSON-compatible snapshot from scoped page evidence."""
    if not isinstance(account_id, str) or not account_id.strip():
        raise ValueError("account_id must be nonempty")
    region = normalize_region(region)
    reasons: set[str] = set()
    pages = pages_result.get("pages")
    rows = _alpha_rows(pages_result)
    pagination_complete = (
        pages_result.get("pagination_complete", pages_result.get("complete")) is True
        or pages_result.get("status") == "COMPLETE"
    )
    if (pages_result.get("pagination_complete", pages_result.get("complete")) is False
            or pages_result.get("status") in {"PARTIAL", "ERROR"}):
        pagination_complete = False
    if any(pages_result.get(key) for key in ("error", "error_code", "errors", "next")):
        pagination_complete = False
    if isinstance(pages, list):
        if not all(isinstance(page, dict) and isinstance(_alpha_rows(page), list) for page in pages):
            pagination_complete = False
        elif rows is None:
            rows = [row for page in pages for row in _alpha_rows(page)]
        if any(
            isinstance(page, dict) and any(page.get(key) for key in ("error", "error_code", "errors"))
            for page in pages
        ):
            pagination_complete = False
        if pages and isinstance(pages[-1], dict) and pages[-1].get("next"):
            pagination_complete = False
    if not isinstance(rows, list):
        pagination_complete, rows = False, []
    reported_count = pages_result.get("count")
    if type(reported_count) is int and len(rows) < reported_count:
        pagination_complete = False
    if not pagination_complete:
        reasons.add("PAGINATION_INCOMPLETE")

    foreign_accounts = wrong_regions = 0
    alphas: dict[str, dict[str, Any]] = {}
    conflicts: set[str] = set()
    out_of_scope: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            reasons.add("INVALID_ALPHA_RECORD")
            continue
        if row.get("stage") != "OS":
            continue
        alpha_id = row.get("alpha_id", row.get("id"))
        settings = row.get("settings")
        row_region = row.get("region", settings.get("region") if isinstance(settings, dict) else None)
        foreign = row.get("account_id") != account_id
        wrong_region = row_region != region
        foreign_accounts += foreign
        wrong_regions += wrong_region
        if foreign or wrong_region:
            if isinstance(alpha_id, str):
                out_of_scope.add(alpha_id)
            if not row.get("account_id") or not row_region:
                reasons.add("ALPHA_SCOPE_UNVERIFIED")
            continue
        if not isinstance(alpha_id, str) or not alpha_id.strip():
            reasons.add("ALPHA_ID_MISSING")
            continue
        track, verified = _track_evidence(row)
        alpha = {
            "alpha_id": alpha_id, "stage": "OS", "account_id": account_id, "region": region,
            "submitted_track": track, "track_verified": verified,
            "pyramid": row.get("pyramid"), "source": row.get("source", pages_result.get("source", "LIVE")),
        }
        if alpha_id in alphas and alphas[alpha_id] != alpha:
            conflicts.add(alpha_id)
        else:
            alphas[alpha_id] = alpha

    conflicts.update(alphas.keys() & out_of_scope)
    for alpha_id in conflicts:
        alphas[alpha_id].update(
            submitted_track=None, track_verified=False, pyramid=None, source=pages_result.get("source", "LIVE"),
        )
    if conflicts:
        reasons.add("CONFLICTING_ALPHA_RECORDS")

    pnl: dict[str, Any] = {}
    pnl_issues: dict[str, str] = {}
    missing_tracks = sorted(alpha_id for alpha_id, alpha in alphas.items() if not alpha["track_verified"])
    if missing_tracks:
        reasons.add("TRACK_METADATA_UNVERIFIED")
    for alpha_id in sorted(alphas):
        entry = pnl_by_id.get(alpha_id)
        normalized = daily_increments_from_series(entry if isinstance(entry, dict) else {}, calendar_dates)
        pnl[alpha_id] = {key: value for key, value in normalized.items() if key != "increments"}
        if isinstance(entry, dict):
            for key in ("source", "as_of"):
                if key in entry:
                    value = entry[key]
                    pnl[alpha_id][key] = value.isoformat() if isinstance(value, (date, datetime)) else value
        reason = normalized["reason"]
        if reason is None and normalized["missing_dates"]:
            reason = "TRADING_DATES_MISSING"
        if reason is not None:
            pnl_issues[alpha_id] = reason
            reasons.add(reason)

    as_of = pages_result.get("as_of")
    payload = {
        "account_id": account_id, "region": region,
        "as_of": as_of.isoformat() if isinstance(as_of, datetime) else as_of,
        "ttl_hours": pages_result.get("ttl_hours", 24), "source": pages_result.get("source", "LIVE"),
        "status": "PARTIAL" if reasons else "COMPLETE",
        "alphas_json": [alphas[key] for key in sorted(alphas)], "pnl_json": pnl,
        "coverage_json": {
            "pagination_complete": pagination_complete,
            "pages_fetched": pages_result.get("pages_fetched", len(pages) if isinstance(pages, list) else pages),
            "foreign_account_skipped": foreign_accounts, "wrong_region_skipped": wrong_regions,
            "missing_track_alpha_ids": missing_tracks, "conflicting_alpha_ids": sorted(conflicts),
            "pnl_issues_by_alpha_id": pnl_issues, "reasons": sorted(reasons),
        },
    }
    payload["snapshot_hash"] = sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()
    return payload


def _aggregate(
    pairs: dict[str, PairwiseCorrelation], *, membership_incomplete: bool,
    candidate: DailyIncrements, comparators: dict[str, DailyIncrements],
) -> dict[str, Any]:
    missing = sum(pair["status"] == "MISSING" for pair in pairs.values())
    unknown = sum(pair["status"] == "UNKNOWN" for pair in pairs.values())
    observed = {alpha_id: pair for alpha_id, pair in pairs.items() if pair["abs_value"] is not None}
    matched = min(observed, key=lambda key: (-(observed[key]["abs_value"] or 0.0), key), default=None)
    best = observed.get(matched) if matched is not None else None

    if missing:
        status = "MISSING"
    elif unknown or membership_incomplete:
        status = "UNKNOWN"
    elif not pairs:
        status = "NO_COMPARATORS"
    else:
        status = "OK"
    overlap = sorted(candidate["increments"].keys() & comparators[matched]["increments"].keys()) if matched else []
    return {
        "source": "local_os_pnl", "matched_alpha_id": matched, "status": status,
        "signed_value": best["value"] if best and status == "OK" else None,
        "abs_value": best["abs_value"] if best and status == "OK" else None,
        "observed_max_abs": best["abs_value"] if best else None,
        "overlap_days": best["overlap_days"] if best else 0,
        "period": [overlap[0][0], overlap[-1][1]] if overlap else None,
        "comparator_count": len(pairs), "missing_comparators": missing,
        "unknown_comparators": unknown, "computed_comparators": len(observed),
        "membership_incomplete": membership_incomplete, "brain_corr_calls": 0,
    }


def compute_local_os_correlations(
    candidate_pnl: dict[str, Any], os_snapshot: dict[str, Any], *, candidate_alpha_id: str | None = None,
) -> dict[str, Any]:
    """Compare against OS membership and the verified Power Pool subset."""
    candidate = _normalized_series(candidate_pnl)
    coverage = os_snapshot.get("coverage_json", {})
    reasons = set(coverage.get("reasons", ()))
    incomplete = coverage.get("pagination_complete") is False or bool(
        reasons & {"ALPHA_SCOPE_UNVERIFIED", "INVALID_ALPHA_RECORD", "ALPHA_ID_MISSING", "CONFLICTING_ALPHA_RECORDS"},
    ) or (os_snapshot.get("status") == "PARTIAL" and not reasons)
    alphas = os_snapshot.get("alphas_json", [])
    pnl_by_id = os_snapshot.get("pnl_json", {})
    comparators: dict[str, DailyIncrements] = {}
    pairs: dict[str, PairwiseCorrelation] = {}
    pp_pairs: dict[str, PairwiseCorrelation] = {}
    pp_membership_unknown = False
    for alpha in alphas:
        alpha_id = alpha.get("alpha_id", alpha.get("id"))
        if not isinstance(alpha_id, str) or alpha_id == candidate_alpha_id:
            continue
        if alpha.get("stage", "OS") != "OS":
            continue
        series = _normalized_series(pnl_by_id.get(alpha_id) or {})
        comparators[alpha_id] = series
        pairs[alpha_id] = compute_pairwise_daily_corr(candidate, series)
        track, verified = _track_evidence(alpha)
        if not verified:
            pp_membership_unknown = True
        elif track == "POWER_POOL":
            pp_pairs[alpha_id] = pairs[alpha_id]
    return {
        "local_self_corr": _aggregate(pairs, membership_incomplete=incomplete, candidate=candidate, comparators=comparators),
        "local_pp_corr": _aggregate(pp_pairs, membership_incomplete=incomplete or pp_membership_unknown, candidate=candidate, comparators=comparators),
        "brain_corr_calls": 0,
    }
