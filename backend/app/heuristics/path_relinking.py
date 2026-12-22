from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from itertools import combinations
from typing import Any

from . import catalog_guard, is_protocol


_Record = dict[str, Any]
_Node = catalog_guard._Node
_Edit = tuple[tuple[int, ...], str, _Node, _Node]
_PRECEDENCE = {"+": 1, "-": 1, "*": 2, "/": 2}


@dataclass(frozen=True)
class PathRelinkingConfig:
    quality_floor: float = 0.0
    max_pnl_correlation: float = 0.85
    min_structural_novelty: float = 0.20
    min_overlap_days: int = 20
    cross_dataset: bool = False
    step_cap: int = 8
    local_eval_cap: int = 40
    seed: int = 42


@dataclass(frozen=True)
class PairEligibility:
    eligible: bool
    reason: str | None
    structural_novelty: float
    pnl_correlation: float | None
    overlap_days: int


@dataclass
class PathRelinkingResult:
    candidates: list[_Record]
    pair_decisions: list[_Record]
    local_evals: int


def build_path_relinking_policy(config: PathRelinkingConfig) -> _Record:
    return {
        "quality_rule": f"Both endpoint Train quality scores >= {config.quality_floor}",
        "diversity_rule": (
            f"Reject Train PnL correlation >= {config.max_pnl_correlation} when structural "
            f"families match or structural novelty < {config.min_structural_novelty}"
        ),
        "cross_dataset": config.cross_dataset,
        "min_overlap_days": config.min_overlap_days,
        "step_cap": config.step_cap,
    }


def _settings(endpoint: _Record, profile: _Record) -> _Record:
    normalized = catalog_guard.normalize_profile(profile)
    return {**normalized.pop("settings"), **normalized, **(endpoint.get("settings") or {})}


def _matches_profile(endpoint: _Record, profile: _Record) -> bool:
    embedded, key = endpoint.get("profile"), endpoint.get("profile_key")
    settings = endpoint.get("settings")
    try:
        expected = catalog_guard.profile_fingerprint(profile)
        if key is not None and key != expected:
            return False
        if embedded is not None and catalog_guard.profile_fingerprint(embedded) != expected:
            return False
        account = profile.get("account_id")
        if account is not None and any(
            record.get("account_id", account) != account for record in (endpoint, embedded or {})
        ):
            return False
        if embedded is None and key is None:
            if settings is None:
                return False
            catalog_guard._check_profile(settings, profile)
        catalog_guard._check_profile(_settings(endpoint, profile), profile)
    except (AttributeError, TypeError, ValueError):
        return False
    return True


def _train_pnl(endpoint: _Record, dates: set[str]) -> list[Any]:
    points = (endpoint.get("train_pnl") or (endpoint.get("pnl_slices") or {}).get("train")
              or is_protocol._phase_metrics(endpoint, "train").get("pnl")
              or endpoint.get("pnl") or endpoint.get("pnl_points") or [])
    if isinstance(points, Mapping):
        return [(day, points[day]) for day in dates if day in points]
    return points


def _train_quality(endpoint: _Record) -> float | None:
    quality = endpoint.get("train_quality", endpoint.get("train_score"))
    if quality is None:
        metrics = is_protocol._phase_metrics(endpoint, "train") or is_protocol._phase_metrics(
            {"train": endpoint.get("train_metrics")}, "train",
        )
        quality = metrics.get("sharpe")
    return is_protocol._finite(quality)


def evaluate_pair_eligibility(
    start: _Record, target: _Record, *, profile: _Record,
    schedule_train_dates: Iterable[str], config: PathRelinkingConfig,
) -> PairEligibility:
    if not all(_matches_profile(endpoint, profile) for endpoint in (start, target)):
        return PairEligibility(False, "profile_mismatch", 0.0, None, 0)

    dates = set(schedule_train_dates)
    correlation, days, _ = is_protocol.compute_overlap_correlation(
        _train_pnl(start, dates), _train_pnl(target, dates), dates,
    )
    reason = None
    if start.get("dataset") != target.get("dataset") and not config.cross_dataset:
        reason = "cross_dataset_disabled"
    elif any(score is None or score < config.quality_floor for score in map(_train_quality, (start, target))):
        reason = "below_quality_floor"

    try:
        left, right = start["expression"], target["expression"]
        novelty = catalog_guard.structural_novelty(left, right)
        same_family = catalog_guard.structural_family(left) == catalog_guard.structural_family(right)
    except (KeyError, TypeError, ValueError, RecursionError):
        return PairEligibility(False, reason or "invalid_expression", 0.0, correlation, days)

    if reason is not None:
        return PairEligibility(False, reason, novelty, correlation, days)
    if config.cross_dataset and days < config.min_overlap_days:
        reason = "insufficient_pnl_overlap"
    elif (correlation is not None and correlation >= config.max_pnl_correlation
          and (same_family or novelty < config.min_structural_novelty)):
        reason = "same_family_similar_pnl"
    return PairEligibility(reason is None, reason, novelty, correlation, days)


def _is_number(node: _Node) -> bool:
    while node.kind == "unary":
        node = node.children[0]
    return node.kind == "number"


def _collect_edits(left: _Node, right: _Node, path: tuple[int, ...], edits: list[_Edit]) -> None:
    if _is_number(left) and _is_number(right):
        if left != right:
            edits.append((path, "parameter", left, right))
        return
    if (left.kind != right.kind or len(left.children) != len(right.children)
            or (left.kind == "kwarg" and left.value != right.value)):
        raise ValueError("Path relinking requires matching expression shapes")
    for index, (before, after) in enumerate(zip(left.children, right.children)):
        _collect_edits(before, after, (*path, index), edits)
    if left.value != right.value:
        field = "term" if left.kind == "identifier" else "operator"
        edits.append((path, field, left, right))


def _replace_component(node: _Node, path: tuple[int, ...], field: str, after: _Node) -> _Node:
    if not path:
        return replace(node, value=after.value) if field == "operator" else after
    index = path[0]
    children = list(node.children)
    children[index] = _replace_component(children[index], path[1:], field, after)
    return replace(node, children=tuple(children))


def _render(node: _Node, minimum: int = 0) -> str:
    if node.kind == "call":
        return f"{node.value}({', '.join(map(_render, node.children))})"
    if node.kind == "kwarg":
        return f"{node.value}={_render(node.children[0])}"
    if node.kind == "unary":
        return node.value + _render(node.children[0], 3)
    if node.kind == "binary":
        left, right = node.children
        level = _PRECEDENCE[node.value]
        expression = f"{_render(left, level)} {node.value} {_render(right, level + 1)}"
        return f"({expression})" if level < minimum else expression
    return node.value


def generate_path_steps(start_expr: str, target_expr: str, *, step_cap: int) -> list[_Record]:
    """Relink matching tree shapes using one component edit at each step."""
    if step_cap <= 0:
        return []
    edits: list[_Edit] = []
    try:
        current = catalog_guard._parse(start_expr)
        _collect_edits(current, catalog_guard._parse(target_expr), (), edits)
    except (ValueError, RecursionError):
        return []

    steps = []
    for index, (path, field, before, after) in enumerate(edits[:step_cap], 1):
        current = _replace_component(current, path, field, after)
        remaining = len(edits) - index
        steps.append({
            "step_index": index, "expression": _render(current) if remaining else target_expr,
            "changed_component": {
                "field": field,
                "before": _render(before) if field == "parameter" else before.value,
                "after": _render(after) if field == "parameter" else after.value,
            },
            "distance_remaining": remaining,
        })
    return steps


def _endpoint_ref(endpoint: _Record) -> str:
    return endpoint.get("endpoint_id") or is_protocol._candidate_id(endpoint) or endpoint["term_id"]


def _origin_ids(*endpoints: _Record) -> list[str]:
    ids = []
    for endpoint in endpoints:
        ids.extend(endpoint.get("origin_term_ids") or (endpoint.get("lineage") or {}).get("origin_term_ids") or [])
        if endpoint.get("term_id"):
            ids.append(endpoint["term_id"])
    return list(dict.fromkeys(ids))


def _validation_result(outcome: Any, dates: list[str]) -> tuple[_Record, str | None]:
    if isinstance(outcome, bool):
        return {}, None if outcome else "validation_rejected"
    if not isinstance(outcome, dict):
        return {}, "validation_rejected"
    if "validation" in outcome or "metrics" in outcome:
        metrics = is_protocol._phase_metrics(outcome, "validation")
    else:
        metrics = is_protocol._phase_metrics({"validation": outcome}, "validation")
    measured = {key: value for key in is_protocol._METRICS
                if (value := is_protocol._finite(metrics.get(key))) is not None}
    if points := metrics.get("pnl"):
        measured = {**is_protocol.compute_slice_metrics(points, dates), **measured}
    passed = outcome.get("passed", outcome.get("eligible"))
    decision = is_protocol._enum(outcome.get("decision"))
    if passed is None:
        passed = decision in {"PASS", "ELIGIBLE"} or measured.get("sharpe") is not None
    if passed and decision not in {"REJECTED", "FAIL"}:
        return measured, None
    return measured, outcome.get("decision_reason") or outcome.get("reason") or "validation_rejected"


def run_path_relinking(
    endpoints: Iterable[_Record], *, profile: _Record, catalog: catalog_guard.CatalogSnapshot,
    train_dates: Iterable[str], validation_dates: Iterable[str],
    evaluator: Callable[[str, _Record, str], Any], config: PathRelinkingConfig,
    allowed_fields: set[str] | None = None,
) -> PathRelinkingResult:
    """Record each pair and evaluate each distinct, catalog-valid intermediate at most once."""
    endpoints = list(endpoints)
    train_dates, validation_dates = set(train_dates), list(validation_dates)
    seen = {
        catalog_guard.candidate_key("REGULAR", endpoint["expression"], None, None, _settings(endpoint, profile))
        for endpoint in endpoints if endpoint.get("expression") and _matches_profile(endpoint, profile)
    }
    result = PathRelinkingResult([], [], 0)
    for start, target in combinations(endpoints, 2):
        pair = evaluate_pair_eligibility(
            start, target, profile=profile, schedule_train_dates=train_dates, config=config,
        )
        refs = [_endpoint_ref(start), _endpoint_ref(target)]
        origins = _origin_ids(start, target)
        evidence = {
            "structural_novelty": pair.structural_novelty, "pnl_correlation": pair.pnl_correlation,
            "pair_overlap_days": pair.overlap_days,
        }
        decision = {
            "stage": "train", "direction": "path_relinking", "endpoint_refs": refs, "parent_refs": refs,
            "origin_term_ids": origins, "eligible": pair.eligible, "reason": pair.reason or "eligible",
            "attempts": 0, "excluded": 0, **evidence,
        }
        result.pair_decisions.append(decision)
        if not pair.eligible:
            continue
        settings = _settings(start, profile)
        steps = generate_path_steps(start["expression"], target["expression"], step_cap=config.step_cap)
        for step in steps:
            expression = step["expression"]
            checked = catalog_guard.validate_regular_proposal(
                expression, settings, profile, catalog, allowed_fields=allowed_fields,
            )
            key = checked.candidate_key or catalog_guard.candidate_key("REGULAR", expression, None, None, settings)
            reason, metrics = checked.reject_reason, {}
            if checked.valid:
                if key in seen or step["distance_remaining"] == 0:
                    reason = "duplicate_candidate"
                elif result.local_evals >= config.local_eval_cap:
                    reason = "local_eval_cap"
                else:
                    seen.add(key)
                    result.local_evals += 1
                    decision["attempts"] += 1
                    outcome = evaluator(expression, dict(settings), "validation")
                    metrics, reason = _validation_result(outcome, validation_dates)
            decision["excluded"] += int(reason is not None)
            result.candidates.append({
                "kind": "REGULAR", "candidate_key": key, "expression": expression, "settings": dict(settings),
                "decision": "REJECTED" if reason else "ELIGIBLE", "decision_reason": reason,
                "metrics": {"validation": metrics} if metrics else {},
                "lineage": {
                    "endpoint_refs": refs, "origin_term_ids": origins, "step": step["step_index"],
                    "changes": [step["changed_component"]], "distance_remaining": step["distance_remaining"],
                    "reason": reason or "eligible", **evidence,
                },
            })
    return result
