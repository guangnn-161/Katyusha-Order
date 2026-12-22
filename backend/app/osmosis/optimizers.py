"""Train-only Osmosis weights and deterministic, constraint-checked allocation plans."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction
from itertools import combinations
import json
from math import ceil, floor
from numbers import Integral
from typing import Any

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, linprog, milp, minimize
from scipy.sparse import coo_matrix

from .planner import order_changes


SUPPORTED_METHODS = (
    "equal_weight", "shrinkage_max_sharpe", "min_variance", "risk_parity",
    "mixed_quality", "mdc", "inverse_vol", "greedy_sharpe",
)
_TYPES = ("REGULAR", "SUPER")
_DIMENSIONS = ("dataset", "dataset_tags", "neutralization", "family", "primary_field")
_EPS = 1e-12
_TOL = 1e-8

Record = dict[str, Any]
Points = Mapping[str, int | None]


def _diagnostic(
    stage: str, code: str, constraint: str, ids: Iterable[str] = (), *,
    minimum=None, maximum=None, actual=None, capacity=None, shortfall=None,
    group=None, alpha_type=None, message=None,
) -> Record:
    return dict(
        stage=stage, code=code, constraint_code=constraint, alpha_ids=sorted(ids),
        min=minimum, max=maximum, actual=actual, capacity=capacity, shortfall=shortfall,
        group=group, alpha_type=alpha_type, message=message or constraint,
    )


class _Failure(Exception):
    def __init__(self, feasibility: str, diagnostics: list[Record]):
        super().__init__(diagnostics[0]["message"])
        self.feasibility = feasibility
        self.diagnostics = diagnostics

    def result(self) -> Record:
        return dict(feasibility=self.feasibility, diagnostics=self.diagnostics)


def _stop(stage, code, constraint, ids=(), *, infeasible=False, **details):
    status = "INFEASIBLE_POOL" if infeasible else "BLOCKED"
    raise _Failure(status, [_diagnostic(stage, code, constraint, ids, **details)])


def _fraction(value) -> Fraction:
    if isinstance(value, Fraction):
        return value
    return Fraction(Decimal(str(value)))


def _integer(value) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral) or value < 0:
        raise ValueError("Expected a nonnegative integer point value or count")
    return int(value)


def _share(value) -> Fraction:
    value = _fraction(value)
    if not 0 <= value <= 1:
        raise ValueError("Expected a share between zero and one")
    return value


def _options(config: Mapping | None) -> Record:
    config = config or {}
    return {**config.get("parameters", {}), **config}


@dataclass(frozen=True)
class _Limit:
    code: str
    ids: tuple[str, ...]
    lower: int = 0
    upper: int | None = None
    count: bool = False
    group: str | None = None
    alpha_type: str | None = None

    def issue(self, stage, code, actual=None, capacity=None, shortfall=None) -> Record:
        return _diagnostic(
            stage, code, self.code, self.ids, minimum=self.lower, maximum=self.upper,
            actual=actual, capacity=capacity, shortfall=shortfall, group=self.group,
            alpha_type=self.alpha_type,
        )


@dataclass(frozen=True)
class _Pool:
    ids: tuple[str, ...]
    selected: frozenset[str]
    before: dict[str, int | None]
    fixed: frozenset[str]
    blacklist: frozenset[str]
    alpha_types: dict[str, str]
    lower: dict[str, int]
    upper: dict[str, int]
    rule_upper: dict[str, int]
    method_upper: int | None
    total: int
    min_alphas: int
    max_alphas: int
    super_share: Fraction
    reserve_share: Fraction
    limits: tuple[_Limit, ...]
    groups: dict[tuple[str, str], tuple[str, ...]]
    reserve: dict[str, int]


def _alpha_bound(bound: Mapping, key: str, total: int, default: int) -> int:
    values = [default]
    if key in bound:
        values.append(_integer(bound[key]))
    if f"{key}_share" in bound:
        points = total * _share(bound[f"{key}_share"])
        values.append(ceil(points) if key == "min" else floor(points))
    return max(values) if key == "min" else min(values)


def _labels(value) -> set[str]:
    values = (value,) if isinstance(value, str) else value or ()
    return {label.strip() for label in values if isinstance(label, str) and label.strip()}


def _make_pool(
    ids, selected, before, fixed, alpha_types, groups_by_id, total, rules, config,
    blacklist=(), method_share=None,
) -> _Pool:
    ids = tuple(sorted(set(ids)))
    selected, fixed = frozenset(selected), frozenset(fixed)
    if not (selected | fixed) <= set(ids):
        raise ValueError("Selected and fixed IDs must belong to the allocation scope")
    total = _integer(total)
    if total == 0:
        raise ValueError("total_points must be positive")
    before = {alpha_id: None if before[alpha_id] is None else _integer(before[alpha_id]) for alpha_id in ids}
    types = {alpha_id: alpha_types.get(alpha_id, "REGULAR") for alpha_id in ids}
    if set(types.values()).difference(_TYPES):
        raise ValueError("Each alpha must have type REGULAR or SUPER")

    min_alphas = _integer(rules.get("min_alphas", 1))
    max_alphas = _integer(rules.get("max_alphas", len(ids)))
    limits = [
        _Limit("TOTAL_POINTS", ids, total, total),
        _Limit("ALPHA_COUNT", ids, min_alphas, max_alphas, count=True),
    ]
    per_alpha = rules.get("alpha_bounds", {})
    per_type = rules.get("type_bounds", {})
    method_upper = None if method_share is None else floor(total * _share(method_share))
    lower, rule_upper = {}, {}
    for alpha_type in _TYPES:
        members = tuple(alpha_id for alpha_id in ids if types[alpha_id] == alpha_type)
        bounds = per_type.get(alpha_type, {})
        point_bounds = bounds.get("points", {})
        count_bounds = bounds.get("alpha_count", {})
        points_min = _alpha_bound(point_bounds, "min", total, 0)
        points_max = _alpha_bound(point_bounds, "max", total, total)
        count_min = _integer(count_bounds.get("min", 0))
        count_max = _integer(count_bounds.get("max", len(ids)))
        if alpha_type == "REGULAR":
            points_min = max(points_min, ceil(total * _share(rules.get("regular_min_point_share", 0.65))))
        else:
            count_max = min(count_max, _integer(rules.get("super_max_alpha_count", 6)))
        limits.extend((
            _Limit("TYPE_POINTS", members, points_min, points_max, alpha_type=alpha_type),
            _Limit("TYPE_ALPHA_COUNT", members, count_min, count_max, count=True, alpha_type=alpha_type),
        ))
        type_bound = bounds.get("alpha_points", {})
        for alpha_id in members:
            alpha_bound = per_alpha.get(alpha_id, {})
            lower[alpha_id] = max(
                1, _alpha_bound(type_bound, "min", total, 0),
                _alpha_bound(alpha_bound, "min", total, 0),
            )
            rule_upper[alpha_id] = min(
                _alpha_bound(type_bound, "max", total, total),
                _alpha_bound(alpha_bound, "max", total, total),
            )

    blacklist = frozenset(blacklist)
    upper = rule_upper.copy()
    for alpha_id in ids:
        if method_upper is not None:
            upper[alpha_id] = min(upper[alpha_id], method_upper)
        if alpha_id in blacklist:
            upper[alpha_id] = min(upper[alpha_id], before[alpha_id] or 0)

    caps = sorted(rules.get("group_caps", ()), key=lambda cap: (cap["dimension"], cap["group"]))
    capped_dimensions = {cap["dimension"] for cap in caps}
    memberships: dict[tuple[str, str], list[str]] = {}
    for alpha_id in ids:
        for dimension in _DIMENSIONS:
            labels = _labels(groups_by_id.get(alpha_id, {}).get(dimension))
            if not labels and dimension in capped_dimensions:
                labels = {"UNKNOWN"}
            for label in labels:
                memberships.setdefault((dimension, label), []).append(alpha_id)
    groups = {key: tuple(members) for key, members in memberships.items()}
    for cap in caps:
        dimension, group = cap["dimension"], cap["group"]
        if dimension not in _DIMENSIONS or not ({"max_points", "max_share"} & cap.keys()):
            raise ValueError("A group cap requires a supported dimension and a point or share limit")
        maximum = total
        if "max_points" in cap:
            maximum = min(maximum, _integer(cap["max_points"]))
        if "max_share" in cap:
            maximum = min(maximum, floor(total * _share(cap["max_share"])))
        limits.append(_Limit("GROUP_CAP", groups.get((dimension, group), ()), upper=maximum,
                             group=f"{dimension}:{group}"))

    return _Pool(
        ids, selected - fixed, before, fixed, blacklist, types, lower, upper, rule_upper,
        method_upper, total, min_alphas, max_alphas, _share(rules.get("super_point_share", 0.22)),
        _share(config.get("reserve_share", 0.20)), tuple(limits), dict(sorted(groups.items())), {},
    )


def _pool_from_mapping(ids, total, constraints, *, before=None, fixed=(), mutable=None) -> _Pool:
    if isinstance(constraints, _Pool):
        if total != constraints.total or set(ids) != set(constraints.ids):
            raise ValueError("Point scope and budget must match the allocation constraints")
        if mutable is not None and (set(fixed) != constraints.fixed or set(mutable) != set(ids) - constraints.fixed):
            raise ValueError("Fixed and mutable IDs must match the allocation constraints")
        return constraints
    constraints = constraints or {}
    mutable = set(ids if mutable is None else mutable)
    fixed = set(fixed) | set(constraints.get("fixed_ids", ()))
    if before is None:
        before = {**dict.fromkeys(ids), **constraints.get("before_points_by_id", {})}
    pool = _make_pool(
        ids, constraints.get("selected_ids", mutable), before, fixed,
        constraints.get("alpha_types", {}), constraints.get("groups_by_id", {}), total,
        constraints, constraints, constraints.get("blacklist_ids", ()),
        constraints.get("method_max_point_share"),
    )
    reserve = {alpha_id: _integer(value) for alpha_id, value in constraints.get("reserve_by_id", {}).items()}
    if not reserve.keys() <= set(pool.ids):
        raise ValueError("Reserve IDs must belong to the allocation scope")
    return replace(pool, reserve={alpha_id: value for alpha_id, value in reserve.items() if value})


def _with_reserve(pool: _Pool, weights: Mapping[str, float]) -> _Pool:
    top = sorted(
        (alpha_id for alpha_id in pool.selected if weights.get(alpha_id, 0) > 0),
        key=lambda alpha_id: (-weights[alpha_id], alpha_id),
    )[:pool.min_alphas]
    if not top or not pool.reserve_share:
        return pool
    floor_per_alpha = ceil(pool.total * pool.reserve_share / len(top))
    reserve = pool.reserve | {i: max(floor_per_alpha, pool.reserve.get(i, 0)) for i in top}
    return replace(pool, reserve=reserve)


def _point_bounds(pool, required, allowed, rounding):
    lows, highs, issues = [], [], []
    stage = "rounding" if rounding is not None else "feasibility"
    for alpha_id in pool.ids:
        native = pool.before[alpha_id] or 0
        reserve = pool.reserve.get(alpha_id, 0)
        lower, upper = reserve, pool.upper[alpha_id]
        if alpha_id in pool.fixed:
            lower, upper = max(lower, native), min(upper, native)
        elif rounding is not None:
            if alpha_id not in pool.selected:
                upper = min(upper, native)
            lo, hi = rounding[alpha_id]
            lower, upper = max(lower, lo), min(upper, hi)
        elif alpha_id not in allowed:
            upper = 0
        if lower or alpha_id in required:
            lower = max(lower, pool.lower[alpha_id])
        elif upper < pool.lower[alpha_id]:
            upper = 0
        if lower > upper:
            if reserve > upper:
                constraint = "RESERVE_FLOOR"
            elif pool.method_upper is not None and lower > pool.method_upper:
                constraint = "METHOD_CAP"
            elif alpha_id in pool.blacklist and lower > native:
                constraint = "BLACKLIST"
            else:
                constraint = "ALPHA_BOUNDS"
            issues.append(_diagnostic(stage, "INFEASIBLE_POOL", constraint, (alpha_id,),
                                      minimum=lower, maximum=upper, capacity=upper,
                                      shortfall=lower - upper, alpha_type=pool.alpha_types[alpha_id]))
        lows.append(lower)
        highs.append(upper)
    return lows, highs, issues


def _integer_solution(
    pool: _Pool, *, allowed=None, required=(), extra=(), rounding=None,
    budget_objective=0, greedy_reserve=None, explain=False,
):
    """Solve a feasibility or SUPER budget problem and distinguish solver errors."""
    allowed = pool.selected if allowed is None else allowed
    required = set(required)
    stage = "rounding" if rounding is not None else "feasibility"
    ids = pool.ids
    n = len(ids)
    lows, highs, issues = _point_bounds(pool, required, allowed, rounding)
    if issues:
        return None, issues
    lower = lows + [int(value > 0) for value in lows]
    upper = highs + [int(value > 0) for value in highs]
    index = {alpha_id: i for i, alpha_id in enumerate(ids)}
    rows, columns, coefficients, row_lows, row_highs = [], [], [], [], []

    def add_row(terms, lo, hi):
        for col, value in terms:
            if value:
                rows.append(len(row_lows))
                columns.append(col)
                coefficients.append(value)
        row_lows.append(lo)
        row_highs.append(hi)

    limits = pool.limits + tuple(extra)
    for limit in limits:
        indices = [index[alpha_id] + (n if limit.count else 0) for alpha_id in limit.ids]
        attainable_min = sum(lower[i] for i in indices)
        attainable_max = sum(upper[i] for i in indices)
        if limit.lower > attainable_max:
            issues.append(limit.issue(stage, "INFEASIBLE_POOL", capacity=attainable_max,
                                      shortfall=limit.lower - attainable_max))
        elif limit.upper is not None and (attainable_min > limit.upper or limit.lower > limit.upper):
            actual = max(attainable_min, limit.lower)
            issues.append(limit.issue(stage, "INFEASIBLE_POOL", actual=actual,
                                      shortfall=actual - limit.upper))
        add_row(((i, 1) for i in indices), limit.lower, np.inf if limit.upper is None else limit.upper)
    if issues:
        return None, issues

    for i, alpha_id in enumerate(ids):
        add_row(((i, 1), (n + i, -pool.lower[alpha_id])), 0, np.inf)
        add_row(((i, 1), (n + i, -highs[i])), -np.inf, 0)
    if greedy_reserve is not None:
        # The first k funded IDs by lexical order must reach the reserve. A
        # binary flag is forced on when a funded name has fewer than k predecessors.
        k, reserve = greedy_reserve
        predecessors = []
        for alpha_id in sorted(allowed):
            i = index[alpha_id]
            flag = len(lower)
            lower.append(0)
            upper.append(1)
            add_row([*predecessors, (flag, k), (n + i, -k)], 0, np.inf)
            add_row(((i, 1), (flag, -reserve)), 0, np.inf)
            predecessors.append((n + i, 1))

    matrix = coo_matrix((coefficients, (rows, columns)), shape=(len(row_lows), len(lower))).tocsc()
    objective = np.zeros(len(lower))
    for i, alpha_id in enumerate(ids):
        if pool.alpha_types[alpha_id] == "SUPER":
            objective[i] = budget_objective
    try:
        result = milp(objective, integrality=np.ones(len(lower), dtype=int), bounds=Bounds(lower, upper),
                      constraints=LinearConstraint(matrix, row_lows, row_highs),
                      options={"mip_rel_gap": 0.0})
    except (ValueError, RuntimeError) as exc:
        _stop(stage, "OPTIMIZER_FAILED", "MILP", message=str(exc))
    if result.status == 2:
        if explain:
            # A deletion filter identifies an irreducible set of aggregate rows
            # involved in a conflict that individual capacity checks cannot see.
            conflict = list(limits)
            for limit in limits:
                reduced = conflict.copy()
                reduced.remove(limit)
                trial, _ = _integer_solution(
                    replace(pool, limits=tuple(reduced)), allowed=allowed, required=required,
                    rounding=rounding, greedy_reserve=greedy_reserve,
                )
                if trial is None:
                    conflict = reduced
            return None, [limit.issue(stage, "INFEASIBLE_POOL") for limit in conflict]
        return None, []
    if not result.success or result.x is None or not np.all(np.isfinite(result.x)):
        _stop(stage, "OPTIMIZER_FAILED", "MILP", message=result.message)
    solution = np.rint(result.x)
    actual = matrix @ solution
    if (np.max(np.abs(solution - result.x), initial=0) > _TOL
            or np.any(solution < lower) or np.any(solution > upper)
            or np.any(actual < row_lows) or np.any(actual > row_highs)):
        _stop(stage, "OPTIMIZER_FAILED", "MILP_RESIDUAL", message="Invalid integer solver solution")
    return dict(zip(ids, map(int, solution[:n]))), []


def _rank(pool, weights):
    return sorted(pool.selected, key=lambda alpha_id: (-weights.get(alpha_id, 0), alpha_id))


def _resolve_support(pool, weights, required, *, eligible_ids=None):
    supers = tuple(alpha_id for alpha_id in pool.ids if pool.alpha_types[alpha_id] == "SUPER")
    eligible_ids = pool.selected if eligible_ids is None else eligible_ids
    eligible_super = bool((eligible_ids - pool.blacklist).intersection(supers))
    proposed = floor(pool.total * pool.super_share + Fraction(1, 2)) if eligible_super else 0
    required = set(required) | set(pool.reserve)
    seed, issues = _integer_solution(
        pool, required=required, extra=(_Limit("SUPER_BUDGET", supers, upper=proposed),),
        budget_objective=-1,
    )
    if seed is None:
        seed, issues = _integer_solution(pool, required=required, budget_objective=1, explain=True)
    if seed is None:
        diagnostics = issues or [_diagnostic("feasibility", "INFEASIBLE_POOL", "JOINT_CONSTRAINTS", pool.ids)]
        if pool.reserve:
            diagnostics.append(_diagnostic(
                "feasibility", "INFEASIBLE_POOL", "RESERVE_FLOOR", pool.reserve,
                minimum=sum(pool.reserve.values()), message="Reserve must fit the joint hard constraints",
            ))
        raise _Failure("INFEASIBLE_POOL", diagnostics)

    budget = sum(seed[alpha_id] for alpha_id in supers)
    split_constraint = (_Limit("SUPER_BUDGET", supers, budget, budget),)
    allowed = set(pool.selected)
    for alpha_id in _rank(pool, weights):
        if alpha_id in required:
            continue
        trial, _ = _integer_solution(pool, required=required | {alpha_id}, allowed=allowed,
                                     extra=split_constraint)
        if trial is None:
            allowed.remove(alpha_id)
        else:
            required.add(alpha_id)
    return required | {alpha_id for alpha_id in pool.fixed if pool.before[alpha_id]}, proposed, budget



def _type_split(pool, points):
    return {kind: sum(points[alpha_id] or 0 for alpha_id in pool.ids if pool.alpha_types[alpha_id] == kind)
            for kind in _TYPES}


def _target_lp(pool, support, reference, budget, weights):
    ordered = [alpha_id for alpha_id in _rank(pool, weights) if alpha_id in support]
    if not ordered:
        return {alpha_id: Fraction(pool.before[alpha_id] or 0) for alpha_id in pool.ids}
    n = len(ordered)
    fixed = {i: (pool.before[i] or 0) if i in pool.fixed else 0 for i in pool.ids}
    bounds = [(max(pool.lower[i], pool.reserve.get(i, 0)), pool.upper[i]) for i in ordered]
    bounds += [(0, None)] * n
    membership = [int(pool.alpha_types[i] == "SUPER") for i in ordered]
    equalities = [[1] * n + [0] * n, membership + [0] * n]
    totals = [pool.total - sum(fixed.values()), budget - _type_split(pool, fixed)["SUPER"]]
    inequalities, maxima = [], []
    for limit in pool.limits:
        if limit.code == "GROUP_CAP":
            inequalities.append([int(i in limit.ids) for i in ordered] + [0] * n)
            maxima.append(limit.upper - sum(fixed[i] for i in limit.ids))
    for j, alpha_id in enumerate(ordered):
        for sign in (1, -1):
            row = [0] * (2 * n)
            row[j], row[n + j] = sign, -1
            inequalities.append(row)
            maxima.append(sign * float(reference[alpha_id]))

    def solve(objective):
        try:
            result = linprog(
                objective, A_ub=inequalities, b_ub=maxima, A_eq=equalities,
                b_eq=totals, bounds=bounds, method="highs",
                options={"primal_feasibility_tolerance": _TOL, "dual_feasibility_tolerance": _TOL},
            )
        except (ValueError, RuntimeError) as exc:
            _stop("target", "OPTIMIZER_FAILED", "TARGET_LP", ordered, message=str(exc))
        if not result.success or result.x is None or not np.all(np.isfinite(result.x)):
            _stop("target", "OPTIMIZER_FAILED", "TARGET_LP", ordered, message=result.message)
        if (np.any(np.asarray(inequalities) @ result.x > np.asarray(maxima) + _TOL)
                or np.any(np.abs(np.asarray(equalities) @ result.x - totals) > _TOL)
                or any(value < lo - _TOL or (hi is not None and value > hi + _TOL)
                       for value, (lo, hi) in zip(result.x, bounds))):
            _stop("target", "OPTIMIZER_FAILED", "TARGET_LP_RESIDUAL", ordered)
        return result

    objective = [0] * n + [1] * n
    result = solve(objective)
    equalities.append(objective)
    totals.append(result.fun)
    for j in range(n):
        objective = [0] * (2 * n)
        objective[j] = -1
        result = solve(objective)
        bounds[j] = (result.x[j], result.x[j])
    target = {**fixed, **dict(zip(ordered, map(float, result.x[:n])))}
    return {alpha_id: _fraction(value) for alpha_id, value in target.items()}


def _continuous_target(pool, support, super_budget, weights):
    budgets = {"REGULAR": pool.total - super_budget, "SUPER": super_budget}
    fixed = {i: Fraction((pool.before[i] or 0) if i in pool.fixed else 0) for i in pool.ids}
    active = tuple(sorted(set(support) - pool.fixed))
    weights = {i: _fraction(weights.get(i, 0)) for i in active}
    groups = [limit for limit in pool.limits if limit.code == "GROUP_CAP"]
    group_members = [set(limit.ids) for limit in groups]

    def increments(points, available):
        split = _type_split(pool, points)
        direction = {}
        for kind in _TYPES:
            members = [i for i in available if pool.alpha_types[i] == kind]
            remaining = budgets[kind] - split[kind]
            weight_sum = sum(weights[i] for i in members)
            for i in members:
                share = weights[i] / weight_sum if weight_sum else Fraction(1, len(members))
                direction[i] = remaining * share
        return direction

    reference = fixed.copy()
    reference.update(increments(fixed, active))
    target = fixed.copy()
    target.update({i: Fraction(max(pool.lower[i], pool.reserve.get(i, 0))) for i in active})
    while _type_split(pool, target) != budgets:
        saturated = set().union(*(members for limit, members in zip(groups, group_members)
                                   if sum(target[i] for i in members) >= limit.upper))
        available = [i for i in active if i not in saturated and target[i] < pool.upper[i]]
        direction = {i: change for i, change in increments(target, available).items() if change > 0}
        if not direction:
            break
        factor = min(Fraction(1), *((pool.upper[i] - target[i]) / change for i, change in direction.items()))
        for limit, members in zip(groups, group_members):
            growth = sum(direction.get(i, 0) for i in members)
            if growth:
                factor = min(factor, (limit.upper - sum(target[i] for i in members)) / growth)
        if factor <= 0:
            break
        for i, change in direction.items():
            target[i] += factor * change

    used_lp = _type_split(pool, target) != budgets
    if used_lp:
        target = _target_lp(pool, support, reference, super_budget, weights)
    if any(abs(float(actual - budgets[kind])) > _TOL for kind, actual in _type_split(pool, target).items()):
        _stop("target", "OPTIMIZER_FAILED", "TARGET_RESIDUAL", pool.ids)

    saturated_caps = []
    for limit in pool.limits:
        if limit.code in {"GROUP_CAP", "TYPE_POINTS"}:
            value = float(sum(target[i] for i in limit.ids))
            if limit.upper is not None and abs(value - limit.upper) <= _TOL:
                saturated_caps.append(limit.issue("target", "CAP_SATURATED", actual=value, capacity=limit.upper))
    for i in active:
        if abs(float(target[i] - pool.upper[i])) <= _TOL:
            saturated_caps.append(_diagnostic("target", "CAP_SATURATED", "ALPHA_UPPER", (i,),
                                              maximum=pool.upper[i], actual=float(target[i]),
                                              capacity=pool.upper[i]))
    details = dict(
        saturated_caps=saturated_caps,
        redistributed_points=float(sum(max(0, target[i] - reference[i]) for i in pool.ids)),
        used_lp=used_lp,
    )
    return target, details


def check_pool_feasibility(
    candidate_ids: Iterable[str], total_points: int, constraints: Mapping | _Pool | None = None,
    *, reference_weights: Mapping[str, float] | None = None,
) -> Record:
    """Resolve an integer-feasible split/support and its continuous target.

    A constraint mapping uses EffectiveRules keys and may supply before_points_by_id,
    fixed_ids, selected_ids, alpha_types, groups_by_id, blacklist_ids, reserve_share,
    reserve_by_id, and method_max_point_share. IDs describe the full scope.
    """
    try:
        ids = tuple(sorted(set(candidate_ids)))
        pool = _pool_from_mapping(ids, total_points, constraints)
        weights = dict.fromkeys(pool.selected, 1.0) if reference_weights is None else reference_weights
        if any(not np.isfinite(value) or value < 0 for value in weights.values()):
            raise ValueError("Reference weights must be finite and nonnegative")
        pool = _with_reserve(pool, weights)
        support, proposed, budget = _resolve_support(pool, weights, ())
        target, details = _continuous_target(pool, support, budget, weights)
        return dict(
            feasibility="FEASIBLE", diagnostics=[], support=sorted(support),
            continuous_target_by_id={i: float(value) for i, value in target.items()},
            reserve_by_id=pool.reserve,
            budget_split=_budget_report(pool, proposed, budget),
            **details,
        )
    except _Failure as exc:
        return exc.result()
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        return _invalid("feasibility", exc)


def _invalid(stage, exc):
    return dict(feasibility="BLOCKED", diagnostics=[
        _diagnostic(stage, "INVALID_INPUT", "INPUT", message=str(exc)),
    ])


def _train_matrix(ids, train_pnl_matrix, column_ids):
    try:
        if isinstance(train_pnl_matrix, Mapping):
            matrix = np.column_stack([train_pnl_matrix[alpha_id] for alpha_id in ids])
        else:
            index = {alpha_id: j for j, alpha_id in enumerate(column_ids)}
            raw = np.asarray(train_pnl_matrix, dtype=float)
            if raw.ndim != 2 or raw.shape[1] != len(index):
                raise ValueError("Train PnL must have observations in rows and one column per input ID")
            matrix = raw[:, [index[alpha_id] for alpha_id in ids]]
        matrix = np.asarray(matrix, dtype=float)
    except (TypeError, ValueError, KeyError) as exc:
        _stop("fit", "DEGENERATE_PNL", "TRAIN_PNL", ids, message=str(exc))
    if matrix.ndim != 2 or matrix.shape[0] < 2 or not np.all(np.isfinite(matrix)):
        _stop("fit", "DEGENERATE_PNL", "TRAIN_PNL", ids, message="Train PnL must be finite and aligned")
    return matrix


def _quality_scores(ids, quality_by_id):
    scores = []
    for alpha_id in ids:
        quality = quality_by_id.get(alpha_id)
        if isinstance(quality, Mapping):
            for key in ("quality_score", "effective_q", "q_effective", "score", "quality", "q"):
                if quality.get(key) is not None:
                    quality = quality[key]
                    break
            else:
                quality = None
        try:
            score = float(quality)
        except (ValueError, TypeError):
            score = np.nan
        if not np.isfinite(score):
            _stop("fit", "OPTIMIZER_FAILED", "MISSING_QUALITY", (alpha_id,))
        scores.append(score)
    return np.asarray(scores)


def _cluster_sizes(ids, clusters):
    if not clusters:
        return dict.fromkeys(ids, 1)
    membership = {}
    size_by_cluster = {}
    if isinstance(clusters, Mapping) and not any(isinstance(v, (list, tuple, set, frozenset))
                                                 for v in clusters.values()):
        for alpha_id, label in clusters.items():
            if label is not None:
                membership[alpha_id] = label
                size_by_cluster[label] = size_by_cluster.get(label, 0) + 1
    else:
        groups = clusters.values() if isinstance(clusters, Mapping) else clusters
        for j, members in enumerate(groups):
            members = set(members)
            size_by_cluster[j] = len(members)
            membership.update(dict.fromkeys(members, j))
    return {alpha_id: size_by_cluster.get(membership.get(alpha_id), 1) for alpha_id in ids}


def _pair_value(correlations, a, b):
    pair = (a, b)
    value = correlations.get(f"{a}|{b}")
    if value is None:
        value = correlations.get(pair, correlations.get(json.dumps(pair, separators=(",", ":"), ensure_ascii=False)))
    if isinstance(value, Mapping):
        value = value.get("value")
    try:
        value = float(value)
    except (TypeError, ValueError):
        value = np.nan
    if not np.isfinite(value) or not -1 <= value <= 1:
        _stop("fit", "OPTIMIZER_FAILED", "MISSING_PAIR_CORRELATION", pair,
              message="MDC requires finite Train correlation evidence for every pair")
    return value


def _method_share(method, n, config):
    share = config.get("method_max_point_share")
    if share is not None:
        share = _share(share)
    if method == "shrinkage_max_sharpe" and n:
        default = max(Fraction(1, 5), Fraction(1, n))
        return default if share is None else min(share, default)
    return share


def _fit_slsqp(method, ids, sigma, means, vol, share):
    n = len(ids)
    constraints = ()
    if method == "risk_parity":
        sigma = sigma + _EPS * np.eye(n)
        bounds = Bounds(np.full(n, _EPS), np.full(n, np.inf))
        start = 1 / vol
        start /= max(1.0, float(np.median(start)))

        def objective(x):
            return 0.5 * (x @ sigma @ x) - np.log(x).sum() / n

        def jacobian(x):
            return sigma @ x - 1 / (n * x)
    else:
        cap = float(share) if method == "shrinkage_max_sharpe" else 1.0
        if share is not None and method == "shrinkage_max_sharpe" and share * n < 1:
            _stop("fit", "INFEASIBLE_POOL", "METHOD_CAP", ids, infeasible=True,
                  minimum=1, capacity=float(share * n))
        start = np.full(n, 1 / n)
        bounds = Bounds(np.zeros(n), np.full(n, cap))
        constraints = (LinearConstraint(np.ones((1, n)), 1, 1),)

        def objective(x):
            var = float(x @ sigma @ x)
            if method == "min_variance":
                return var
            return -float(x @ means) / np.sqrt(max(var, _EPS))

        def jacobian(x):
            sigma_x = sigma @ x
            if method == "min_variance":
                return 2 * sigma_x
            var = float(x @ sigma_x)
            if var <= _EPS:
                return -means / np.sqrt(_EPS)
            return -means / np.sqrt(var) + (x @ means) * sigma_x / var ** 1.5

    try:
        result = minimize(objective, start, jac=jacobian, method="SLSQP", constraints=constraints,
                          bounds=bounds, options={"maxiter": 250, "ftol": 1e-11})
    except (ValueError, RuntimeError, FloatingPointError) as exc:
        _stop("fit", "OPTIMIZER_FAILED", "SLSQP", ids, message=str(exc))
    if not result.success or not np.isfinite(result.fun) or not np.all(np.isfinite(result.x)):
        _stop("fit", "OPTIMIZER_FAILED", "SLSQP", ids, message=result.message)
    if (np.any(result.x < bounds.lb - _TOL) or np.any(result.x > bounds.ub + _TOL)
            or (constraints and abs(result.x.sum() - 1) > _TOL)):
        _stop("fit", "OPTIMIZER_FAILED", "SLSQP_RESIDUAL", ids)
    return np.clip(result.x, bounds.lb, bounds.ub)


def _greedy_completion(pool, required, allowed, *, final=False):
    if final:
        trial = _with_reserve(pool, dict.fromkeys(required, 1))
        return _integer_solution(trial, required=required, allowed=required)[0] is not None
    k_max = min(pool.min_alphas, len(allowed))
    if not k_max or not pool.reserve_share:
        return _integer_solution(pool, required=required, allowed=allowed)[0] is not None
    fixed_count = sum(bool(pool.before[i]) for i in pool.fixed)
    minimum = max(len(required), pool.min_alphas - fixed_count, 0)
    for k in range(min(minimum, k_max), k_max + 1):
        count_max = k if k < k_max else None
        count = _Limit("GREEDY_COUNT", tuple(sorted(allowed)), max(k, minimum), count_max, count=True)
        reserve = (k, ceil(pool.total * pool.reserve_share / k)) if k else None
        if _integer_solution(pool, allowed=allowed, required=required, extra=(count,),
                             greedy_reserve=reserve)[0] is not None:
            return True
    return False


def _greedy_fit(ids, matrix, pool):
    selected = set()
    all_ids = set(ids)
    if not _greedy_completion(pool, selected, all_ids):
        _stop("fit", "INFEASIBLE_POOL", "GREEDY_COMPLETION", ids, infeasible=True,
              message="No greedy support can satisfy the joint constraints and reserve")
    previous = -np.inf
    combined = np.zeros(matrix.shape[0])
    score_path = []
    while len(selected) < min(len(ids), pool.max_alphas):
        final = _greedy_completion(pool, selected, all_ids, final=True)
        scored = []
        for j, alpha_id in enumerate(ids):
            if alpha_id not in selected:
                pnl = (combined + matrix[:, j]) / (len(selected) + 1)
                volatility = np.std(pnl, ddof=1)
                if np.isfinite(volatility) and volatility > _EPS:
                    score = float(np.mean(pnl) / volatility)
                    if np.isfinite(score):
                        scored.append((score, alpha_id, j))
        best = next(
            ((score, alpha_id, j) for score, alpha_id, j in sorted(scored, key=lambda t: (-t[0], t[1]))
             if _greedy_completion(pool, selected | {alpha_id}, all_ids)),
            None,
        )
        if best is None:
            if final:
                break
            _stop("fit", "DEGENERATE_PNL", "GREEDY_SHARPE", all_ids - selected,
                  message="No candidate with defined Train Sharpe can complete the support")
        score, alpha_id, j = best
        if final and score - previous <= _EPS:
            break
        selected.add(alpha_id)
        combined += matrix[:, j]
        previous = score
        score_path.append({"alpha_id": alpha_id, "train_sharpe": score})
    if not _greedy_completion(pool, selected, all_ids, final=True):
        _stop("fit", "INFEASIBLE_POOL", "GREEDY_COMPLETION", selected, infeasible=True)
    return np.array([float(i in selected) for i in ids]), score_path


def _fit(method, ids, train_pnl_matrix, quality_by_id, pair_correlations, clusters,
         config, column_ids, pool):
    if method not in SUPPORTED_METHODS:
        raise ValueError(f"Unsupported Osmosis method: {method}")
    n = len(ids)
    options = {
        "shrinkage": float(_share(config.get("shrinkage", 0.25))),
        "mean_shrinkage": float(_share(config.get("mean_shrinkage", 0.25))),
        "quality_temperature": float(config.get("quality_temperature", 0.25)),
        "quality_rank_decay": float(config.get("quality_rank_decay", 0.5)),
        "mdc_lambda": float(config.get("mdc_lambda", 1.0)),
        "seed": _integer(config.get("seed", 0)),
        "algorithm_version": config.get("algorithm_version", "osmosis-d4-d5-v1"),
    }
    if not np.all(np.isfinite([options[key] for key in ("quality_temperature", "quality_rank_decay", "mdc_lambda")])):
        raise ValueError("Quality and MDC parameters must be finite")
    share = _method_share(method, n, config)
    if share is not None:
        options["method_max_point_share"] = float(share)
    details = {"parameters": options}
    if not n:
        return {}, details, None

    covariance = None
    if method == "equal_weight":
        values = np.ones(n)
    elif method in {"mixed_quality", "mdc"}:
        quality = _quality_scores(ids, quality_by_id or {})
        if method == "mixed_quality":
            tau, gamma = options["quality_temperature"], options["quality_rank_decay"]
            if tau <= 0 or gamma < 0:
                raise ValueError("Quality temperature must be positive and rank decay nonnegative")
            sizes = _cluster_sizes(ids, clusters)
            rank = sorted(range(n), key=lambda j: (-quality[j], ids[j]))
            values = np.zeros(n)
            for position, j in enumerate(rank, 1):
                values[j] = np.exp((quality[j] - quality.max()) / tau) * position ** -gamma / sizes[ids[j]]
        else:
            lam = options["mdc_lambda"]
            if lam < 0:
                raise ValueError("MDC lambda must be nonnegative")
            positive = np.zeros(n)
            for j, k in combinations(range(n), 2):
                penalty = max(0, _pair_value(pair_correlations or {}, ids[j], ids[k]))
                positive[j] += penalty
                positive[k] += penalty
            values = np.maximum(0, quality) / (1 + lam * positive / max(1, n - 1))
    else:
        matrix = _train_matrix(ids, train_pnl_matrix, column_ids)
        vol = np.std(matrix, axis=0, ddof=1)
        if not np.all(np.isfinite(vol)) or not np.any(vol > 0):
            _stop("fit", "DEGENERATE_PNL", "TRAIN_VARIANCE", ids)
        matrix = matrix / np.median(vol[vol > 0])
        means = matrix.mean(axis=0)
        sample = np.atleast_2d(np.cov(matrix, rowvar=False, ddof=1))
        if not np.all(np.isfinite(sample)) or not np.all(np.isfinite(means)):
            _stop("fit", "DEGENERATE_PNL", "TRAIN_COVARIANCE", ids)
        vol = np.sqrt(sample.diagonal())
        shrinkage = options["shrinkage"]
        covariance = (1 - shrinkage) * sample + shrinkage * np.diag(sample.diagonal())
        mean_mix = options["mean_shrinkage"]
        means = (1 - mean_mix) * means + mean_mix * np.median(means)

        if method in {"inverse_vol", "risk_parity"} and np.any(vol <= _EPS):
            _stop("fit", "DEGENERATE_PNL", "POSITIVE_VARIANCE", (ids[j] for j in np.where(vol <= _EPS)[0]))
        if method == "inverse_vol":
            values = 1 / vol
        elif method == "greedy_sharpe":
            if pool is None:
                total = config.get("total_points", n)
                pool = _pool_from_mapping(ids, total, config)
            values, details["greedy_path"] = _greedy_fit(ids, matrix, pool)
            if not np.any(values):
                return {}, details, None
        else:
            values = _fit_slsqp(method, ids, covariance, means, vol, share)

    total = values.sum()
    if not np.isfinite(total) or total <= 0:
        _stop("fit", "OPTIMIZER_FAILED", "ZERO_REFERENCE_WEIGHT", ids,
              message="The fit produced no positive reference weight")
    weights = dict(zip(ids, map(float, values / total)))
    if method == "equal_weight":
        details["theoretical_weights_by_id"] = weights.copy()
    return weights, details, covariance


def fit_method_weights(
    method: str, candidate_ids: Iterable[str], train_pnl_matrix,
    quality_by_id: Mapping | None = None, pair_correlations: Mapping | None = None,
    clusters=None, config: Mapping | None = None, *,
    train_column_ids: Iterable[str] | None = None, constraints: Mapping | _Pool | None = None,
) -> Record:
    """Fit reference weights on Train only. Array columns follow the supplied ID order."""
    try:
        original_ids = tuple(candidate_ids)
        ids = tuple(sorted(set(original_ids)))
        if len(ids) != len(original_ids):
            raise ValueError("Train candidate IDs must be unique")
        options = _options(config)
        pool = constraints
        if constraints is not None and not isinstance(constraints, _Pool):
            scope_ids = set(ids) | set(constraints.get("before_points_by_id", {}))
            pool = _pool_from_mapping(scope_ids, constraints.get("total_points", len(ids)), constraints,
                                      mutable=ids)
        columns = original_ids if train_column_ids is None else tuple(train_column_ids)
        weights, details, _ = _fit(method, ids, train_pnl_matrix, quality_by_id, pair_correlations,
                                   clusters, options, columns, pool)
        return dict(feasibility="FEASIBLE", diagnostics=[], weights_by_id=weights, **details)
    except _Failure as exc:
        return exc.result()
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        return _invalid("fit", exc)



def blend_partial_rebalance(
    before_points_by_id: Points, target_points_by_id: Mapping[str, Any],
    fixed_ids: Iterable[str], mutable_ids: Iterable[str], total_points: int, step=0.25,
) -> Record:
    """Blend on the free budget using exact rationals, leaving fixed native points intact."""
    fixed, mutable = set(fixed_ids), set(mutable_ids)
    if fixed & mutable or fixed | mutable != set(before_points_by_id):
        raise ValueError("Fixed and mutable IDs must partition the known native scope")
    step = _share(step)
    total_points = _integer(total_points)
    before = {i: 0 if value is None else _integer(value) for i, value in before_points_by_id.items()}
    free = total_points - sum(before[i] for i in fixed)
    if free < 0:
        raise ValueError("Fixed positions exceed the total budget")
    current_total = sum(before[i] for i in mutable)
    initial = bool(mutable) and not current_total
    target = {i: _fraction(target_points_by_id.get(i, 0)) for i in mutable}
    continuous = {}
    for alpha_id in sorted(before):
        if alpha_id in fixed:
            continuous[alpha_id] = Fraction(before[alpha_id])
        elif not current_total:
            continuous[alpha_id] = target[alpha_id]
        else:
            current = Fraction(free * before[alpha_id], current_total)
            continuous[alpha_id] = (1 - step) * current + step * target[alpha_id]
    return dict(
        continuous_points=continuous, fixed_points={i: before_points_by_id[i] for i in sorted(fixed)},
        initial_funding=initial, funding_label="Cấp điểm lần đầu" if initial else None,
    )


def deterministic_largest_remainder_round(
    continuous_points: Mapping[str, Any], fixed_points: Points, mutable_ids: Iterable[str],
    total_points: int, constraints: Mapping | _Pool | None = None,
) -> Record:
    """Grant each remainder point only when a feasible floor/ceiling completion remains."""
    try:
        mutable = set(mutable_ids)
        fixed = set(fixed_points)
        if mutable & fixed or not mutable <= continuous_points.keys():
            raise ValueError("Rounding requires disjoint fixed and mutable IDs and every mutable quota")
        ids = fixed | mutable
        before = None
        if not isinstance(constraints, _Pool):
            before = {**dict.fromkeys(ids), **(constraints or {}).get("before_points_by_id", {}), **fixed_points}
        pool = _pool_from_mapping(ids, total_points, constraints, before=before, fixed=fixed, mutable=mutable)
        if any(pool.before[i] != fixed_points[i] for i in fixed):
            raise ValueError("Fixed native points must match the allocation constraints")

        floors, remainders, choices = {}, {}, {}
        for i in sorted(mutable):
            quota = _fraction(continuous_points[i])
            if quota < 0:
                raise ValueError("Cannot round a negative point quota")
            floors[i] = floor(quota)
            remainder = quota - floors[i]
            choices[i] = (floors[i], ceil(quota))
            if remainder > 0:
                remainders[i] = round(remainder * 10**12)

        remaining = total_points - sum(floors.values()) - sum(value or 0 for value in fixed_points.values())
        seed, issues = _integer_solution(pool, rounding=choices, explain=True)
        if seed is None:
            diagnostic = _diagnostic(
                "rounding", "ROUNDING_NO_COMPLETION", "FLOOR_CEILING", mutable,
                minimum=0, maximum=len(remainders), actual=remaining,
                message="The configured step has no feasible floor/ceiling completion",
            )
            raise _Failure("INFEASIBLE_POOL", [diagnostic, *issues])

        skipped = []
        for i in sorted(remainders, key=lambda alpha_id: (-remainders[alpha_id], alpha_id)):
            if not remaining:
                break
            plus_one = floors[i] + 1
            if seed[i] != plus_one:
                choices[i] = (plus_one, plus_one)
                trial, issues = _integer_solution(pool, rounding=choices, explain=True)
                if trial is None:
                    choices[i] = (floors[i], floors[i])
                    skipped.append({"alpha_id": i, "binding_constraints": issues})
                    continue
                seed = trial
            choices[i] = (plus_one, plus_one)
            floors[i] = plus_one
            remaining -= 1
        if remaining:
            _stop("rounding", "OPTIMIZER_FAILED", "ROUNDING_RESIDUAL", mutable, actual=remaining)
        return dict(
            feasibility="FEASIBLE", diagnostics=[], integer_points={**floors, **fixed_points},
            skipped_remainders=skipped,
        )
    except _Failure as exc:
        return exc.result()
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        return _invalid("rounding", exc)


def verify_integer_allocation(
    integer_points: Points, before_points_by_id: Points, fixed_ids: Iterable[str],
    mutable_ids: Iterable[str], total_points: int, constraints: Mapping | _Pool | None = None,
) -> Record:
    """Verify projected points by integer arithmetic and build a full native wire target."""
    try:
        fixed, mutable = set(fixed_ids), set(mutable_ids)
        ids = fixed | mutable
        if fixed & mutable or ids != set(before_points_by_id) or ids != set(integer_points):
            raise ValueError("Verification requires a complete scope partition and point map")
        pool = _pool_from_mapping(ids, total_points, constraints, before=before_points_by_id,
                                  fixed=fixed, mutable=mutable)
        if pool.before != before_points_by_id:
            raise ValueError("Native before points must match the allocation constraints")
        invalid = [
            i for i in pool.ids
            if (integer_points[i] is None and i not in pool.fixed)
            or (integer_points[i] is not None and
                (isinstance(integer_points[i], bool) or not isinstance(integer_points[i], Integral)
                 or integer_points[i] < 0))
        ]
        if invalid:
            _stop("post_rounding", "INFEASIBLE_POOL", "INTEGER_POINTS", invalid, infeasible=True)
        points = {i: int(integer_points[i] or 0) for i in pool.ids}
        code = "INFEASIBLE_POOL"
        issues = []
        for limit in pool.limits:
            actual = sum(int(points[i] > 0) if limit.count else points[i] for i in limit.ids)
            if actual < limit.lower:
                issues.append(limit.issue("post_rounding", code, actual=actual, shortfall=limit.lower - actual))
            elif limit.upper is not None and actual > limit.upper:
                issues.append(limit.issue("post_rounding", code, actual=actual, shortfall=actual - limit.upper))
        for i, value in points.items():
            old = pool.before[i] or 0

            def issue(constraint, minimum=None, maximum=None, *, actual=value):
                issues.append(_diagnostic("post_rounding", code, constraint, (i,), actual=actual,
                                          minimum=minimum, maximum=maximum,
                                          alpha_type=pool.alpha_types[i]))

            if i in pool.fixed and integer_points[i] != pool.before[i]:
                issue("FIXED_NATIVE_POINTS", old, old, actual=integer_points[i])
            if i not in pool.fixed and i not in pool.selected and value > old:
                issue("OUTSIDE_SELECTION", maximum=old)
            if i in pool.blacklist and value > old:
                issue("BLACKLIST", maximum=old)
            if value > pool.rule_upper[i] or (value and value < pool.lower[i]):
                issue("ALPHA_BOUNDS", pool.lower[i], pool.rule_upper[i])
            if pool.method_upper is not None and value > pool.method_upper:
                issue("METHOD_CAP", maximum=pool.method_upper)
            if value < pool.reserve.get(i, 0):
                issue("RESERVE_FLOOR", minimum=pool.reserve[i])
        if issues:
            raise _Failure(code, issues)

        target = {i: pool.before[i] if value == (pool.before[i] or 0) else value or None
                  for i, value in points.items()}
        try:
            order = order_changes(pool.before, target, native_cap=pool.total, frozen=pool.fixed)
        except ValueError as exc:
            _stop("ordering", "INFEASIBLE_POOL", str(exc), infeasible=True)
        for change in order["changes"]:
            change["delta"] = (change["target_points"] or 0) - (change["before_points"] or 0)
        return dict(
            feasibility="FEASIBLE", diagnostics=[], target_state_json=target, **order,
            projected_integer_by_id=points,
        )
    except _Failure as exc:
        return {**exc.result(), "target_state_json": None, "changes": []}
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        return {**_invalid("post_rounding", exc), "target_state_json": None, "changes": []}


def _budget_report(pool, proposed, budget):
    return {
        "proposed": {"REGULAR": pool.total - proposed, "SUPER": proposed},
        "feasible": {"REGULAR": pool.total - budget, "SUPER": budget},
        "super_delta": budget - proposed,
    }


def _allocation_groups(pool, points):
    groups = {
        **pool.groups,
        **{("type", kind): tuple(i for i in pool.ids if pool.alpha_types[i] == kind) for kind in _TYPES},
    }
    total = sum(value or 0 for value in points.values())
    return [
        dict(dimension=dimension, group=label, points=value, share=value / total if total else None)
        for (dimension, label), members in sorted(groups.items())
        for value in [sum(points[i] or 0 for i in members)]
    ]


def _native_scope(scope_state):
    before, types = {}, {}
    for i, row in scope_state.items():
        if isinstance(row, Mapping):
            if row.get("points_present") is False or "osmosis_points" not in row:
                _stop("feasibility", "MISSING_NATIVE_POINTS", "SCOPE_STATE", (i,))
            before[i] = row["osmosis_points"]
            alpha_type = row.get("type") or row.get("alpha_type")
            if alpha_type is not None:
                types[i] = alpha_type
        else:
            before[i] = row
    return before, types


def compute_allocation_plan(
    method, cohort_ids, selected_ids, fixed_ids, scope_state, eligibility_by_id,
    train_pnl_matrix, quality_by_id, pair_correlations, clusters, policy, effective_rules, config,
) -> Record:
    """Compute an allocation preview from resolved rules and the locked Train cohort.

    A NumPy PnL matrix has observations in rows and follows cohort_ids for its
    column order. A mapping of Alpha ID to aligned Train observations also works.
    A blocked preview has no native target and no changes.
    """
    allocation = {"changes": [], "post_checks": [], "diagnostics": []}
    stage = "feasibility"
    try:
        before, types = _native_scope(scope_state)
        cohort, requested = tuple(cohort_ids), set(selected_ids)
        if len(cohort) != len(set(cohort)) or not set(cohort) <= before.keys() or not requested <= set(cohort):
            raise ValueError("Selected IDs must belong to the locked Train cohort and native scope")
        options = _options(config)
        policy = policy or {}
        fixed = (set(fixed_ids) | set(policy.get("protect_ids", ())).intersection(before)
                 | {i for i in before if eligibility_by_id.get(i, {}).get("writable") is not True})
        selected = tuple(sorted(requested - fixed))
        def _extract_groups(entry: Mapping[str, Any]) -> dict[str, Any]:
            raw_groups = entry.get("groups")
            if isinstance(raw_groups, Mapping):
                return dict(raw_groups)
            return {
                k: entry[k]
                for k in ("dataset", "dataset_tags", "neutralization", "family", "primary_field")
                if k in entry and entry[k] is not None
            }

        groups = {i: _extract_groups(eligibility_by_id.get(i, {})) for i in before}
        for i in before:
            el_entry = eligibility_by_id.get(i, {})
            types.setdefault(i, el_entry.get("type") or el_entry.get("alpha_type") or "REGULAR")
        pool = _make_pool(
            before, selected, before, fixed, types, groups, effective_rules["total_points"],
            effective_rules, options, policy.get("blacklist_ids", ()), _method_share(method, len(selected), options),
        )
        allocation.update(
            shortlist=list(selected), before=pool.before, totals={"before": sum(v or 0 for v in pool.before.values()),
                                                                "target": None, "projected": None},
            reasons_by_id={
                i: list(eligibility_by_id.get(i, {}).get("reasons") or eligibility_by_id.get(i, {}).get("eligibility_reasons") or ())
                for i in pool.ids
            },
            groups={"before": _allocation_groups(pool, pool.before), "target": [], "projected": []},
        )
        # Report a hard pool failure even when its Train data cannot be fitted.
        seed, issues = _integer_solution(pool, explain=True)
        if seed is None:
            raise _Failure("INFEASIBLE_POOL", issues or [
                _diagnostic(stage, "INFEASIBLE_POOL", "JOINT_CONSTRAINTS", pool.ids),
            ])

        stage = "fit"
        weights, fit, covariance = _fit(
            method, selected, train_pnl_matrix, quality_by_id, pair_correlations, clusters, options, cohort, pool,
        )
        allocation.update(reference_weights_by_id=weights, fit=fit)
        stage = "feasibility"
        required = ()
        if method == "greedy_sharpe":
            required = frozenset(i for i, weight in weights.items() if weight > 0)
            target_pool = replace(pool, selected=required)
        else:
            target_pool = pool
        target_pool = _with_reserve(target_pool, weights)
        support, proposed, budget = _resolve_support(target_pool, weights, required, eligible_ids=pool.selected)
        pool = replace(pool, reserve=target_pool.reserve)
        allocation.update(
            support=sorted(support), reserve_by_id=pool.reserve,
            budget_split=_budget_report(pool, proposed, budget),
        )

        stage = "target"
        target, details = _continuous_target(target_pool, support, budget, weights)
        allocation.update(continuous_target_by_id={i: float(value) for i, value in target.items()}, **details)
        allocation["groups"]["target"] = _allocation_groups(pool, allocation["continuous_target_by_id"])
        allocation["totals"]["target"] = pool.total
        mutable_target = sum(target[i] for i in selected)
        cap_weights = np.array([float(target[i] / mutable_target) if mutable_target else 0 for i in selected])
        if method == "equal_weight":
            allocation["cap_feasible_weights_by_id"] = dict(zip(selected, map(float, cap_weights)))
        if method == "risk_parity" and covariance is not None:
            contributions = cap_weights * ((covariance + _EPS * np.eye(len(selected))) @ cap_weights)
            allocation["post_cap_risk_contributions_by_id"] = dict(zip(selected, map(float, contributions)))

        stage = "blend"
        mutable = set(pool.ids) - pool.fixed
        blend = blend_partial_rebalance(pool.before, target, pool.fixed, mutable, pool.total,
                                        step=options.get("step", 0.25))
        allocation.update(initial_funding=blend["initial_funding"], funding_label=blend["funding_label"],
                          blended_points_by_id={i: float(value) for i, value in blend["continuous_points"].items()})
        rounded = deterministic_largest_remainder_round(
            blend["continuous_points"], blend["fixed_points"], mutable, pool.total, pool,
        )
        if rounded["feasibility"] != "FEASIBLE":
            raise _Failure(rounded["feasibility"], rounded["diagnostics"])
        allocation["skipped_remainders"] = rounded["skipped_remainders"]

        verified = verify_integer_allocation(rounded["integer_points"], pool.before, pool.fixed, mutable,
                                             pool.total, pool)
        allocation["post_checks"] = verified["diagnostics"]
        if verified["feasibility"] != "FEASIBLE":
            raise _Failure(verified["feasibility"], verified["diagnostics"])
        projected = verified["projected_integer_by_id"]
        allocation.update(
            {key: verified[key] for key in ("order_version", "changes", "effective_cap", "total_before",
                                           "total_after_reductions", "total_target")},
            projected_integer_by_id=projected,
        )
        allocation["totals"]["projected"] = pool.total
        allocation["groups"]["projected"] = _allocation_groups(pool, projected)
        allocation["budget_split"]["post_step"] = _type_split(pool, projected)
        return dict(feasibility="FEASIBLE", diagnostics=[], allocation_json=allocation,
                    target_state_json=verified["target_state_json"])
    except _Failure as exc:
        result = exc.result()
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        result = _invalid(stage, exc)
    allocation["diagnostics"] = result["diagnostics"]
    return {**result, "allocation_json": allocation, "target_state_json": None}
