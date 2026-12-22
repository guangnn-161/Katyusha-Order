"""Pure scan reconciliation and Train-only quality selection for Osmosis."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from itertools import combinations
import json
from math import isfinite, sqrt, tanh
from numbers import Real
import re
from typing import Any

import numpy as np


__all__ = [
    "DEFAULT_CLUSTER_THRESHOLD",
    "QualityTier",
    "RELAXED_TIER",
    "STRICT_TIER",
    "build_correlation_clusters",
    "compute_drawdown_overlap",
    "compute_pairwise_correlations",
    "merge_hidden_visible_scans",
    "normalize_scope_key",
    "resolve_policy_sets",
    "score_train_quality",
    "select_candidates",
    "tokenize_code_signature",
]

Record = dict[str, Any]
EPSILON = 1e-12
DEFAULT_CLUSTER_THRESHOLD = 0.60
_ALPHA_TYPES = {"REGULAR", "SUPER"}
_SUBMITTED_STATUSES = {"ACTIVE", "SUBMITTED"}
_GROUP_KEYS = ("dataset", "dataset_tags", "neutralization", "family", "primary_field")
_SCOPE = re.compile(r"([A-Z][A-Z0-9]*)/D([0-9]+)", re.ASCII | re.IGNORECASE)
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


@dataclass(frozen=True, slots=True)
class QualityTier:
    decay_max: float
    stability_min: float
    consistency_min: float
    correlation_max: float
    drawdown_max: float


STRICT_TIER = QualityTier(0.30, 0.50, 0.50, 0.70, 0.60)
RELAXED_TIER = QualityTier(0.60, 0.25, 0.25, 0.85, 0.80)


def normalize_scope_key(scope_key: str) -> str:
    """Return canonical REGION/D<delay> without assuming account-supported scopes."""
    match = _SCOPE.fullmatch(scope_key.strip()) if isinstance(scope_key, str) else None
    if match is None:
        raise ValueError(f"Invalid Osmosis scope: {scope_key!r}")
    region, delay = match.groups()
    return f"{region.upper()}/D{delay.lstrip('0') or '0'}"


def _scope_or_none(value: Any) -> str | None:
    try:
        return normalize_scope_key(value)
    except ValueError:
        return None


def _record(value: Any) -> Record:
    return value if isinstance(value, dict) else {}


def _upper(value: Any) -> str | None:
    return value.strip().upper() if isinstance(value, str) and value.strip() else None


def _code(row: Record, kind: str) -> str | None:
    value = row.get(f"code_{kind}", row.get(kind))
    if isinstance(value, dict):
        value = value.get("code")
    return value if isinstance(value, str) else None


def _check_records(value: Any) -> list[Record]:
    return [check for check in value if isinstance(check, dict)] if isinstance(value, list) else []


def _compensated_status(status: Any) -> str:
    status = _upper(status)
    if status in {"PASS", "FAIL"}:
        return status
    if status in {None, "MISSING"}:
        return "MISSING"
    return "PENDING"


def _eligibility(row: Record, alpha_type: str | None, status: str | None) -> tuple[Record, Record]:
    settings = _record(row.get("settings"))
    os_checks = _check_records(row.get("os_checks", _record(row.get("os")).get("checks")))
    native_checks = _check_records(row.get("checks")) + _check_records(
        _record(row.get("is")).get("checks")
    ) + os_checks
    def raw_result(check: Record) -> Any:
        return check.get("raw_status", check.get("result", check.get("status")))

    compensated_checks = [
        check for check in native_checks if _upper(check.get("name")) == "COMPENSATED_ALPHA"
    ]
    compensated = _record(row.get("compensated_check"))
    if not compensated and compensated_checks:
        compensated = compensated_checks[0]
    raw_status = raw_result(compensated)
    normalized_status = _compensated_status(raw_status)
    check = {
        "raw_status": raw_status,
        "normalized_status": normalized_status,
        "period": compensated.get("period"),
        "source": compensated.get("source", "platform" if compensated else None),
    }
    os_present = row.get("os_checks_present", bool(os_checks)) is True
    native_writable = row.get("writable") is True
    reasons = []
    if alpha_type not in _ALPHA_TYPES:
        reasons.append("UNSUPPORTED_ALPHA_TYPE")
    if status not in _SUBMITTED_STATUSES:
        reasons.append("NOT_SUBMITTED")
    if normalized_status != "PASS":
        reasons.append(f"COMPENSATED_ALPHA_{normalized_status}")
    contradictory = any(
        _compensated_status(raw_result(other)) != normalized_status or other.get("verified") is False
        for other in compensated_checks
    )
    if (contradictory or compensated.get("verified") is False or row.get("eligibility_verified") is False
            or (normalized_status == "PASS" and not check["source"])):
        reasons.append("COMPENSATED_ALPHA_UNVERIFIED")
    if not os_present:
        reasons.append("OS_CHECKS_MISSING")
    if not native_writable:
        reasons.append("NOT_WRITABLE")

    eligibility = {
        "alpha_type": alpha_type,
        "status": status,
        "compensated_check": check,
        "os_checks_present": os_present,
        "writable": not reasons,
        "compensated_eligible": not reasons,
        "eligibility_reasons": reasons,
        **{key: row.get(key, settings.get(key)) for key in _GROUP_KEYS},
        **{f"code_{kind}": _code(row, kind) for kind in ("regular", "selection", "combo")},
    }
    for key in (
        "investability", "investability_by_date", "investability_period",
        "os_is", "sr_os", "sr_is", "os_period", "is_period",
    ):
        if key in row:
            eligibility[key] = row[key]
    evidence = {
        "compensated_check": check,
        "compensated_verified": compensated.get("verified", row.get("eligibility_verified")),
        "os_checks_present": os_present,
        "os_checks": sorted(os_checks, key=lambda check: json.dumps(check, sort_keys=True)),
        "native_writable": row.get("writable"),
        "eligibility_reasons": reasons,
    }
    return eligibility, evidence


def merge_hidden_visible_scans(
    account_id: str, scope_key: str, visible_items: list[dict], hidden_items: list[dict],
) -> Record:
    """Reconcile scoped scan rows and retain both observations of any conflict."""
    scope = normalize_scope_key(scope_key)
    observations: dict[str, list[Record]] = {}
    skipped = {"foreign_account_skipped": 0, "out_of_scope_skipped": 0, "missing_alpha_id_skipped": 0}
    for hidden, rows in ((False, visible_items), (True, hidden_items)):
        for row in rows:
            settings = _record(row.get("settings"))
            raw_scope = row.get("scope_key")
            if "scope_key" not in row and "region" in settings and "delay" in settings:
                raw_scope = f"{settings['region']}/D{settings['delay']}"
            observed_scope = _scope_or_none(raw_scope)
            observed_account = row.get("account_id")
            alpha_id = row.get("alpha_id", row.get("id"))
            if observed_account != account_id:
                reason = "foreign_account_skipped"
            elif observed_scope != scope:
                reason = "out_of_scope_skipped"
            elif not isinstance(alpha_id, str) or not alpha_id:
                reason = "missing_alpha_id_skipped"
            else:
                reason = None
            if reason is not None:
                skipped[reason] += 1
            if not isinstance(alpha_id, str) or not alpha_id:
                continue

            alpha_type = _upper(row.get("alpha_type", row.get("type")))
            status = _upper(row.get("status"))
            points = row.get("osmosisPoints")
            if reason is None and points is not None and type(points) is not int:
                raise ValueError(f"Invalid native osmosisPoints for {alpha_id!r}: {points!r}")
            eligibility, evidence = _eligibility(row, alpha_type, status)
            state = {
                "alpha_id": alpha_id, "account_id": observed_account,
                "scope_key": observed_scope if observed_scope is not None else raw_scope,
                "alpha_type": alpha_type, "status": status,
                "points_present": "osmosisPoints" in row, "osmosis_points": points,
            }
            observations.setdefault(alpha_id, []).append({
                **state, "hidden": hidden, "eligibility": eligibility,
                "eligibility_evidence": evidence, "skip_reason": reason, "raw": row,
            })

    scope_state: dict[str, Record] = {}
    eligibility_by_id: dict[str, Record] = {}
    conflicts = []
    for alpha_id, rows in sorted(observations.items()):
        accepted = [row for row in rows if row["skip_reason"] is None]
        if not accepted:
            continue
        first = accepted[0]
        state_keys = (
            "alpha_id", "account_id", "scope_key", "alpha_type", "status",
            "points_present", "osmosis_points",
        )
        compare_keys = (*state_keys, "eligibility_evidence")
        has_conflict = False
        for left, right in combinations(rows, 2):
            if left["skip_reason"] is not None and right["skip_reason"] is not None:
                continue
            if left["hidden"] == right["hidden"] and (
                left["skip_reason"] is not None or right["skip_reason"] is not None
            ):
                continue
            mismatched = [key for key in compare_keys if left[key] != right[key]]
            if left["raw"].get("id", alpha_id) != right["raw"].get("id", alpha_id):
                mismatched.append("native_alpha_id")
            if mismatched:
                conflicts.append({
                    "alpha_id": alpha_id, "fields": mismatched,
                    "left": left, "right": right,
                })
                has_conflict = True
        scope_state[alpha_id] = {
            **{key: first[key] for key in state_keys},
            "type": first["alpha_type"],
            "hidden_sources": sorted({row["hidden"] for row in accepted}),
        }
        eligibility = first["eligibility"]
        if has_conflict:
            eligibility = {
                **eligibility, "writable": False, "compensated_eligible": False,
                "eligibility_reasons": [*eligibility["eligibility_reasons"], "SCAN_CONFLICT"],
            }
        eligibility_by_id[alpha_id] = eligibility

    coverage = {**skipped, "has_conflicts": bool(conflicts), "conflicts": conflicts}
    return deepcopy({
        "scope_state_json": scope_state,
        "eligibility_json": eligibility_by_id,
        "coverage_json": coverage,
        **coverage,
    })


def resolve_policy_sets(entries: list[dict], scope_key: str) -> Record:
    """Resolve one account's active scoped and global policies, giving PROTECT precedence."""
    scope = normalize_scope_key(scope_key)
    blacklist: dict[str, list[Record]] = {}
    protect: dict[str, list[Record]] = {}
    for entry in entries:
        entry_scope = entry.get("scope_key")
        if entry_scope != "*" and _scope_or_none(entry_scope) != scope:
            continue
        if entry.get("active", entry.get("is_active", True)) is not True:
            continue
        if _upper(entry.get("status")) not in {None, "ACTIVE"}:
            continue
        alpha_id = entry.get("alpha_id")
        kind = _upper(entry.get("policy_kind", entry.get("list_type", entry.get("type"))))
        if isinstance(alpha_id, str) and alpha_id:
            if kind == "BLACKLIST":
                blacklist.setdefault(alpha_id, []).append(entry)
            elif kind == "PROTECT":
                protect.setdefault(alpha_id, []).append(entry)

    overlap = blacklist.keys() & protect.keys()
    return {
        "blacklist_ids": sorted(blacklist.keys() - overlap),
        "protect_ids": sorted(protect),
        "policy_conflicts": [
            {
                "alpha_id": alpha_id, "code": "POLICY_CONFLICT", "winner": "PROTECT",
                "blacklist_entries": deepcopy(blacklist[alpha_id]),
                "protect_entries": deepcopy(protect[alpha_id]),
            }
            for alpha_id in sorted(overlap)
        ],
    }


_TOKEN = re.compile(
    r"""(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?|[A-Za-z_]\w*|"""
    r""""(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[=!<>]=|&&|\|\||\*\*|[+\-*/%^<>=!?:;,()[\]]""",
    re.ASCII,
)
_BINARY = {"+", "-", "*", "/", "%", "^", "**", "<", "<=", ">", ">=", "==", "!=", "&&", "||", "and", "or", "="}
_UNARY = {"+", "-", "!", "not"}


def _parse_signature(code: str) -> set[str]:
    tokens = []
    cursor = 0
    while cursor < len(code):
        if code[cursor].isspace():
            cursor += 1
            continue
        match = _TOKEN.match(code, cursor)
        if match is None:
            raise ValueError("Invalid expression token")
        tokens.append(match.group())
        cursor = match.end()

    def expression(index: int) -> int:
        index = operand(index)
        while index < len(tokens) and tokens[index] in _BINARY:
            index = operand(index + 1)
        if index < len(tokens) and tokens[index] == "?":
            index = expression(index + 1)
            if index == len(tokens) or tokens[index] != ":":
                raise ValueError("Incomplete conditional expression")
            index = expression(index + 1)
        return index

    def container(index: int, close: str, *, sequence: bool) -> int:
        if sequence and index < len(tokens) and tokens[index] == close:
            return index + 1
        index = expression(index)
        while sequence and index < len(tokens) and tokens[index] == ",":
            index = expression(index + 1)
        if index == len(tokens) or tokens[index] != close:
            raise ValueError("Unclosed expression")
        return index + 1

    def operand(index: int) -> int:
        while index < len(tokens) and tokens[index] in _UNARY:
            index += 1
        if index == len(tokens):
            raise ValueError("Missing operand")
        token = tokens[index]
        if token == "(":
            return container(index + 1, ")", sequence=False)
        if token == "[":
            return container(index + 1, "]", sequence=True)
        call = (
            (token[0].isalpha() or token[0] == "_")
            and index + 1 < len(tokens) and tokens[index + 1] == "("
        )
        if not (token[0].isalnum() or token[0] in "_.\"'") or (token in _BINARY and not call):
            raise ValueError("Invalid operand")
        index += 1
        if call:
            return container(index + 1, ")", sequence=True)
        return index

    index = expression(0)
    while index < len(tokens) and tokens[index] == ";":
        index += 1
        if index < len(tokens):
            index = expression(index)
    if index != len(tokens):
        raise ValueError("Unexpected expression token")
    return set(tokens)


def tokenize_code_signature(meta: dict) -> set[str] | None:
    """Tokenize Fast Expression code, including assignments and named arguments."""
    alpha_type = _upper(meta.get("alpha_type", meta.get("type")))
    regular = _code(meta, "regular")
    if alpha_type not in _ALPHA_TYPES and alpha_type is not None:
        return None
    if alpha_type == "REGULAR" or (alpha_type is None and regular is not None):
        codes = (regular,)
    else:
        codes = (_code(meta, "selection"), _code(meta, "combo"))
    signature: set[str] = set()
    try:
        for code in codes:
            if code and code.strip():
                signature.update(_parse_signature(code))
    except (ValueError, RecursionError):
        return None
    return signature or None


def _date_key(value: Any) -> str | None:
    if isinstance(value, str) and _ISO_DATE.fullmatch(value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    return None


def _period_end(period: Any) -> str | None:
    if isinstance(period, Mapping):
        if "verified" in period and period["verified"] is not True:
            return None
        end = next((_date_key(period[key]) for key in ("end_date", "end", "endDate", "period_end") if key in period), None)
        for key in ("start_date", "start", "startDate", "period_start"):
            if key in period:
                start = _date_key(period[key])
                if start is None or end is None or start > end:
                    return None
        return end
    return _date_key(period)


def _bounded_period(period: Any, cutoff: str | None) -> str | None:
    end = _period_end(period)
    if end is None or cutoff is None:
        return "PERIOD_UNVERIFIED"
    if end > cutoff:
        return "TOUCHES_TEST"
    return None


def _number(value: Any) -> float | None:
    if isinstance(value, Real) and not isinstance(value, bool) and isfinite(value):
        return float(value)
    return None


def _pair_key(a: str, b: str) -> str:
    return f"{a}|{b}"


def _pair_lookup(pairs: dict, a: str, b: str) -> Any:
    for key in (_pair_key(a, b), (a, b), _pair_key(b, a), (b, a)):
        if key in pairs:
            return pairs[key]
    return None


def _pair_pnl(
    left: Any, right: Any, cutoff: str | None,
) -> tuple[list[float], list[float], Record | None]:
    dates = []
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        if cutoff is None:
            return [], [], None
        dates = sorted(
            day for day in left.keys() & right.keys() if _date_key(day) and day <= cutoff
        )
        pairs = [(day, _number(left[day]), _number(right[day])) for day in dates]
    elif isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)) and len(left) == len(right):
        pairs = [(None, _number(a), _number(b)) for a, b in zip(left, right)]
    else:
        return [], [], None
    valid = [(day, a, b) for day, a, b in pairs if a is not None and b is not None]
    period = {"start": valid[0][0], "end": valid[-1][0]} if dates and valid else None
    return [a for _, a, _ in valid], [b for _, _, b in valid], period


def compute_pairwise_correlations(
    alpha_ids: list[str],
    train_pnl_by_id: dict[str, list[float]],
    platform_correlations: dict,
    eligibility_by_id: dict[str, dict],
    train_end_date: str | None,
) -> Record:
    """Return JSON-safe evidence keyed by sorted 'a|b'; accept tuple keys as input.

    PnL lists are already aligned on the caller's locked Train calendar. Dated
    mappings can also be supplied and are intersected through the Train cutoff.
    Platform records provide a signed value and a period with a verified end.
    """
    cutoff = _date_key(train_end_date)
    ids = sorted(set(alpha_ids))
    signatures = {alpha_id: tokenize_code_signature(eligibility_by_id.get(alpha_id, {})) for alpha_id in ids}
    pairs = {}
    counts = dict.fromkeys(("platform", "pnl", "code_signature", "missing"), 0)
    exploratory_reasons = []
    platform_pairs = platform_correlations.get("pairs", platform_correlations)
    for a, b in combinations(ids, 2):
        key = _pair_key(a, b)
        native = _pair_lookup(platform_pairs, a, b)
        platform = _record(native)
        value = _number(platform.get("value", platform.get("correlation")))
        period = platform.get("period", platform.get("period_end", platform.get("end_date")))
        source = "missing"
        coverage = None
        missing_reason = None
        if native is not None:
            problem = _bounded_period(period, cutoff)
            if platform.get("verified") is False:
                problem = "PERIOD_UNVERIFIED"
            if problem:
                exploratory_reasons.append({"pair": key, "code": f"PLATFORM_{problem}", "period": period})
            elif value is not None and -1 <= value <= 1:
                source = "platform"
                coverage = platform.get("coverage_obs")
        if source != "platform":
            value = None
            x, y, period = _pair_pnl(train_pnl_by_id.get(a), train_pnl_by_id.get(b), cutoff)
            coverage = len(x)
            if coverage >= 2 and np.std(x) > EPSILON and np.std(y) > EPSILON:
                value = _number(np.corrcoef(x, y)[0, 1])
                if value is not None:
                    source = "pnl"
                    period = period or ({"end": cutoff} if cutoff else None)
            if source == "missing":
                left, right = signatures[a], signatures[b]
                period = None
                if left and right:
                    source = "code_signature"
                    value = len(left & right) / len(left | right)
                    coverage = None
                else:
                    missing_reason = "NO_USABLE_PAIR_EVIDENCE"
        counts[source] += 1
        pairs[key] = {
            "value": value, "positive_corr": max(0.0, value) if value is not None else None,
            "source": source, "period": period, "coverage_obs": coverage,
            "missing_reason": missing_reason,
        }
    return {"pairs": pairs, "provenance_counts": counts, "exploratory_reasons": exploratory_reasons}


def build_correlation_clusters(
    alpha_ids: list[str], pair_evidence: dict, threshold: float = DEFAULT_CLUSTER_THRESHOLD,
) -> dict[str, str]:
    """Return connected component IDs, using each component's smallest alpha ID."""
    ids = sorted(set(alpha_ids))
    parents = {alpha_id: alpha_id for alpha_id in ids}
    pairs = pair_evidence.get("pairs", pair_evidence)

    def root(alpha_id: str) -> str:
        while alpha_id != parents[alpha_id]:
            parents[alpha_id] = parents[parents[alpha_id]]
            alpha_id = parents[alpha_id]
        return alpha_id

    for a, b in combinations(ids, 2):
        entry = _record(_pair_lookup(pairs, a, b))
        corr = _number(entry.get("positive_corr"))
        if entry.get("source") != "missing" and corr is not None and corr >= threshold:
            first, second = sorted((root(a), root(b)))
            parents[second] = first
    return {alpha_id: root(alpha_id) for alpha_id in ids}


def compute_drawdown_overlap(pnl_a: list[float], pnl_b: list[float]) -> float:
    """Measure drawdown Jaccard overlap on a common calendar, including a zero baseline."""
    if len(pnl_a) != len(pnl_b):
        raise ValueError("Drawdown overlap requires aligned PnL of equal length")
    if not all(_number(value) is not None for series in (pnl_a, pnl_b) for value in series):
        raise ValueError("Drawdown overlap requires finite PnL")
    equity = np.cumsum(np.asarray([pnl_a, pnl_b], dtype=float), axis=1)
    equity = np.column_stack((np.zeros(2), equity))
    drawdown_a, drawdown_b = equity < np.maximum.accumulate(equity, axis=1)
    union = np.count_nonzero(drawdown_a | drawdown_b)
    return float(np.count_nonzero(drawdown_a & drawdown_b) / union) if union else 0.0


def _sharpe(pnl: list[float]) -> float | None:
    if len(pnl) < 2:
        return None
    std = float(np.std(pnl, ddof=1))
    return _number(sqrt(252) * float(np.mean(pnl)) / std) if std > EPSILON else None


def _train_indices(train_dates: list[str], cutoff: str | None) -> list[int] | None:
    days = [_date_key(day) for day in train_dates]
    if None in days or len(set(days)) != len(days):
        return None
    return sorted(
        (index for index, day in enumerate(train_dates) if cutoff is None or day <= cutoff),
        key=train_dates.__getitem__,
    )


def _investability(
    entry: Record, dates: list[str], indices: list[int], input_length: int, cutoff: str | None,
) -> tuple[float | None, str | None]:
    data = entry.get("investability_by_date", entry.get("investability"))
    period = entry.get("investability_period")
    if isinstance(data, Mapping) and "values" in data:
        period = data.get("period", period)
        data = data["values"]
    if period is not None:
        problem = _bounded_period(period, cutoff)
        if problem:
            return None, f"INVESTABILITY_{problem}"
    if isinstance(data, Mapping):
        values = [_number(data.get(day)) for day in dates]
    elif isinstance(data, (list, tuple)) and len(data) == input_length:
        values = [_number(data[index]) for index in indices]
    else:
        return None, "INVESTABILITY_MISSING"
    midpoint = len(values) // 2
    if not midpoint or any(value is None for value in values):
        return None, "INVESTABILITY_INSUFFICIENT_COVERAGE"
    observed = [value for value in values if value is not None]
    early = float(np.median(observed[:midpoint]))
    late = float(np.median(observed[midpoint:]))
    return float(np.clip((early - late) / max(abs(early), EPSILON), 0, 1)), None


def _os_is_consistency(entry: Record, cutoff: str | None) -> tuple[float | None, list[str]]:
    bundle = _record(entry.get("os_is"))
    values = []
    reasons = []
    for side in ("os", "is"):
        value = bundle.get(f"sr_{side}", entry.get(f"sr_{side}"))
        period = bundle.get(f"{side}_period", entry.get(f"{side}_period", bundle.get("period")))
        verified = bundle.get("verified") is not False
        if isinstance(value, Mapping):
            verified = verified and value.get("verified") is not False
            period = value.get("period", period)
            value = value.get("value", value.get("sharpe"))
        sharpe = _number(value)
        if sharpe is None:
            reasons.append(f"SR_{side.upper()}_MISSING")
            continue
        problem = _bounded_period(period, cutoff) if verified else "PERIOD_UNVERIFIED"
        if problem:
            reasons.append(f"SR_{side.upper()}_{problem}")
            continue
        values.append(sharpe)
    if reasons:
        return None, reasons
    os_sharpe, is_sharpe = values
    return max(0.0, 1 - abs(os_sharpe - is_sharpe) / max(1.0, abs(os_sharpe), abs(is_sharpe))), []


def score_train_quality(
    alpha_id: str, train_dates: list[str], train_pnl: list[float],
    eligibility_entry: dict, train_end_date: str | None,
) -> Record:
    """Score aligned daily Train PnL and dated or Train-aligned investability evidence."""
    cutoff = _date_key(train_end_date)
    indices = _train_indices(train_dates, cutoff)
    if indices is None or len(train_pnl) != len(train_dates) or (train_end_date is not None and cutoff is None):
        indices = []
    dates = [train_dates[index] for index in indices]
    observed = [_number(train_pnl[index]) for index in indices]
    pnl = [value for value in observed if value is not None]
    valid_pnl = bool(pnl) and len(pnl) == len(observed)
    sr = _sharpe(pnl) if valid_pnl else None
    base = (1 + tanh(sr / 2)) / 2 if sr is not None else None
    missing = {}
    if sr is None:
        missing["b"] = ["SHARPE_UNDEFINED" if valid_pnl else "TRAIN_PNL_INVALID"]
    decay, decay_reason = _investability(eligibility_entry, dates, indices, len(train_dates), cutoff)
    if decay_reason:
        missing["d"] = [decay_reason]

    by_year: dict[str, list[float]] = {}
    if valid_pnl:
        for day, value in zip(dates, pnl):
            by_year.setdefault(day[:4], []).append(value)
    year_sharpes = {year: _sharpe(values) for year, values in by_year.items() if len(values) >= 30}
    stability = None
    if len(year_sharpes) >= 2:
        stability = sum(value is not None and value > 0 for value in year_sharpes.values()) / len(year_sharpes)
    else:
        missing["y"] = ["INSUFFICIENT_TRAIN_YEARS"]

    consistency, os_is_reasons = _os_is_consistency(eligibility_entry, cutoff)
    if os_is_reasons:
        missing["o"] = os_is_reasons
    exploratory = [
        reason for reasons in missing.values() for reason in reasons
        if reason.endswith(("_TOUCHES_TEST", "_PERIOD_UNVERIFIED"))
    ]
    d = decay if decay is not None else 0.0
    y = stability if stability is not None else 0.5
    o = consistency if consistency is not None else 0.5
    q = base * (1 - 0.5 * d) * (0.5 + 0.5 * y) * (0.5 + 0.5 * o) if base is not None else None
    return {
        "alpha_id": alpha_id, "sr_train": sr, "b": base, "d": decay, "y": stability,
        "o": consistency, "q": q,
        "q_relaxed": 0.75 * q if q is not None else None,
        "train_obs": len(dates) if valid_pnl else 0, "valid_pnl": valid_pnl,
        "year_sharpes": year_sharpes, "missing_reasons": missing,
        "exploratory_flag": bool(exploratory), "exploratory_reasons": exploratory,
    }


def _tier_reasons(quality: Record, tier: QualityTier, *, strict: bool) -> list[str]:
    reasons = []
    sr = quality["sr_train"]
    if sr is None or sr <= 0 or (strict and sr < 0.5):
        reasons.append("TRAIN_SHARPE_BELOW_THRESHOLD")
    if strict and quality["missing_reasons"]:
        reasons.append("QUALITY_COMPONENT_MISSING")
    decay, stability, consistency = (quality[key] for key in ("d", "y", "o"))
    if decay is not None and decay > tier.decay_max:
        reasons.append("INVESTABILITY_DECAY_ABOVE_THRESHOLD")
    if stability is not None and stability < tier.stability_min:
        reasons.append("YEARLY_STABILITY_BELOW_THRESHOLD")
    if consistency is not None and consistency < tier.consistency_min:
        reasons.append("OS_IS_CONSISTENCY_BELOW_THRESHOLD")
    return reasons


def select_candidates(
    cohort_ids: list[str], scope_state: dict, eligibility_by_id: dict,
    train_dates: list[str], train_pnl_by_id: dict[str, list[float]], pair_evidence: dict,
    policy: dict, config: dict,
) -> Record:
    """Select candidates in Train quality order; fixed holdings consume name capacity."""
    cutoff = config.get("train_end_date", max(train_dates, default=None))
    indices = _train_indices(train_dates, _date_key(cutoff)) or []
    cohort = set(cohort_ids)
    protected = set(policy.get("protect_ids", ()))
    blacklisted = set(policy.get("blacklist_ids", ()))
    forced_fixed = set(config.get("forced_fixed_ids", ()))
    fixed = []
    excluded: dict[str, Record] = {}
    quality_by_id = {}
    candidates = []
    aligned_pnl = {}
    exploratory = list(pair_evidence.get("exploratory_reasons", ()))
    for alpha_id in sorted(cohort | scope_state.keys()):
        state = _record(scope_state.get(alpha_id))
        eligibility = _record(eligibility_by_id.get(alpha_id))
        writable = eligibility.get("writable") is True
        points = state.get("osmosis_points")
        held = type(points) is int and points > 0
        fixed_position = alpha_id in protected or alpha_id in forced_fixed or not writable
        if alpha_id not in cohort and not (held and fixed_position):
            continue
        pnl = train_pnl_by_id.get(alpha_id, [])
        quality = score_train_quality(alpha_id, train_dates, pnl, eligibility, cutoff)
        quality_by_id[alpha_id] = quality
        exploratory.extend({"alpha_id": alpha_id, "code": code} for code in quality["exploratory_reasons"])
        if held and fixed_position:
            fixed.append(alpha_id)
            if not quality["valid_pnl"]:
                excluded[alpha_id] = {"tier": "fixed", "reasons": ["FIXED_PNL_INVALID"]}
            continue
        reasons = []
        if alpha_id in protected or alpha_id in forced_fixed:
            reasons.append("FIXED_BY_POLICY")
        if not writable or eligibility.get("compensated_eligible") is not True:
            reasons.append("NATIVE_ELIGIBILITY_REQUIRED")
        if alpha_id in blacklisted and alpha_id not in protected:
            reasons.append("BLACKLISTED")
        if not quality["valid_pnl"]:
            reasons.append("TRAIN_PNL_INVALID")
        if reasons:
            excluded[alpha_id] = {"tier": "hard", "reasons": reasons}
        else:
            candidates.append(alpha_id)
            aligned_pnl[alpha_id] = [pnl[index] for index in indices]

    selected: list[str] = []
    relaxed_ids = []
    pairs = pair_evidence.get("pairs", pair_evidence)
    max_alphas = config.get("max_alphas")
    min_alphas = config.get("min_alphas", 0)
    fixed_count = len(fixed)

    def pick(tier: QualityTier, *, strict: bool) -> list[str]:
        tier_name = "strict" if strict else "relaxed"
        score_key = "q" if strict else "q_relaxed"
        passing = []
        for alpha_id in candidates:
            if alpha_id in selected:
                continue
            reasons = _tier_reasons(quality_by_id[alpha_id], tier, strict=strict)
            if reasons:
                excluded[alpha_id] = {"tier": tier_name, "reasons": reasons}
            else:
                passing.append(alpha_id)
        chosen = []
        for alpha_id in sorted(passing, key=lambda alpha_id: (-quality_by_id[alpha_id][score_key], alpha_id)):
            count = len(selected) + fixed_count
            if not strict and count >= min_alphas:
                break
            if max_alphas is not None and count >= max_alphas:
                excluded[alpha_id] = {"tier": tier_name, "reasons": ["MAX_ALPHAS_REACHED"]}
                continue
            reasons = []
            for other in selected:
                evidence = _record(_pair_lookup(pairs, alpha_id, other))
                corr = _number(evidence.get("positive_corr"))
                if evidence.get("source") == "missing" or corr is None:
                    reasons.append("PAIR_CORRELATION_MISSING")
                elif corr > tier.correlation_max:
                    reasons.append("PAIR_CORRELATION_ABOVE_THRESHOLD")
                if compute_drawdown_overlap(aligned_pnl[alpha_id], aligned_pnl[other]) > tier.drawdown_max:
                    reasons.append("DRAWDOWN_OVERLAP_ABOVE_THRESHOLD")
            if reasons:
                excluded[alpha_id] = {"tier": tier_name, "reasons": list(dict.fromkeys(reasons))}
                continue
            selected.append(alpha_id)
            chosen.append(alpha_id)
            quality_by_id[alpha_id]["quality_score"] = quality_by_id[alpha_id][score_key]
            quality_by_id[alpha_id]["selected_tier"] = tier_name
            excluded.pop(alpha_id, None)
        return chosen

    strict_ids = pick(STRICT_TIER, strict=True)
    if config.get("fill_to_min_alpha_count") is True and len(selected) + fixed_count < min_alphas:
        relaxed_ids = pick(RELAXED_TIER, strict=False)
    return {
        "selected_ids": selected, "strict_ids": strict_ids, "relaxed_ids": relaxed_ids,
        "fixed_ids": fixed, "excluded": excluded, "quality_by_id": quality_by_id,
        "clusters": build_correlation_clusters(
            sorted(cohort), pair_evidence, config.get("cluster_corr_threshold", DEFAULT_CLUSTER_THRESHOLD)
        ),
        "exploratory_reasons": exploratory,
    }
