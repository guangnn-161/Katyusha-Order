"""Offline Direction Radar calculations for resolved, ordered evidence."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Mapping
from datetime import datetime
from math import ceil, exp, frexp, fsum, isfinite, isnan, ldexp, lgamma, log, log1p, sqrt
from random import Random
from statistics import mean, stdev
from sys import float_info


METHOD_VERSION = 1
OPERATOR_FAMILY_VERSION = 1
BOOTSTRAP_RESAMPLES = 9999
SIGNIFICANCE = 0.05
PASS_RATE_PROXY_LABEL = "Đại diện theo ngưỡng Sharpe"
_OPERATOR_FAMILIES = {
    "time_series": (
        "ts_rank", "ts_zscore", "ts_mean", "ts_std_dev", "ts_sum", "ts_min", "ts_max",
        "ts_arg_max", "ts_arg_min", "ts_corr", "ts_covariance", "ts_decay_linear",
        "ts_product", "ts_scale", "ts_backfill",
    ),
    "cross_sectional_group": (
        "group_rank", "group_neutralize", "group_zscore", "group_scale", "group_sum",
        "group_max", "group_min", "group_mean", "group_backfill", "densify", "bucket",
    ),
    "math_transform": (
        "+", "-", "*", "/", "%", "^", "abs", "log", "sign", "max", "min", "signed_power",
        "add", "subtract", "multiply", "divide", "power", "reverse", "inverse", "sqrt", "exp",
    ),
    "conditional_boolean": (
        "?:", "!", "||", "&&", "==", "!=", "<", ">", "<=", ">=",
        "and", "or", "not", "if_else", "is_nan", "trade_when",
    ),
    "global_rank_scale": ("rank", "zscore", "scale", "normalize", "winsorize", "quantile"),
    "lag_shift": ("ts_delay", "ts_delta"),
}
_FAMILY_BY_OPERATOR = {
    operator: family for family, operators in _OPERATOR_FAMILIES.items() for operator in operators
}
_ACTIONS = {
    "GREEN": "Continue researching the direction.",
    "YELLOW": "Gather more evidence or diversify the seed expressions.",
    "RED": "Redesign the expression structure.",
    "DEAD": "Consider stopping work on this direction.",
}


def _finite(value):
    return type(value) is float and isfinite(value) or type(value) is int and abs(value) <= float_info.max


def _clip(value):
    return max(0.0, min(1.0, value))


def _sample(observations):
    values, discarded, tagged = [], [], []
    for position, value in enumerate(observations):
        if _finite(value):
            values.append(value)
            tagged.append({"kind": "FINITE", "value": value})
            continue
        if value is None:
            kind = "NULL"
        elif type(value) is float:
            kind = "NAN" if isnan(value) else "POS_INF" if value > 0 else "NEG_INF"
        else:
            kind = "INVALID"
        tagged.append({"kind": kind})
        discarded.append({"position": position, "reason": kind})
    return values, discarded, tagged


def _beta_fraction(a, b, x):
    """Evaluate the incomplete beta continued fraction with modified Lentz iteration."""
    tiny = 1e-300

    def nonzero(value):
        return value if abs(value) >= tiny else tiny

    c = 1.0
    d = 1 / nonzero(1 - (a + b) * x / (a + 1))
    fraction = d
    for m in range(1, 1001):
        even = 2 * m
        coefficients = (
            m * (b - m) * x / ((a + even - 1) * (a + even)),
            -(a + m) * (a + b + m) * x / ((a + even) * (a + even + 1)),
        )
        for coefficient in coefficients:
            d = 1 / nonzero(1 + coefficient * d)
            c = nonzero(1 + coefficient / c)
            change = c * d
            fraction *= change
        if abs(change - 1.0) <= 3e-15:
            return fraction
    raise ArithmeticError("Incomplete beta continued fraction did not converge.")


def _regularized_beta(x, a, b):
    if x == 0 or x == 1:
        return x
    factor = exp(lgamma(a + b) - lgamma(a) - lgamma(b) + a * log(x) + b * log1p(-x))
    if x < (a + 1) / (a + b + 2):
        return _clip(factor * _beta_fraction(a, b, x) / a)
    return _clip(1 - factor * _beta_fraction(b, a, 1 - x) / b)


def _student_sf(t, df):
    square = t * t
    if square < df:
        tail = (1 - _regularized_beta(square / (df + square), 0.5, df / 2)) / 2
    else:
        tail = _regularized_beta(df / (df + square), df / 2, 0.5) / 2
    return 1 - tail if t < 0 else tail


def _student_95(df):
    # The one-sided 95% quantile lies within this interval for df >= 7.
    low, high = 0.0, 2.0
    for _ in range(54):
        midpoint = (low + high) / 2
        if _student_sf(midpoint, df) > SIGNIFICANCE:
            low = midpoint
        else:
            high = midpoint
    return (low + high) / 2


def wilson_lower_bound(passed: int, total: int) -> float:
    """Return the Wilson lower bound for valid integer counts at z=1.96."""
    if type(passed) is not int or type(total) is not int or not 0 <= passed <= total or total == 0:
        raise ValueError("Expected integer counts with 0 <= passed <= total and total > 0.")
    q = passed / total
    inverse_total = 1 / total
    z = 1.96
    adjustment = z * z * inverse_total
    return _clip((q + adjustment / 2 - z * sqrt((q * (1 - q) + adjustment / 4) * inverse_total))
                 / (1 + adjustment))


def _pass_rate(values, threshold, counts):
    passed, total = counts.get("passed"), counts.get("total")
    if "passed" not in counts and "total" not in counts:
        if not values:
            return None, "UNAVAILABLE", None, None, "The Sharpe proxy requires a finite observation."
        passed = sum(value >= threshold for value in values)
        total = len(values)
        return wilson_lower_bound(passed, total), "SHARPE_THRESHOLD_PROXY", passed, total, None
    try:
        score = wilson_lower_bound(passed, total)
    except ValueError as error:
        return (None, "UNAVAILABLE", passed if type(passed) is int else None,
                total if type(total) is int else None, str(error))
    if counts.get("verified") is not True:
        return None, "UNAVAILABLE", passed, total, "Pass counts lack verification."
    return score, "VERIFIED_CHECKS", passed, total, None


def mann_whitney(current, previous):
    """Compare current and previous Sharpe distributions with half credit for ties."""
    prior = sorted(value for value in previous if _finite(value))
    current = [value for value in current if _finite(value)]
    result = {"u1": None, "n_current": len(current), "n_previous": len(prior), "r": None, "reason": None}
    if not current or not prior:
        return {**result, "reason": "Both samples require a finite observation."}
    doubled_u = sum(bisect_left(prior, value) + bisect_right(prior, value) for value in current)
    return {**result, "u1": doubled_u / 2, "r": doubled_u / (len(current) * len(prior)) - 1}


def _average_ranks(values):
    counts = Counter(values)
    ranks = {}
    first = 1
    for value in sorted(counts):
        count = counts[value]
        ranks[value] = first + (count - 1) / 2
        first += count
    return [ranks[value] for value in values]


def spearman(rounds):
    """Use ordered means or resolved rows with mean, as_of and optional round_id/comparable."""
    rounds = list(rounds)
    structured = [isinstance(row, Mapping) for row in rounds]
    means = [row.get("mean") if resolved else row for row, resolved in zip(rounds, structured)]
    _, _, tagged = _sample(means)
    evidence = [
        {**({key: row[key] for key in ("as_of", "round_id", "comparable") if key in row} if resolved else {}),
         "mean": item.get("value"), "mean_kind": item["kind"]}
        for row, resolved, item in zip(rounds, structured, tagged)
    ]
    result = {"rho": None, "trend": "NOT_EVALUATED", "rounds": evidence, "reason": None}
    if len(means) < 3:
        return {**result, "reason": "At least three chronological round means are required."}
    if not all(_finite(value) for value in means):
        return {**result, "reason": "A required round lacks a finite mean."}
    if any(structured):
        if not all(structured) or any(row.get("comparable", True) is not True for row in rounds):
            return {**result, "reason": "Round evidence is incomplete or incomparable."}
        ids = [row["round_id"] for row in rounds if row.get("round_id") is not None]
        try:
            times = [datetime.fromisoformat(row["as_of"]) for row in rounds]
            chronological = (all(time.utcoffset() is not None for time in times)
                             and all(left < right for left, right in zip(times, times[1:])))
        except (KeyError, TypeError, ValueError):
            chronological = False
        if not chronological or len(ids) != len(set(ids)):
            return {**result, "reason": "Round chronology is ambiguous or round identities repeat."}
    ranks = _average_ranks(means)
    center = (len(ranks) + 1) / 2
    centered = [rank - center for rank in ranks]
    rank_squares = fsum(rank * rank for rank in centered)
    if not rank_squares:
        return {**result, "reason": "Round mean ranks are flat."}
    chronological = [index - center for index in range(1, len(ranks) + 1)]
    rho = fsum(x * y for x, y in zip(chronological, centered)) / sqrt(
        fsum(x * x for x in chronological) * rank_squares,
    )
    trend = "CONVERGING" if rho > 0.5 else "DIVERGING" if rho < -0.3 else "UNCLEAR"
    return {**result, "rho": rho, "trend": trend}


def classify_operator_families(expressions, *, complete=True):
    """Classify each AST occurrence in the verified attempted expression set."""
    expressions = list(expressions)
    grammar_version = None
    if expressions:
        from . import ast_dedup

        grammar_version = ast_dedup.GRAMMAR_VERSION

    per_expression = []
    families, unclassified = Counter(), Counter()
    for position, expression in enumerate(expressions):
        row = {"position": position, "expression": expression, "parsed": False, "reason": None,
               "family_counts": {}, "unclassified_counts": {}, "occurrences": 0}
        per_expression.append(row)
        if not isinstance(expression, str):
            row["reason"] = "Verified expression unavailable."
            continue
        try:
            parsed = ast_dedup.parse_fastexpr(expression)
        except ast_dedup.FastExprSyntaxError as error:
            row.update(reason=error.reason, offset=error.offset)
            continue
        known, unknown = Counter(), Counter()
        for node in ast_dedup.walk(parsed.root):
            if node.kind in {"call", "unary", "binary", "ternary"}:
                family = _FAMILY_BY_OPERATOR.get(node.value)
                if family is None:
                    unknown[node.value] += 1
                else:
                    known[family] += 1
        row.update(parsed=True, family_counts=dict(known), unclassified_counts=dict(unknown),
                   occurrences=sum(known.values()) + sum(unknown.values()))
        families.update(known)
        unclassified.update(unknown)
    attempted = len(per_expression)
    parsed_count = sum(row["parsed"] for row in per_expression)
    classified = sum(families.values())
    return {
        "version": OPERATOR_FAMILY_VERSION, "grammar_version": grammar_version,
        "attempted_count": attempted, "parsed_count": parsed_count,
        "fully_classified_expression_count": sum(row["parsed"] and not row["unclassified_counts"]
                                                for row in per_expression),
        "occurrences": classified + sum(unclassified.values()), "classified_occurrences": classified,
        "families": sorted(families), "family_counts": dict(families),
        "unclassified_operators": sorted(unclassified), "unclassified_counts": dict(unclassified),
        "expressions": per_expression,
        "complete": complete is True and attempted > 0 and attempted == parsed_count and not unclassified,
    }


def _bimodality(values, scaled_values, average, sd, exponent):
    n = len(values)
    bc = {"value": None, "eligible": False, "triggered": False,
          "reason": "Adjusted BC requires four observations and positive variance.", "threshold": 0.556}
    gap = {"ratio": None, "eligible": False, "triggered": False, "split": None, "largest_splits": [],
           "reason": "Gap analysis requires positive range.", "threshold": 0.30}
    if not sd:
        return {"bc": bc, "gap": gap, "potential_hidden_high_sharpe_cluster": False}
    if n >= 4:
        centered = [(value - average) / sd for value in scaled_values]
        skew = n * fsum(value**3 for value in centered) / ((n - 1) * (n - 2))
        excess = (n * (n + 1) * fsum(value**4 for value in centered) - 3 * (n - 1)**3) / (
            (n - 1) * (n - 2) * (n - 3)
        )
        adjusted = excess + 3 * (n - 1)**2 / ((n - 2) * (n - 3))
        if isfinite(adjusted) and adjusted > 0:
            coefficient = (skew**2 + 1) / adjusted
            bc.update(value=coefficient, eligible=True, triggered=coefficient > 0.556,
                      reason=None, skew=skew, excess_kurtosis=excess, kurt_adj=adjusted)
        else:
            bc.update(reason="Adjusted kurtosis must be finite and positive.")

    ordered = sorted(scaled_values)
    gaps = [right - left for left, right in zip(ordered, ordered[1:])]
    largest = max(gaps)
    ratio = largest / (ordered[-1] - ordered[0])
    splits = [index for index, width in enumerate(gaps, 1) if width == largest]
    gap.update(ratio=ratio, largest_splits=splits, eligible=n >= 6,
               reason="Each cluster requires at least three observations." if n < 6 else None)
    if n >= 6 and ratio >= 0.30:
        raw_ordered = sorted(values)
        for index in splits:
            if min(index, n - index) < 3:
                continue
            low, high = ordered[:index], ordered[index:]
            low_sd, high_sd = stdev(low), stdev(high)
            if low_sd < sd / 2 and high_sd < sd / 2:
                gap.update(triggered=True, split={
                    "low": {"count": index, "range": [raw_ordered[0], raw_ordered[index - 1]],
                            "sample_sd": _unscale(low_sd, exponent)},
                    "high": {"count": n - index, "range": [raw_ordered[index], raw_ordered[-1]],
                             "sample_sd": _unscale(high_sd, exponent)},
                })
                break
    return {"bc": bc, "gap": gap, "potential_hidden_high_sharpe_cluster": bc["triggered"] or gap["triggered"]}


def _unscale(value, exponent):
    try:
        return ldexp(value, exponent)
    except OverflowError:
        return None


def _guards(signal, n, ceiling, clusters, trend, coverage, p_value):
    bimodal = clusters["potential_hidden_high_sharpe_cluster"]
    cluster_eligible = clusters["bc"]["eligible"] or clusters["gap"]["eligible"]
    narrow_eligible = coverage["complete"] and p_value is not None
    narrow = len(coverage["families"]) <= 2 and p_value > SIGNIFICANCE if narrow_eligible else None
    predicates = (
        ("SAMPLE_SIZE", n < 10, "YELLOW_ONLY" if n < 5 else "AT_LEAST_YELLOW",
         {"finite_count": n, "minimum_for_inference": 2, "yellow_only_below": 5, "protect_below": 10},
         "Fewer than two finite observations prevent statistical conclusions." if n < 2 else
         "The sample is small." if n < 10 else "At least ten finite observations are available."),
        ("HIGH_CEILING", None if ceiling is None else ceiling >= 1.5, "AT_LEAST_RED",
         {"max_sharpe": ceiling, "threshold": 1.5},
         "No finite Sharpe ceiling is available." if ceiling is None else
         "The Sharpe ceiling reaches 1.5." if ceiling >= 1.5 else "The Sharpe ceiling is below 1.5."),
        ("BIMODALITY", bimodal if cluster_eligible else None, "AT_LEAST_YELLOW", clusters,
         "A high-Sharpe cluster may be hidden in the sample." if bimodal else
         "Neither eligible test indicates two clusters." if cluster_eligible else "Both cluster tests lack evidence."),
        ("IMPROVING_TREND", None if trend["rho"] is None else trend["rho"] > 0.5, "AT_LEAST_YELLOW",
         {**trend, "threshold": 0.5}, trend["reason"] or (
             "Spearman rho exceeds 0.5." if trend["trend"] == "CONVERGING" else "Spearman rho does not exceed 0.5.")),
        ("NARROW_SEEDS", narrow,
         "AT_LEAST_YELLOW", {"coverage": coverage, "p_value": p_value, "family_limit": 2,
                             "significance": SIGNIFICANCE},
         "Mồi quá hẹp" if narrow else
         "The test is significant or the seed set spans more than two families." if narrow_eligible else
         "Complete operator coverage and a defined p-value are required."),
    )
    guards = []
    for code, triggered, constraint, evidence, reason in predicates:
        before = signal
        if triggered:
            if constraint == "AT_LEAST_RED" and signal == "DEAD":
                signal = "RED"
            elif constraint == "YELLOW_ONLY" or (constraint == "AT_LEAST_YELLOW" and signal in {"RED", "DEAD"}):
                signal = "YELLOW"
        status = "NOT_EVALUATED" if triggered is None else "TRIGGERED" if triggered else "NOT_TRIGGERED"
        guards.append({"code": code, "status": status, "reason": reason, "evidence": evidence,
                       "constraint": constraint, "before_signal": before, "after_signal": signal})
    return signal, guards


def evaluate_direction_radar(
    observations, *, sharpe_threshold=1.0, seed=0, pass_counts=None, previous_observations=(),
    rounds=(), attempted_expressions=(), expressions_complete=True,
):
    """Build a replayable snapshot from resolved Sharpe samples and optional verified evidence.

    Pass counts use passed, total and verified keys. Expression strings and bare round
    means are supplied in verified attempt order and chronological order, respectively.
    """
    if not _finite(sharpe_threshold):
        raise ValueError("Sharpe threshold must be finite.")
    if type(seed) is not int or not 0 <= seed <= 2**53 - 1:
        raise ValueError("Seed must be an integer from 0 through 2^53-1.")
    values, discarded, tagged = _sample(observations)
    prior, prior_discarded, prior_tagged = _sample(previous_observations)
    n = len(values)
    ceiling = max(values, default=None)
    average = mean(values) if n else None
    # Scale by a power of two to avoid overflow or underflow in variance and gap calculations.
    exponent = frexp(max(map(abs, values), default=0.0))[1]
    scaled = [ldexp(value, -exponent) for value in values]
    scaled_mean = mean(scaled) if n else None
    sd = stdev(scaled) if n >= 2 else None
    p_value = upper = consistency = None
    method, flat_limit = "NOT_EVALUATED", False
    reasons = {}
    if n >= 2:
        consistency = abs(scaled_mean) / (abs(scaled_mean) + sd) if scaled_mean else 0.0
        if n >= 8:
            method = "STUDENT_T"
            if not sd:
                p_value = 0.0 if average > sharpe_threshold else 1.0 if average < sharpe_threshold else 0.5
                upper, flat_limit = average, True
            else:
                standard_error = sd / sqrt(n)
                raw_error = _unscale(standard_error, exponent)
                delta = average - sharpe_threshold
                if raw_error and isfinite(delta):
                    t_stat = delta / raw_error
                else:
                    scale = max(exponent, frexp(sharpe_threshold)[1])
                    delta = ldexp(average, -scale) - ldexp(sharpe_threshold, -scale)
                    error = ldexp(standard_error, exponent - scale)
                    t_stat = delta / error if error else 0.0 if not delta else float("inf") if delta > 0 else -float("inf")
                p_value = _student_sf(t_stat, n - 1)
                upper = _unscale(scaled_mean + _student_95(n - 1) * standard_error, exponent)
                if upper is None:
                    reasons["upper_bound"] = "The upper bound exceeds the representable range."
        else:
            method = "BOOTSTRAP_PERCENTILE"
            rng = Random(seed)
            resampled = sorted(mean(values[rng.randrange(n)] for _ in range(n)) for _ in range(BOOTSTRAP_RESAMPLES))
            p_value = (1 + bisect_right(resampled, sharpe_threshold)) / (BOOTSTRAP_RESAMPLES + 1)
            upper = resampled[ceil(0.95 * BOOTSTRAP_RESAMPLES) - 1]
    else:
        reasons["test"] = "At least two finite Sharpe observations are required."

    counts = {} if pass_counts is None else dict(pass_counts)
    pass_rate, pass_source, passed, total, pass_reason = _pass_rate(values, sharpe_threshold, counts)
    for key in ("passed", "total"):
        if key in counts and counts[key] is not None and type(counts[key]) is not int:
            counts[key] = {"kind": "INVALID_COUNT", "observed": _sample([counts[key]])[2][0]}
    if pass_reason:
        reasons["pass_rate"] = pass_reason
    pillars = {"s_ttest": None if p_value is None else _clip(1 - p_value),
               "s_ceiling": None if ceiling is None else _clip(ceiling / 2),
               "s_passrate": pass_rate, "s_consist": consistency}
    dsi, initial = None, "YELLOW"
    if all(score is not None for score in pillars.values()):
        dsi = fsum(weight * score for weight, score in zip((0.30, 0.25, 0.25, 0.20), pillars.values()))
        if dsi >= 0.65 and p_value <= SIGNIFICANCE:
            initial = "GREEN"
        elif dsi < 0.30 and upper is not None and upper < sharpe_threshold:
            initial = "DEAD"
        elif dsi < 0.45 and p_value > SIGNIFICANCE:
            initial = "RED"
    else:
        reasons["dsi"] = "All four DSI pillars require evidence."

    trend = spearman(rounds)
    coverage = classify_operator_families(attempted_expressions, complete=expressions_complete)
    clusters = _bimodality(values, scaled, scaled_mean, sd, exponent)
    signal, guards = _guards(initial, n, ceiling, clusters, trend, coverage, p_value)
    sample_sd = None if sd is None else _unscale(sd, exponent)
    if sd is not None and sample_sd is None:
        reasons["sample_sd"] = "The sample deviation exceeds the representable range."
    return {
        "dsi": dsi, "signal": signal, "brain_calls": 0,
        "metrics": {
            "finite_count": n, "discarded": discarded, "mean": average, "sample_sd": sample_sd,
            "max_sharpe": ceiling, "method": method, "p_value": p_value, "upper_bound": upper,
            "flat_student_limit": flat_limit, "pass_rate_source": pass_source, "passed": passed, "total": total,
            "pass_rate_label": PASS_RATE_PROXY_LABEL if pass_source == "SHARPE_THRESHOLD_PROXY" else None,
            "pillars": pillars, "initial_signal": initial, "action": _ACTIONS[signal], "reasons": reasons,
        },
        "guards": guards, "comparison": {"mann_whitney": mann_whitney(values, prior), "spearman": trend},
        "input": {
            "observations": tagged, "discarded": discarded, "pass_counts": counts if pass_counts is not None else None,
            "previous_observations": prior_tagged, "previous_discarded": prior_discarded, "rounds": trend["rounds"],
            "operator_coverage": coverage, "seed": seed, "method_version": METHOD_VERSION,
            "thresholds": {"sharpe": sharpe_threshold, "significance": SIGNIFICANCE, "confidence": 0.95,
                           "green_dsi": 0.65, "red_dsi": 0.45, "dead_dsi": 0.30, "wilson_z": 1.96},
            "bootstrap": {"resamples": BOOTSTRAP_RESAMPLES, "rng": "python-3.14-random-randrange",
                          "p_value": "(1 + count(resampled_mean <= threshold)) / (resamples + 1)",
                          "upper_bound": "Sorted resampled mean at one-based ceil(0.95 * resamples)."},
        },
    }
