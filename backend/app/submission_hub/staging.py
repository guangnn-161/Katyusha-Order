"""Pure admission, staging mutation and ordered review calculations for Spec 024."""

from __future__ import annotations

from collections.abc import Iterable
from copy import deepcopy
from math import isfinite
from typing import Any

from .os_pool import compute_pairwise_daily_corr, daily_increments_from_series, normalize_region
from .power_pool import PP_MAX_FIELDS, PP_MAX_OPERATORS, check_pp_description

PYRAMID_CATEGORIES = (
    "pv", "risk", "earnings", "other", "option", "model", "fundamental", "institutions",
    "analyst", "shortinterest", "insiders", "socialmedia", "news", "sentiment", "macro",
    "imbalance", "broker",
)
PYRAMID_TIER_TARGETS = {"Expert": 10, "Master": 30, "Grandmaster": 60}
SAFETY_MAX_CORR = 0.70
DIVERSITY_SOFT_CORR = 0.40
PP_MAX_CORR = 0.50

_TRACKS = ("REGULAR", "POWER_POOL", "ATOM")
_NATIVE_LIMITS = {
    "PROD_CORRELATION": SAFETY_MAX_CORR,
    "SELF_CORRELATION": SAFETY_MAX_CORR,
    "POWER_POOL_CORRELATION": PP_MAX_CORR,
}
Row = dict[str, Any]
PairMap = dict[tuple[str, str], float | Row | None]


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def _corr(value: Any) -> float | None:
    number = _number(value)
    return number if number is not None and -1 <= number <= 1 else None


def _nonnegative(value: Any) -> float | None:
    number = _number(value)
    return number if number is not None and number >= 0 else None


def _alpha_id(row: Row) -> str | None:
    value = row.get("alpha_id")
    return value if isinstance(value, str) and value.strip() else None


def _region(row: Row) -> str | None:
    try:
        return normalize_region(row.get("region"))
    except ValueError:
        return None


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _same_account(row: Row, account_id: str | None) -> bool:
    # A row without account metadata comes from the caller's already scoped input.
    return account_id is None or row.get("account_id", account_id) == account_id


def _pairwise(
    left: str, right: str, pairwise_corr: PairMap, pnl_by_id: dict[str, Row],
) -> Row:
    key = (left, right) if (left, right) in pairwise_corr else (right, left)
    period = None
    if key in pairwise_corr:
        supplied = pairwise_corr[key]
        raw = supplied if isinstance(supplied, dict) else {"value": supplied}
        source = raw.get("source", "verified_pairwise_map")
    elif left in pnl_by_id and right in pnl_by_id:
        a, b = (
            series if "increments" in series else {
                **daily_increments_from_series(series),
                **({k: series[k] for k in ("status", "reason")}
                   if series.get("status") in ("MISSING", "UNKNOWN") and series.get("reason") else {}),
            }
            for series in (pnl_by_id[left], pnl_by_id[right])
        )
        raw = compute_pairwise_daily_corr(a, b)
        overlap = sorted(a["increments"].keys() & b["increments"].keys())
        period = [overlap[0][0], overlap[-1][1]] if overlap else None
        source = "local_os_pnl"
    else:
        raw, source = {}, None

    value = _corr(raw.get("r", raw.get("value")))
    status = raw.get("status", "OK" if value is not None else "MISSING")
    if raw.get("verified", True) is not True or status != "OK" or value is None:
        status = "MISSING" if status == "MISSING" else "UNKNOWN"
        value = None
    return {
        "other_alpha_id": right, "status": status, "source": source, "as_of": raw.get("as_of"),
        "r": value, "abs_r": abs(value) if value is not None else None,
        "overlap_days": raw.get("overlap_days"), "period": raw.get("period", period),
        "reason": (raw.get("reason") or "PAIRWISE_CORRELATION_UNAVAILABLE") if value is None else None,
        "safety_threshold": SAFETY_MAX_CORR, "diversity_threshold": DIVERSITY_SOFT_CORR,
    }


def _native_evidence(classification: Row) -> dict[str, list[Row]]:
    raw = classification.get("native_checks_json", classification.get("native_checks", []))
    if isinstance(raw, dict):
        if "raw" in raw:
            raw = raw["raw"]
        else:
            raw = [
                {**check, "name": name}
                for name, checks in raw.items()
                for check in (checks if isinstance(checks, list) else [checks])
                if isinstance(check, dict)
            ]
    grouped: dict[str, list[Row]] = {}
    for check in raw if isinstance(raw, list) else []:
        if not isinstance(check, dict):
            continue
        name = _text(check.get("name")).upper()
        if name:
            grouped.setdefault(name, []).append({
                "status": _text(check.get("result") or check.get("status")).upper() or "MISSING",
                "value": _corr(check.get("value")), "verified": check.get("verified", True) is True,
                "as_of": check.get("as_of", check.get("evaluated_at")), "source": "brain_native",
            })
    return grouped


def evaluate_staging_admission(
    classification: Row,
    track: str,
    active_items: Iterable[Row] = (),
    *,
    account_id: str | None = None,
    pairwise_corr: PairMap | None = None,
    pnl_by_id: dict[str, Row] | None = None,
    allow_diversity_override: bool = False,
    diversity_override_reason: str | None = None,
) -> Row:
    """Evaluate scoped classification and the current account-wide STAGED membership.

    Pairwise map keys are unordered Alpha ID pairs. Numeric entries are supplied as
    verified evidence by the caller. PnL series are keyed by Alpha ID.
    """
    blockers: list[Row] = []
    alpha_id = _alpha_id(classification)
    account_id = account_id if account_id is not None else classification.get("account_id")
    if alpha_id is None or not _same_account(classification, account_id) or track not in _TRACKS:
        blockers.append({"code": "INVALID_INPUT"})

    native = _native_evidence(classification)
    tracks = classification.get("track_results_json", classification.get("track_results")) or {}
    track_result = tracks.get(track) or {}
    required = {
        "REGULAR": ("PROD_CORRELATION", "SELF_CORRELATION"),
        "POWER_POOL": ("POWER_POOL_CORRELATION",),
    }.get(track, ())
    unresolved = sorted(
        name for name in _NATIVE_LIMITS
        if (name in required and not native.get(name))
        or any(check["status"] in ("PENDING", "MISSING") for check in native.get(name, []))
    )
    if classification.get("ac10_submit_locked") is True or unresolved:
        blockers.append({"code": "AC10_NATIVE_CHECK_PENDING", "checks": unresolved,
                         "reasons": deepcopy(classification.get("ac10_lock_reasons", []))})
    for name in required:
        checks = native.get(name, [])
        if not checks or any(
            check["status"] != "PASS" or not check["verified"] or check["value"] is None
            or abs(check["value"]) >= _NATIVE_LIMITS[name] for check in checks
        ):
            blockers.append({"code": "NATIVE_CORRELATION_GATE_FAILED", "check": name,
                             "threshold": _NATIVE_LIMITS[name]})

    budget = classification.get("expression_budget_json", classification.get("expression_budget")) or {}
    description = classification.get("description_check_json", classification.get("description_check")) or {}
    atom_verified = classification.get("atom_live_rules_verified", track_result.get("live_rules_verified")) is True
    track_blocker_key = {"REGULAR": "regular", "POWER_POOL": "pp", "ATOM": "atom"}.get(track)
    if track_blocker_key is not None:
        key = f"{track_blocker_key}_blockers"
        supplied_blockers = classification.get(f"{key}_json", classification.get(key)) or []
        if supplied_blockers or track_result.get("eligible") is False:
            blockers.append({"code": "TRACK_INELIGIBLE", "reasons": deepcopy(supplied_blockers)})

    if track == "POWER_POOL":
        operators = budget.get("operators_pp", classification.get("operators_pp"))
        fields = budget.get("n_fields", classification.get("n_fields"))
        budget_ok = (
            budget.get("pp_budget_ok", classification.get("pp_budget_ok")) is True
            or (type(operators) is int and type(fields) is int)
        ) and budget.get("pp_budget_ok", classification.get("pp_budget_ok")) is not False
        budget_ok = budget_ok and all(
            value is None or (type(value) is int and 0 <= value <= limit)
            for value, limit in ((operators, PP_MAX_OPERATORS), (fields, PP_MAX_FIELDS))
        )
        if not budget_ok or _text(classification.get("language")).upper() == "PYTHON":
            blockers.append({"code": "PP_BUDGET_NOT_MET"})
        if track_result.get("eligible", classification.get("pp_eligible")) is not True:
            blockers.append({"code": "PP_ELIGIBILITY_UNVERIFIED"})
        if classification.get("combined_label") == "PURE_PP":
            if isinstance(classification.get("description"), str):
                description = check_pp_description(classification["description"])
            length = description.get("character_count")
            if type(length) is not int or length < 100 or description.get("ok", True) is not True:
                blockers.append({"code": "PURE_PP_DESCRIPTION_REQUIRED"})
    if track == "ATOM" and not atom_verified:
        blockers.append({"code": "ATOM_LIVE_RULES_UNVERIFIED"})

    pairwise_corr = pairwise_corr or {}
    pnl_by_id = pnl_by_id or {}
    pairs = {}
    diversity_ids = []
    for peer in active_items:
        if peer.get("status") != "STAGED" or not _same_account(peer, account_id):
            continue
        peer_id = _alpha_id(peer)
        if peer_id is None:
            blockers.append({"code": "CORRELATION_MISSING", "staging_item_id": peer.get("id")})
            continue
        if alpha_id is None or peer_id == alpha_id or peer_id in pairs:
            continue
        pair = _pairwise(alpha_id, peer_id, pairwise_corr, pnl_by_id)
        pairs[peer_id] = {**pair, "region": _region(peer), "revision": peer.get("revision")}
        value = pair["abs_r"]
        if value is None:
            blockers.append({"code": "CORRELATION_MISSING", "alpha_id": peer_id})
        elif value >= SAFETY_MAX_CORR:
            blockers.append({"code": "SAFETY_CORR_EXCEEDED", "alpha_id": peer_id})
        elif value >= DIVERSITY_SOFT_CORR:
            diversity_ids.append(peer_id)

    reason = _text(diversity_override_reason)
    override = bool(diversity_ids) and allow_diversity_override is True and bool(reason)
    if diversity_ids and not override:
        blockers.append({"code": "DIVERSITY_OVERRIDE_REQUIRED", "alpha_ids": sorted(diversity_ids)})
    return {
        "admitted": not blockers, "blockers": blockers, "mutual_corr_json": dict(sorted(pairs.items())),
        "diversity_override_required": bool(diversity_ids), "diversity_override": override,
        "diversity_override_reason": reason if override else None,
        "evidence": {
            "account_id": account_id, "alpha_id": alpha_id, "region": _region(classification), "track": track,
            "classification_id": classification.get("id"), "evidence_hash": classification.get("evidence_hash"),
            "evaluated_at": classification.get("evaluated_at"), "native_checks": native,
            "local_corr": deepcopy(classification.get("local_corr_json", classification.get("local_corr", {}))),
            "pp_budget": deepcopy(budget), "description_check": deepcopy(description),
            "atom_live_rules_verified": atom_verified if track == "ATOM" else None,
        },
    }


def sort_active_staging_items(items: Iterable[Row]) -> list[Row]:
    """Return the STAGED subset in its canonical priority order."""
    return sorted(
        (item for item in items if item.get("status") == "STAGED"),
        key=lambda item: (item["priority_order"], item["id"]),
    )


def plan_staging_mutation(
    item: Row, *, expected_revision: int, action: str, now: str,
    changes: Row | None = None, locked_by_active_batch: bool = False,
    reason: str | None = None, classification: Row | None = None,
    active_items: Iterable[Row] = (), pairwise_corr: PairMap | None = None,
    pnl_by_id: dict[str, Row] | None = None,
) -> Row:
    """Build an existing-row edit, removal or readmission for the caller's CAS transaction."""
    revision = item["revision"]
    if type(expected_revision) is not int or revision != expected_revision:
        return {"item": None, "blockers": [{"code": "REVISION_CONFLICT", "current_revision": revision}]}
    if locked_by_active_batch:
        return {"item": None, "blockers": [{"code": "SCOPE_LOCKED"}]}
    if {"edit": "STAGED", "remove": "STAGED", "readmit": "REMOVED"}.get(action) != item["status"]:
        return {"item": None, "blockers": [{"code": "BATCH_BLOCKED"}]}

    changes = changes or {}
    priority = changes.get("priority_order", item["priority_order"])
    track = changes.get("track", item["track"])
    override = changes.get("allow_diversity_override", bool(item.get("diversity_override")))
    override_reason = changes.get("diversity_override_reason", item.get("diversity_override_reason"))
    classification_id = changes.get("classification_id", item.get("classification_id"))
    if (
        changes.keys() - {"priority_order", "track", "allow_diversity_override",
                          "diversity_override_reason", "classification_id"}
        or (action == "edit" and not changes) or (action == "remove" and (changes or not _text(reason)))
        or type(priority) is not int or priority < 0 or track not in _TRACKS or type(override) is not bool
    ):
        return {"item": None, "blockers": [{"code": "INVALID_INPUT"}]}

    updated = deepcopy(item)
    decision = None
    if action == "remove":
        updated.update(status="REMOVED", removed_at=now)
    elif action == "readmit" or changes.keys() - {"priority_order"}:
        if (
            classification is None or _alpha_id(classification) != _alpha_id(item)
            or not _same_account(classification, item.get("account_id"))
            or ("region" in classification and _region(classification) != _region(item))
            or classification.get("delay", item.get("delay")) != item.get("delay")
            or classification.get("id", item.get("classification_id")) != classification_id
        ):
            return {"item": None, "blockers": [{"code": "CLASSIFICATION_EVIDENCE_REQUIRED"}]}
        decision = evaluate_staging_admission(
            classification, track, active_items, account_id=item.get("account_id"),
            pairwise_corr=pairwise_corr, pnl_by_id=pnl_by_id, allow_diversity_override=override,
            diversity_override_reason=override_reason,
        )
        if not decision["admitted"]:
            return {"item": None, "blockers": decision["blockers"], "admission": decision}
        updated.update(
            track=track, classification_id=classification_id, status="STAGED", removed_at=None,
            native_checks_json=deepcopy(classification.get("native_checks_json", {
                "raw": classification.get("native_checks", []),
            })),
            local_corr_json=decision["evidence"]["local_corr"],
            **{key: decision[key] for key in ("mutual_corr_json", "diversity_override", "diversity_override_reason")},
        )
        if action == "readmit":
            updated["staged_at"] = now
    updated.update(priority_order=priority, revision=revision + 1, updated_at=now)
    return {"item": updated, "blockers": [], "admission": decision, "reason": _text(reason) or None}


def _gaps(count: float | None) -> Row:
    return {
        tier: max(target - count, 0) if count is not None else None
        for tier, target in PYRAMID_TIER_TARGETS.items()
    }


def _score_delta(ids: Iterable[str], contributions: dict[str, float]) -> float | None:
    ids = sorted(set(ids))
    if any(alpha_id not in contributions for alpha_id in ids):
        return None
    return _nonnegative(sum(contributions[alpha_id] for alpha_id in ids))


def _summarize_matrix(matrix: Row) -> Row:
    submitted_complete = matrix["submitted_complete"]
    staged_complete = matrix["staged_complete"]
    covered, uncovered, unknown = [], [], []
    for category, cell in matrix["categories"].items():
        submitted = len(cell["submitted_alpha_ids"])
        staged = len(cell["staged_alpha_ids"])
        complete = submitted_complete and staged_complete
        cell.update(
            submitted_count=submitted if submitted_complete else None,
            staged_count=staged if complete else None,
            total_unique_count=submitted + staged if complete else None,
            count_reason=None if complete else "PYRAMID_COVERAGE_INCOMPLETE",
        )
        if submitted or (staged and submitted_complete):
            covered.append(category)
        elif complete:
            uncovered.append(category)
        else:
            unknown.append(category)

    score = matrix["pyramid_count_submitted"]
    staged_ids = {
        alpha_id for cell in matrix["categories"].values() for alpha_id in cell["staged_alpha_ids"]
    }
    projected = None
    if score is not None and submitted_complete and staged_complete:
        delta = _score_delta(staged_ids, matrix["pyramid_contributions"])
        if delta is not None:
            projected = _nonnegative(score + delta)
    matrix.update(
        covered_categories=covered, uncovered_categories=uncovered, unknown_categories=unknown,
        covered_groups=len(covered) if not unknown else None,
        pyramid_count_projected=projected, gaps_submitted=_gaps(score), gaps_projected=_gaps(projected),
        pyramid_count_submitted_reason=None if score is not None else matrix.get(
            "pyramid_count_submitted_reason", "VERIFIED_PYRAMID_COUNT_MISSING",
        ),
        pyramid_count_projected_reason=(
            None if projected is not None else "PYRAMID_COVERAGE_INCOMPLETE"
            if not (submitted_complete and staged_complete) else "VERIFIED_PYRAMID_CONTRIBUTION_MISSING"
        ),
    )
    return matrix


def build_pyramid_matrix(
    os_alphas: Iterable[Row] | None = None,
    receipts: Iterable[Row] | None = None,
    staged_items: Iterable[Row] | None = None,
    *,
    account_id: str | None = None,
    region: str | None = None,
    missing_regions: Iterable[str] = (),
    pyramid_count_submitted: float | None = None,
    pyramid_contributions: dict[str, float] | None = None,
    contribution_source: str | None = None,
) -> Row:
    """Build coverage from verified, scoped OS rows, receipts and staging rows.

    An empty iterable represents known-empty evidence. None represents unavailable
    evidence. Supply missing or incomplete OS regions separately. A supplied count
    is authoritative for the selected scope. Contributions are verified additive
    score deltas for this scope under the named rule, independent of multipliers.
    """
    region = normalize_region(region) if region is not None else None
    sources = (
        (None if os_alphas is None else list(os_alphas), "stage", "OS"),
        (None if receipts is None else list(receipts), "status", "CONFIRMED"),
        (None if staged_items is None else list(staged_items), "status", "STAGED"),
    )
    if account_id is None:
        accounts = {row["account_id"] for rows, _, _ in sources for row in rows or [] if row.get("account_id")}
        if len(accounts) > 1:
            raise ValueError("account_id is required for rows from multiple accounts")
        account_id = next(iter(accounts), None)
    missing = sorted({normalize_region(code) for code in missing_regions})
    missing = [code for code in missing if region is None or code == region]
    reasons = {"OS_REGION_EVIDENCE_MISSING"} if missing else set()
    submitted_complete, staged_complete = not missing, True
    submitted: dict[str, list[Row]] = {}
    staged: dict[str, list[Row]] = {}
    for rows, state_key, state in sources:
        target = staged if state == "STAGED" else submitted
        complete = rows is not None
        if rows is None:
            reasons.add(f"{state}_EVIDENCE_MISSING")
        for row in rows or []:
            if row.get(state_key) != state or not _same_account(row, account_id):
                continue
            row_region = _region(row)
            if region is not None and row_region is not None and row_region != region:
                continue
            alpha_id = _alpha_id(row)
            if (region is not None and row_region is None) or row.get("verified", True) is not True or alpha_id is None:
                complete = False
                reasons.add(f"{state}_MEMBERSHIP_UNVERIFIED")
                continue
            target.setdefault(alpha_id, []).append(row)
        if state == "STAGED":
            staged_complete = complete
        else:
            submitted_complete = submitted_complete and complete

    categories = {
        category: {"pyramid": category, "submitted_alpha_ids": [], "staged_alpha_ids": []}
        for category in PYRAMID_CATEGORIES
    }
    multiplier_evidence: dict[str, set[tuple[float, str]]] = {category: set() for category in categories}
    for alpha_id in sorted(submitted.keys() | staged.keys()):
        submitted_rows, staged_rows = submitted.get(alpha_id, []), staged.get(alpha_id, [])
        known_submitted = {
            row["pyramid"] for row in submitted_rows
            if row.get("pyramid") in PYRAMID_CATEGORIES and row.get("pyramid_verified", True) is True
        }
        known_staged = {
            row["pyramid"] for row in staged_rows
            if row.get("pyramid") in PYRAMID_CATEGORIES and row.get("pyramid_verified", True) is True
        }
        known = known_submitted or known_staged
        if len(known) != 1:
            reasons.add("PYRAMID_CATEGORY_CONFLICT" if known else "PYRAMID_CATEGORY_UNVERIFIED")
            if submitted_rows:
                submitted_complete = False
            else:
                staged_complete = False
            continue
        category = next(iter(known))
        ids_key = "submitted_alpha_ids" if submitted_rows else "staged_alpha_ids"
        categories[category][ids_key].append(alpha_id)
        for row in submitted_rows + staged_rows:
            if row.get("pyramid") != category:
                continue
            metrics = row.get("metrics_json", row.get("metrics")) or {}
            value = _nonnegative(row.get("pyramid_multiplier", metrics.get("pyramid_multiplier")))
            source = _text(row.get("multiplier_source") or metrics.get("multiplier_source") or row.get("source"))
            if value is not None and source and row.get("multiplier_verified", True) is True:
                multiplier_evidence[category].add((value, source))

    for category, cell in categories.items():
        evidence = multiplier_evidence[category]
        values = {value for value, _ in evidence}
        cell.update(
            multiplier=next(iter(values)) if len(values) == 1 else None,
            multiplier_source=", ".join(sorted({source for _, source in evidence})) if len(values) == 1 else None,
            multiplier_reason=(
                None if len(values) == 1 else "PYRAMID_MULTIPLIER_CONFLICT"
                if values else "VERIFIED_PYRAMID_MULTIPLIER_MISSING"
            ),
        )

    contributions = {
        alpha_id: value for alpha_id, raw in (pyramid_contributions or {}).items()
        if _text(contribution_source) and (value := _nonnegative(raw)) is not None
    }
    count = _nonnegative(pyramid_count_submitted)
    if count is None and submitted_complete and _text(contribution_source):
        count = _score_delta(submitted, contributions)
    return _summarize_matrix({
        "account_id": account_id, "region": region, "categories": categories,
        "submitted_complete": submitted_complete, "staged_complete": staged_complete,
        "missing_regions": missing, "coverage_reasons": sorted(reasons),
        "pyramid_count_submitted": count, "pyramid_contributions": contributions,
        "contribution_source": _text(contribution_source) or None,
    })


def _move_to_submitted(matrix: Row | None, item: Row) -> Row | None:
    if matrix is None:
        return None
    if not _same_account(item, matrix["account_id"]) or matrix["region"] not in (None, _region(item)):
        return matrix
    alpha_id = item["alpha_id"]
    if any(alpha_id in cell["submitted_alpha_ids"] for cell in matrix["categories"].values()):
        return matrix
    updated = deepcopy(matrix)
    cell = next((cell for cell in updated["categories"].values() if alpha_id in cell["staged_alpha_ids"]), None)
    if cell is None:
        updated["submitted_complete"] = False
        updated["coverage_reasons"] = sorted(set(updated["coverage_reasons"]) | {"SELECTED_PYRAMID_UNVERIFIED"})
    else:
        cell["staged_alpha_ids"].remove(alpha_id)
        cell["submitted_alpha_ids"] = sorted([*cell["submitted_alpha_ids"], alpha_id])

    current = updated["pyramid_count_submitted"]
    delta = updated["pyramid_contributions"].get(alpha_id)
    if cell is None or not matrix["submitted_complete"] or current is None or delta is None:
        updated["pyramid_count_submitted"] = None
        updated["pyramid_count_submitted_reason"] = "VERIFIED_PYRAMID_CONTRIBUTION_MISSING"
    else:
        updated["pyramid_count_submitted"] = _nonnegative(current + delta)
        if updated["pyramid_count_submitted"] is None:
            updated["pyramid_count_submitted_reason"] = "PROJECTED_PYRAMID_COUNT_OUT_OF_RANGE"
    return _summarize_matrix(updated)


def _projection(baseline: Any, pairs: list[Row], threshold: float) -> Row:
    if isinstance(baseline, dict):
        status = baseline.get("status", "OK")
        current = _corr(baseline.get("abs_value", baseline.get("value")))
        complete = status in ("OK", "PASS") and baseline.get("verified", True) is True and current is not None
        observed = _corr(baseline.get("observed_max_abs")) if baseline.get("verified", True) is True else None
    else:
        current = _corr(baseline)
        complete, observed = current is not None, None
    current = abs(current) if complete else None
    values = [abs(value) for value in (current, observed) if value is not None]
    strongest = max((pair for pair in pairs if pair["abs_r"] is not None), key=lambda pair: pair["abs_r"], default=None)
    baseline_bound = max(values, default=None)
    if strongest is not None:
        values.append(strongest["abs_r"])
    lower_bound = max(values, default=None)
    missing = [pair["other_alpha_id"] for pair in pairs if pair["abs_r"] is None]
    lower_only = not complete or bool(missing)
    baseline_missing = baseline is None or isinstance(baseline, dict) and baseline.get("status") == "MISSING"
    missing_evidence = baseline_missing or any(pair["status"] == "MISSING" for pair in pairs)
    status = ("MISSING" if missing_evidence else "UNKNOWN") if lower_only else "OK"
    dominates = strongest is not None and (baseline_bound is None or strongest["abs_r"] >= baseline_bound)
    return {
        "baseline": current, "baseline_evidence": deepcopy(baseline),
        "projected": lower_bound if not lower_only else None,
        "observed_lower_bound": lower_bound, "lower_bound_only": lower_only, "missing_pairs": missing,
        "status": status,
        "dominant_alpha_id": strongest["other_alpha_id"] if dominates else None,
        "dominant_corr": strongest["r"] if dominates else None,
        "threshold": threshold,
        "threshold_risk": True if lower_bound is not None and lower_bound >= threshold else None if lower_only else False,
    }


def project_submission_batch(
    selected_items: Iterable[Row],
    baseline_correlations: dict[str, Row],
    *,
    pairwise_corr: PairMap | None = None,
    pnl_by_id: dict[str, Row] | None = None,
    pyramid_matrix: Row | None = None,
    remaining_items: Iterable[Row] = (),
) -> Row:
    """Project each selected item against its prefix and optional remaining items against the full batch.

    Baselines are keyed by Alpha ID, then prod_corr, self_corr and pp_corr.
    Local self/PP aggregate evidence can also be supplied under its original key.
    """
    selected = list(selected_items)
    remaining = list(remaining_items)
    all_items = selected + remaining
    ids = [_alpha_id(item) for item in all_items]
    accounts = {item.get("account_id") for item in all_items if item.get("account_id") is not None}
    if (
        None in ids or len(set(ids)) != len(ids) or len(accounts) > 1
        or any(item.get("status") != "STAGED" or item.get("track") not in _TRACKS for item in all_items)
    ):
        raise ValueError("expected distinct STAGED Alpha IDs and valid tracks within one account")

    pairwise_corr = pairwise_corr or {}
    pnl_by_id = pnl_by_id or {}

    def impact(item: Row, prefix: list[Row]) -> Row:
        alpha_id = item["alpha_id"]
        baseline = baseline_correlations.get(alpha_id, {})
        pairs = [_pairwise(alpha_id, peer["alpha_id"], pairwise_corr, pnl_by_id) for peer in prefix]
        pp_pairs = [pair for peer, pair in zip(prefix, pairs) if peer["track"] == "POWER_POOL"]
        prod = _projection(baseline.get("prod_corr"), pairs, SAFETY_MAX_CORR)
        self_corr = _projection(baseline.get("self_corr", baseline.get("local_self_corr")), pairs, SAFETY_MAX_CORR)
        pp = _projection(baseline.get("pp_corr", baseline.get("local_pp_corr")), pp_pairs, PP_MAX_CORR) if (
            item["track"] == "POWER_POOL"
        ) else None
        missing = prod["missing_pairs"]
        diversity = any(pair["abs_r"] is not None and pair["abs_r"] >= DIVERSITY_SOFT_CORR for pair in pairs)
        return {
            "alpha_id": alpha_id, "track": item["track"], "prefix_alpha_ids": [peer["alpha_id"] for peer in prefix],
            "projected_prod_corr": prod["projected"], "projected_self_corr": self_corr["projected"],
            "projected_pp_corr": pp["projected"] if pp else None,
            "prod_corr": prod, "self_corr": self_corr, "pp_corr": pp, "pairs": pairs,
            "lower_bound_only": any(metric["lower_bound_only"] for metric in (prod, self_corr, pp) if metric),
            "missing_pairs": missing,
            "risk_flags": {
                "prod": prod["threshold_risk"], "self": self_corr["threshold_risk"],
                "pp": pp["threshold_risk"] if pp else None,
                "diversity": True if diversity else None if missing else False,
            },
        }

    before = deepcopy(pyramid_matrix)
    matrix = before
    steps = []
    for index, item in enumerate(selected):
        after = _move_to_submitted(matrix, item)
        steps.append({**impact(item, selected[:index]), "pyramid_before": matrix, "pyramid_after": after})
        matrix = after
    return {
        "steps": steps, "remaining_impacts": [impact(item, selected) for item in remaining],
        "selected_alpha_ids": [item["alpha_id"] for item in selected],
        "pyramid_before": before, "pyramid_after": matrix,
        "pyramid_reason": "PYRAMID_EVIDENCE_MISSING" if before is None else None,
    }
