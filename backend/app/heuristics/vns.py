from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from copy import deepcopy
from dataclasses import dataclass
from itertools import islice
from math import isclose, isfinite
from random import Random
from time import perf_counter_ns
from typing import Any, NamedTuple

from . import catalog_guard
from .is_protocol import _finite, compute_overlap_correlation, slice_pnl_series

DEFAULT_NEIGHBORHOOD_ORDER = ("numeric_parameter", "compatible_transform", "term_replace")
_SMOOTHING = "high_train_turnover_smoothing"
_DIVERSIFY = "high_train_pnl_correlation_term_replace"
_RESTART = "restart_least_explored_term"
_Record = dict[str, Any]
_Evaluator = Callable[[str, _Record, str], _Record]


@dataclass(frozen=True)
class VnsConfig:
    local_eval_cap: int = 30
    group_caps: dict[str, int] | None = None
    min_improvement: float = 0.01
    high_turnover_threshold: float = 0.35
    high_corr_threshold: float = 0.75
    windows: tuple[int, ...] = (5, 10, 20, 40, 60)
    cross_dataset: bool = False
    min_overlap_days: int = 2
    min_validation_score: float | None = None
    seed: int = 0


@dataclass(frozen=True)
class VnsResult:
    candidates: list[_Record]
    checkpoint: _Record

    @property
    def decisions(self) -> list[_Record]:
        return self.checkpoint["decisions"]


def build_vns_policy(config: VnsConfig = VnsConfig()) -> _Record:
    order = DEFAULT_NEIGHBORHOOD_ORDER
    if type(config.local_eval_cap) is not int or config.local_eval_cap < 0:
        raise ValueError("local_eval_cap must be a nonnegative integer")
    quota, remainder = divmod(max(config.local_eval_cap - 1, 0), len(order))
    caps = dict(config.group_caps) if config.group_caps is not None else {
        group: quota + (index < remainder) for index, group in enumerate(order)
    }
    if (caps.keys() - set(order) or any(type(cap) is not int or cap < 0 for cap in caps.values())
            or sum(caps.values()) > config.local_eval_cap):
        raise ValueError("group_caps must contain nonnegative integers within local_eval_cap")
    if (not isfinite(config.min_improvement) or config.min_improvement < 0
            or not isfinite(config.high_turnover_threshold) or config.high_turnover_threshold < 0
            or not -1 <= config.high_corr_threshold <= 1
            or type(config.min_overlap_days) is not int or config.min_overlap_days < 2
            or any(type(window) is not int or window <= 0 for window in config.windows)
            or (config.min_validation_score is not None and not isfinite(config.min_validation_score))):
        raise ValueError("Invalid VNS thresholds or windows")
    return {
        "neighborhood_order": list(order), "group_caps": {group: caps.get(group, 0) for group in order},
        "switch_criterion": "group_cap_exhausted_no_improvement_or_group_exhausted",
        "restart_rule": _RESTART, "local_eval_cap": config.local_eval_cap,
        "min_improvement": config.min_improvement, "high_turnover_threshold": config.high_turnover_threshold,
        "high_corr_threshold": config.high_corr_threshold, "min_validation_score": config.min_validation_score,
        "windows": sorted(set(config.windows)), "cross_dataset": config.cross_dataset,
        "min_overlap_days": config.min_overlap_days, "seed": config.seed,
    }


class _Edit(NamedTuple):
    start: int
    end: int
    field: str
    after: str
    term_id: str | None = None
    preferred: bool = False


def _edits(expression: str, group: str, origins: list[str], terms: dict[str, _Record],
           catalog: catalog_guard.CatalogSnapshot, policy: _Record, train_days: set[str],
           smooth: bool) -> Iterator[_Edit]:
    tokens = list(catalog_guard._TOKEN.finditer(expression))
    windows = policy["windows"]
    if group == "numeric_parameter":
        edits = [
            _Edit(token.start(), token.end(), "numeric_parameter", str(window),
                  preferred=smooth and window > float(token.group()))
            for token in tokens if token.lastgroup == "number"
            for window in windows if window != float(token.group())
        ]
        operators = sorted(catalog.operators, key=lambda op: (op != "ts_decay_linear", op))
        wrappers = [
            _Edit(0, len(expression), "expression", f"{op}({expression}, {window})", preferred=smooth)
            for op in operators if op in {"ts_decay_linear", "ts_mean"} or catalog.operators[op].get("smoothing")
            for window in windows
        ]
        yield from sorted(edits + wrappers, key=lambda edit: not edit.preferred)
        return

    for token, successor in zip(tokens, tokens[1:] + [None]):
        name = token.group()
        following = successor.group() if successor else ""
        if group == "compatible_transform" and following == "(":
            family = catalog.operators.get(name, {}).get("compatible_group")
            for op, signature in sorted(catalog.operators.items()):
                if family and op != name and signature.get("compatible_group") == family:
                    yield _Edit(token.start(), token.end(), "operator", op)
        elif group == "term_replace" and name in catalog.fields and following not in {"(", "="}:
            source = next((terms[key] for key in reversed(origins) if terms[key].get("field_id") == name), {})
            dataset = catalog.fields[name].get("dataset_id") or source.get("dataset_id")
            for term_id, term in terms.items():
                field = term.get("field_id")
                target_dataset = catalog.fields.get(field, {}).get("dataset_id") or term.get("dataset_id")
                if not field or field == name or not dataset or not target_dataset:
                    continue
                if dataset != target_dataset:
                    if not policy["cross_dataset"]:
                        continue
                    overlap = train_days.intersection(source.get("pnl_dates") or (), term.get("pnl_dates") or ())
                    if len(overlap) < policy["min_overlap_days"]:
                        continue
                yield _Edit(token.start(), token.end(), "field", field, term_id)


def refinement_parent(lineage: _Record) -> tuple[str, str] | None:
    """Return the measured parent of a VNS edit from its frozen proposal lineage."""
    key, expression = lineage.get("parent_candidate_key"), lineage.get("parent_expression")
    if lineage.get("changes") and isinstance(key, str) and isinstance(expression, str):
        return key, expression
    return None


def _evidence(raw: _Record, phase: str) -> _Record:
    metrics = raw.get("metrics") or raw
    for data in (raw, metrics):
        if any(str(data.get(key) or phase).lower() != phase
               for key in ("is_slice", "slice", "scope", "phase", "window")):
            return {}
    return {
        key: value for key in ("score", "sharpe", "fitness", "turnover", "returns", "drawdown")
        if (value := _finite(metrics.get(key))) is not None
    }


def _pnl_points(train: _Record, train_days: set[str]) -> list[_Record]:
    points = train.get("pnl", train.get("pnl_points")) or []
    days = train_days or {
        day for point in points
        if isinstance(day := (point.get("date") if isinstance(point, dict)
                              else point[0] if isinstance(point, (list, tuple)) and point else None), str)
    }
    return slice_pnl_series(points, days)


def _score(metrics: _Record) -> float | None:
    return metrics.get("score", metrics.get("sharpe"))


def run_vns(
    probe_terms: Sequence[_Record], profile: _Record, catalog: catalog_guard.CatalogSnapshot,
    evaluator: _Evaluator, config: VnsConfig = VnsConfig(), *, settings: _Record | None = None,
    train_dates: Sequence[str] = (), initial_term_id: str | None = None,
    checkpoint: _Record | None = None, max_steps: int | None = None,
) -> VnsResult:
    """Evaluate one local trial per novel guarded formula using slice-scoped evaluator results.

    The evaluator receives 'train' or 'validation' and returns score (or Sharpe), optional
    metrics and dated Train pnl. Resume with the same locked inputs and a JSON checkpoint.
    Cross-dataset edits require explicit Train dates and overlapping probe PnL dates.
    max_steps pauses after processing that many proposals, including rejected ones.
    """
    started = perf_counter_ns()
    order = DEFAULT_NEIGHBORHOOD_ORDER
    policy = build_vns_policy(config)
    settings = deepcopy(profile if settings is None else settings)
    terms = {term["term_id"]: term for term in probe_terms}
    if len(terms) != len(probe_terms) or (initial_term_id is not None and initial_term_id not in terms):
        raise ValueError("Probe term IDs must be unique and include the initial term")
    if max_steps is not None and max_steps < 0:
        raise ValueError("max_steps must be nonnegative")
    train_days = set(train_dates)
    state = deepcopy(checkpoint) if checkpoint is not None else {
        "cursor": 0, "rng_state": None, "group_index": 0, "group_attempts": dict.fromkeys(order, 0),
        "tried_terms": dict.fromkeys(terms, 0), "decisions": [], "local_evals_used": 0, "local_eval_ms": 0,
        "candidates": [], "train_pnl": {}, "started_terms": [], "parent_index": None, "proposal_index": 0,
        "finished_groups": [], "stagnation": dict.fromkeys(order, 0), "group_start_attempts": 0,
        "reason": None, "diagnostic_metric": None,
    }
    rng = Random(config.seed)
    if state["rng_state"] is not None:
        version, values, gaussian = state["rng_state"]
        rng.setstate((version, tuple(values), gaussian))
    candidates, decisions = state["candidates"], state["decisions"]
    train_pnl = state["train_pnl"]
    stop = None if max_steps is None else state["cursor"] + max_steps
    iterator_key = None
    edits: Iterator[_Edit] = iter(())

    while state["local_evals_used"] < config.local_eval_cap and (stop is None or state["cursor"] < stop):
        parent_index = state["parent_index"]
        parent = candidates[parent_index] if parent_index is not None else None
        group = order[state["group_index"]]
        reason, diagnostic = state["reason"] or group, state["diagnostic_metric"]
        changes: list[_Record] = []
        replaced_type = None
        if parent is None:
            remaining = sorted(terms.keys() - set(state["started_terms"]))
            if not remaining:
                break
            if state["started_terms"]:
                fewest = min(state["tried_terms"][key] for key in remaining)
                term_id = rng.choice([key for key in remaining if state["tried_terms"][key] == fewest])
                reason = _RESTART
            else:
                term_id = initial_term_id or next(iter(terms))
                reason = "initial_probe_term"
            state["started_terms"].append(term_id)
            state.update(group_index=0, proposal_index=0, finished_groups=[], reason=None,
                         diagnostic_metric=None, group_start_attempts=state["group_attempts"][order[0]])
            state["stagnation"] = dict.fromkeys(order, 0)
            origins, expression, group, diagnostic = [term_id], terms[term_id]["expression"], "seed", None
        else:
            origins = parent["lineage"]["origin_term_ids"]
            expression = parent["expression"]
            turnover = parent["metrics"]["train"].get("turnover")
            smooth = group == order[0] and turnover is not None and turnover > config.high_turnover_threshold
            attempts = state["group_attempts"][group]
            capped = attempts >= policy["group_caps"][group]
            key = (parent_index, group, len(state["finished_groups"]))
            if key != iterator_key:
                edits = islice(_edits(expression, group, origins, terms, catalog, policy, train_days, smooth),
                               state["proposal_index"], None)
                iterator_key = key
            edit = None if capped else next(edits, None)
            if edit is None:
                switch = ("group_cap_exhausted_no_improvement"
                          if capped and state["stagnation"][group] == attempts - state["group_start_attempts"]
                          else "group_exhausted")
                state["finished_groups"].append(group)
                pending = [item for item in order if item not in state["finished_groups"]]
                next_group = pending[0] if pending else None
                reason, diagnostic = switch, None
                if order[2] in pending and state["group_attempts"][order[2]] < policy["group_caps"][order[2]]:
                    pnl = train_pnl.get(parent["candidate_key"], [])
                    correlations = [compute_overlap_correlation(pnl, other, train_days or None)[:2]
                                    for other_key, other in train_pnl.items() if other_key != parent["candidate_key"]]
                    corr, days = max(((value, days) for value, days in correlations
                                      if value is not None and days >= config.min_overlap_days), default=(-1.0, 0))
                    if corr > config.high_corr_threshold:
                        next_group, reason = order[2], _DIVERSIFY
                        diagnostic = {"name": "train_pnl_correlation", "value": corr, "overlap_days": days}
                decisions.append({"stage": "train", "direction": group, "attempts": attempts, "excluded": 0,
                                  "reason": reason, "switch_reason": switch, "next_group": next_group,
                                  "diagnostic_metric": diagnostic})
                state.update(proposal_index=0, reason=reason, diagnostic_metric=diagnostic)
                if next_group is None:
                    state["parent_index"] = None
                else:
                    state.update(group_index=order.index(next_group),
                                 group_start_attempts=state["group_attempts"][next_group])
                continue
            state["proposal_index"] += 1
            before = expression[edit.start:edit.end]
            expression = expression[:edit.start] + edit.after + expression[edit.end:]
            changes = [{"field": edit.field, "before": before, "after": edit.after}]
            if edit.term_id is not None:
                origins = list(dict.fromkeys([*origins, edit.term_id]))
                replaced_type = catalog.fields[before]["field_type"], catalog.fields.get(edit.after, {}).get("field_type")
            if edit.preferred:
                reason, diagnostic = _SMOOTHING, {"name": "train_turnover", "value": turnover}

        state["cursor"] += 1
        lineage = {"origin_term_ids": origins, "parent_candidate_key": parent and parent["candidate_key"],
                   "parent_expression": parent and parent["expression"], "group": group, "step": state["cursor"],
                   "changes": changes, "reason": reason, "diagnostic_metric": diagnostic}
        source_terms = [terms[key] for key in origins]
        checked = catalog_guard.validate_regular_proposal(expression, settings, profile, catalog,
                                                          origin_terms=source_terms)
        candidate_key = checked.candidate_key or catalog_guard.candidate_key("REGULAR", expression, None, None, settings)
        rejection = checked.reject_reason if not checked.valid else None
        if checked.valid and (any(term.get("field_type") != catalog.fields.get(term.get("field_id"), {}).get("field_type")
                                  for term in source_terms)
                              or (replaced_type is not None and replaced_type[0] != replaced_type[1])):
            rejection = "wrong_field_type"
        duplicate = rejection is None and candidate_key in train_pnl
        if duplicate:
            decisions.append({"stage": "train", "direction": group, "attempts": state["group_attempts"].get(group, 0),
                              "excluded": 1, "reason": "duplicate_candidate", "candidate_key": candidate_key,
                              "lineage": lineage})
            continue
        if group != "seed":
            state["group_attempts"][group] += 1
            state["stagnation"][group] += 1
        for term_id in origins:
            state["tried_terms"][term_id] += 1
        metrics: _Record = {}
        if rejection is None:
            state["local_evals_used"] += 1
            train = evaluator(expression, deepcopy(settings), "train")
            validation = evaluator(expression, deepcopy(settings), "validation")
            metrics = {"train": _evidence(train, "train"), "validation": _evidence(validation, "validation")}
            train_pnl[candidate_key] = _pnl_points(train, train_days) if metrics["train"] else []
            validation_score = _score(metrics["validation"])
            if validation_score is None:
                rejection = "missing_validation_score"
            elif validation.get("eligible") is False or (
                config.min_validation_score is not None and validation_score < config.min_validation_score
            ):
                rejection = "validation_filter_failed"

        candidates.append({"candidate_key": candidate_key, "expression": expression, "settings": settings,
                           "kind": "REGULAR", "lineage": lineage, "metrics": metrics,
                           "decision": "REJECTED" if rejection else "ELIGIBLE", "decision_reason": rejection})
        if group == "seed" and rejection is None:
            state["parent_index"] = len(candidates) - 1
        elif group != "seed" and rejection is None:
            score, baseline = _score(metrics["train"]), _score(parent["metrics"]["train"])
            if score is not None and (
                baseline is None or (score > baseline and (
                    score - baseline >= config.min_improvement
                    or isclose(score - baseline, config.min_improvement, rel_tol=1e-12, abs_tol=0.0)
                ))
            ):
                state.update(parent_index=len(candidates) - 1, proposal_index=0)
                state["stagnation"][group] = 0

    version, values, gaussian = rng.getstate()
    state["rng_state"] = [version, list(values), gaussian]
    state["local_eval_ms"] += (perf_counter_ns() - started) / 1_000_000
    return VnsResult(candidates, state)
