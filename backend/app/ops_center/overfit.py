"""Offline Spec 027 statistics on frozen evidence and verified session grids."""

from __future__ import annotations

import math
import random
import statistics
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date

METHOD_VERSION = "027-overfit-v1"
_EULER_GAMMA = 0.5772156649015329
_SQRT_252 = math.sqrt(252)
_A = (-39.69683028665376, 220.9460984245205, -275.9285104469687,
      138.3577518672690, -30.66479806614716, 2.506628277459239)
_B = (-54.47609879822406, 161.5858368580409, -155.6989798598866,
      66.80131188771972, -13.28068155288572, 1)
_C = (-0.007784894002430293, -0.3223964580411365, -2.400758277161838,
      -2.549732539343734, 4.374664141464968, 2.938163982698783)
_D = (0.007784695709041462, 0.3224671290700398, 2.445134137142996, 3.754408661907416, 1)


def normal_cdf(z):
    return math.erfc(-z / math.sqrt(2)) / 2


def _polynomial(coefficients, x):
    value = 0.0
    for coefficient in coefficients:
        value = value * x + coefficient
    return value


def normal_ppf(p):
    """Acklam's approximation refined in the lower tail, then reflected."""
    if not 0 < p < 1:
        raise ValueError("Normal quantile requires a probability in (0, 1).")
    q = min(p, 1 - p)
    if q < 0.02425:
        x = math.sqrt(-2 * math.log(q))
        z = _polynomial(_C, x) / _polynomial(_D, x)
    else:
        x = q - 0.5
        z = x * _polynomial(_A, x * x) / _polynomial(_B, x * x)
    log_density = -(z * z + math.log(2 * math.pi)) / 2
    if z < -35:
        # Evaluate the Mills ratio by continued fraction when erfc is near underflow.
        tail = 0.0
        for term in range(20, 0, -1):
            tail = term / (-z + tail)
        mills = 1 / (-z + tail)
        z -= (log_density + math.log(mills) - math.log(q)) * mills
    else:
        z -= (normal_cdf(z) - q) / math.exp(log_density)
    return z if p <= 0.5 else -z


def _number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _series_reason(values):
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
        return "MISSING_SERIES" if values is None else "MALFORMED_SERIES"
    if len(values) <= 1:
        return "INSUFFICIENT_OBSERVATIONS"
    if any(value is None for value in values):
        return "MISSING_OBSERVATION"
    if any(not _number(value) for value in values):
        return "NONFINITE_OR_INVALID_OBSERVATION"
    return None


def _standardize(values):
    # Scale before computing moments so the ratios are stable for large/small units.
    scale = max(map(abs, values))
    if not scale or min(values) == max(values):
        return 0.0, ()
    # Center relative to an observation before scaling to retain near-flat spreads.
    anchor = values[0]
    offsets = [value - anchor for value in values]
    if any(not _number(offset) for offset in offsets):
        offsets = [value / scale - anchor / scale for value in values]
    spread = max(map(abs, offsets))
    if not spread:
        return 0.0, ()
    offsets = [offset / spread for offset in offsets]
    mean = statistics.mean(offsets)
    deviation = statistics.stdev(offsets)
    if not deviation:
        return 0.0, ()
    sr = (anchor / scale + mean * spread / scale) / (deviation * (spread / scale))
    return sr, tuple((offset - mean) / deviation for offset in offsets)


def _sharpe(values):
    if _series_reason(values) is not None:
        return None
    sr, standardized = _standardize(values)
    return sr if standardized and _number(sr) else None


def _score(result, reason):
    return {**result, "value": None, "verdict": "INCOMPLETE", "reason": reason}


def deflated_sharpe_ratio(returns, trials=None, *, trials_complete=False, basis=None, dsr_threshold=0.95):
    """Trials are verified mappings with id, basis and daily returns or daily sr.

    The caller attests the frozen selection cohort is complete, including losers.
    Supplied trial Sharpes require an explicit matching measurement basis.
    """
    result = dict(sr=None, t=len(returns) if isinstance(returns, (list, tuple)) else None,
                  skewness=None, kurtosis=None, n=None, trial_sr_sd=None, expected_max_sr=None,
                  threshold=dsr_threshold, trial_refs=[], method_version=METHOD_VERSION,
                  assumption="INDEPENDENT_TRIAL_NORMAL_EXTREME")
    if not _number(dsr_threshold) or not 0 <= dsr_threshold <= 1:
        return _score(result | {"threshold": None}, "INVALID_THRESHOLD")
    reason = _series_reason(returns)
    if reason:
        return _score(result, reason)
    sr, standardized = _standardize(returns)
    if not standardized or not _number(sr):
        return _score(result, "FLAT_SERIES" if not standardized else "NONFINITE_SHARPE")
    t = len(returns)
    m2 = math.fsum(x * x for x in standardized) / t
    s = (math.fsum(x**3 for x in standardized) / t) / m2**1.5
    k = (math.fsum(x**4 for x in standardized) / t) / m2**2
    result.update(sr=sr, t=t, skewness=s, kurtosis=k)
    if trials_complete is not True or not trials:
        return _score(result, "TRIAL_COMPLETENESS_UNVERIFIED")
    verified = {}
    for trial in trials:
        if (not isinstance(trial, Mapping) or trial.get("verified") is not True
                or not isinstance(trial.get("id"), str) or not trial["id"]):
            return _score(result, "TRIAL_UNVERIFIED")
        trial_id = trial["id"]
        series = trial.get("returns")
        if (trial.get("basis") != basis or (basis is None and series is None)
                or (series is not None and isinstance(series, Sequence) and len(series) != t)):
            return _score(result, "TRIAL_MEASUREMENT_BASIS_MISMATCH")
        trial_sr = _sharpe(series) if series is not None else trial.get("sr")
        if not _number(trial_sr):
            return _score(result, "TRIAL_SHARPE_MISSING_OR_UNDEFINED")
        if trial_id in verified and verified[trial_id] != trial_sr:
            return _score(result, "CONFLICTING_TRIAL_EVIDENCE")
        verified[trial_id] = trial_sr
    n = len(verified)
    result.update(n=n, trial_refs=sorted(verified))
    try:
        dispersion = statistics.stdev(verified.values()) if n > 1 else None
        expected = 0.0 if n == 1 else -dispersion * (
            (1 - _EULER_GAMMA) * normal_ppf(1 / n) + _EULER_GAMMA * normal_ppf(1 / (n * math.e))
        )
        radicand = 1 - s * sr + (k - 1) * sr * sr / 4
    except (OverflowError, ValueError):
        return _score(result, "NONFINITE_STATISTIC")
    if not _number(expected) or (dispersion is not None and not _number(dispersion)):
        return _score(result, "NONFINITE_TRIAL_STATISTIC")
    result.update(trial_sr_sd=dispersion, expected_max_sr=expected)
    if not _number(radicand) or radicand <= 0:
        return _score(result, "INVALID_DENOMINATOR_RADICAND")
    z = ((sr - expected) / math.sqrt(radicand)) * math.sqrt(t - 1)
    if not _number(z):
        return _score(result, "NONFINITE_STATISTIC")
    value = normal_cdf(z)
    return {**result, "value": value, "verdict": "PASS" if value >= dsr_threshold else "FAIL", "reason": None}


def _unrank_combination(n, k, rank):
    """Unrank in the same order as itertools.combinations(range(n), k)."""
    result = []
    for choice in range(n):
        if not k:
            break
        count = math.comb(n - choice - 1, k - 1)
        if rank < count:
            result.append(choice)
            k -= 1
        else:
            rank -= count
    return tuple(result)


def _cscv_rank_ids(blocks, possible, seed):
    if possible <= 4096:
        return range(possible)
    # The canonical half contains zero and occupies the first M/2 ranks.
    # Complement reverses lexicographic order for equal halves.
    canonical = random.Random(seed).sample(range(possible // 2), 2048)
    return sorted([*canonical, *(possible - 1 - rank for rank in canonical)])


def _calendar(sessions):
    if not isinstance(sessions, Sequence) or isinstance(sessions, (str, bytes)):
        return None
    try:
        dates = tuple(value if type(value) is date else date.fromisoformat(value) for value in sessions)
    except (ValueError, TypeError):
        return None
    return dates if all(a < b for a, b in zip(dates, dates[1:])) else None


def _session_values(series, dates):
    if not isinstance(series, Mapping):
        return series
    return [series.get(day, series.get(day.isoformat())) for day in dates]


def cscv_pbo(configurations, sessions, *, blocks=8, seed=0, pbo_threshold=0.30, grid_verified=False):
    """Score a verified ID→daily-series cohort on the supplied common session grid."""
    result = dict(threshold=pbo_threshold, mode=None, seed=seed, configuration_count=None, blocks=blocks,
                  possible_splits=None, evaluated_splits=0, nonpositive_logits=0, dropped_observations=0,
                  splits=[], estimate=False, method_version=METHOD_VERSION)
    if (type(blocks) is not int or not 2 <= blocks <= 32 or blocks % 2
            or type(seed) is not int or not 0 <= seed <= 2**53 - 1
            or not _number(pbo_threshold) or not 0 <= pbo_threshold <= 1):
        return _score(result | {"threshold": None}, "INVALID_CSCV_OPTIONS")
    dates = _calendar(sessions)
    if grid_verified is not True or dates is None:
        return _score(result, "SESSION_GRID_UNVERIFIED")
    if (not isinstance(configurations, Mapping) or len(configurations) < 2
            or any(not isinstance(key, str) or not key for key in configurations)):
        return _score(result, "INSUFFICIENT_VERIFIED_CONFIGURATIONS")
    half = blocks // 2
    possible = math.comb(blocks, half)
    block_size, dropped = divmod(len(dates), blocks)
    sampled = possible > 4096
    result.update(mode="SAMPLED" if sampled else "EXACT", estimate=sampled,
                  configuration_count=len(configurations), possible_splits=possible,
                  dropped_observations=dropped, sampled_pairs=2048 if sampled else None)
    if block_size * half < 2:
        return _score(result, "INSUFFICIENT_OBSERVATIONS_PER_SIDE")
    vectors = {}
    for key in sorted(configurations):
        values = _session_values(configurations[key], dates)
        reason = _series_reason(values)
        if reason:
            return _score(result, reason)
        if len(values) != len(dates):
            return _score(result, "SESSION_GRID_MISMATCH")
        vectors[key] = tuple(values[dropped:])
    all_blocks = range(blocks)
    undefined = False
    for rank_id in _cscv_rank_ids(blocks, possible, seed):
        train = _unrank_combination(blocks, half, rank_id)
        test = tuple(block for block in all_blocks if block not in train)
        scores = []
        for side in (train, test):
            indices = [i for block in side for i in range(block * block_size, (block + 1) * block_size)]
            scores.append({key: _sharpe([vector[i] for i in indices]) for key, vector in vectors.items()})
        ins, oos = scores
        split = dict(rank_id=rank_id, is_blocks=train, oos_blocks=test, is_scores=ins, oos_scores=oos,
                     winner_id=None, oos_rank=None, percentile=None, logit=None, reason=None)
        result["splits"].append(split)
        if None in ins.values() or None in oos.values():
            split["reason"] = "UNDEFINED_SPLIT_SHARPE"
            undefined = True
            continue
        winner = max(ins, key=ins.get)  # IDs were inserted in ascending order.
        below = sum(score < oos[winner] for score in oos.values())
        tied = sum(score == oos[winner] for score in oos.values())
        twice_rank = 2 * below + tied + 1
        percentile = twice_rank / (2 * (len(oos) + 1))
        split.update(winner_id=winner, oos_rank=twice_rank / 2, percentile=percentile,
                     logit=math.log(percentile) - math.log1p(-percentile))
        result["nonpositive_logits"] += twice_rank <= len(oos) + 1
    result["evaluated_splits"] = len(result["splits"])
    if undefined:
        return _score(result, "UNDEFINED_SPLIT_SHARPE")
    value = result["nonpositive_logits"] / result["evaluated_splits"]
    return {**result, "value": value, "verdict": "PASS" if value <= pbo_threshold else "FAIL", "reason": None}


def _fold_metrics(values):
    observed = [value for value in values if _number(value)]
    complete = len(observed) == len(values)
    mean = statistics.mean(observed) if complete and observed else None
    sharpe = _sharpe(observed) if complete else None
    reason = "MISSING_OR_INVALID_RETURN" if not complete else "SHARPE_UNDEFINED" if sharpe is None else None
    return dict(sample_size=len(observed), mean_return=mean, sharpe=sharpe, reason=reason)


def _merged_intervals(intervals):
    merged = []
    for left, right in sorted(intervals):
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(right, merged[-1][1]))
        else:
            merged.append((left, right))
    return merged


def purged_kfold(observations, *, n_splits=5, purge=10, embargo=5):
    """Split chronologically ordered verified rows (id, data_interval, label_interval, return).

    An optional per-row chronological index must be present and strictly increasing
    throughout when supplied. Buffers are measured in positions on the frozen grid.
    """
    result = dict(n_splits=n_splits, purge=purge, embargo=embargo, folds=[], reason=None)
    if (type(n_splits) is not int or not 2 <= n_splits <= min(100, len(observations))
            or any(type(value) is not int or not 0 <= value <= 100000 for value in (purge, embargo))):
        return {**result, "verdict": "INCOMPLETE", "reason": "INFEASIBLE_FOLD_OPTIONS"}
    try:
        if any(row.get("verified") is not True for row in observations):
            raise ValueError
        ids = [row["id"] for row in observations]
        positions = [row.get("index", index) for index, row in enumerate(observations)]
        if (any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids)
                or (any("index" in row for row in observations) and not all("index" in row for row in observations))
                or any(type(i) is not int for i in positions)
                or any(a >= b for a, b in zip(positions, positions[1:]))):
            raise ValueError
        intervals = [(tuple(row["data_interval"]), tuple(row["label_interval"])) for row in observations]
        for pair in intervals:
            for left, right in pair:
                if (not (left <= right) or isinstance(left, (int, float)) and not _number(left)
                        or isinstance(right, (int, float)) and not _number(right)):
                    raise ValueError
        # Verify comparability before returning any partially computed folds.
        sorted(endpoint for pair in intervals for interval in pair for endpoint in interval)
    except (KeyError, TypeError, ValueError, AttributeError):
        return {**result, "verdict": "INCOMPLETE", "reason": "INFLUENCE_OR_INDEX_UNVERIFIED"}
    size, longer = divmod(len(observations), n_splits)
    start = 0
    for fold in range(n_splits):
        end = start + size + (fold < longer)
        test = list(range(start, end))
        merged = _merged_intervals(interval for j in test for interval in intervals[j])
        ends = [right for _, right in merged]

        def overlaps(pair):
            for left, right in pair:
                i = bisect_left(ends, left)
                if i < len(merged) and merged[i][0] <= right:
                    return True
            return False

        def buffer_reason(i):
            if start - purge <= i < start:
                return "PURGE"
            if end <= i < end + embargo:
                return "EMBARGO"
            return None

        train, excluded = [], []
        for i in range(len(observations)):
            if start <= i < end:
                continue
            reasons = (["INFLUENCE_OVERLAP"] if overlaps(intervals[i]) else [])
            buffer = buffer_reason(i)
            if buffer:
                reasons.append(buffer)
            if reasons:
                excluded.append({"index": i, "reasons": reasons})
            else:
                train.append(i)
        violations = dict(indices=sum(start <= i < end for i in train),
                          influence=sum(overlaps(intervals[i]) for i in train),
                          buffer=sum(buffer_reason(i) is not None for i in train))
        passed = bool(train and test) and not any(violations.values())
        result["folds"].append(dict(
            train_indices=train, test_indices=test, train_ids=[ids[i] for i in train], test_ids=[ids[i] for i in test],
            excluded=excluded, train_metrics=_fold_metrics([observations[i].get("return") for i in train]),
            test_metrics=_fold_metrics([observations[i].get("return") for i in test]),
            violations=violations, coverage={"train": len(train), "test": len(test), "excluded": len(excluded)},
            verdict="PASS" if passed else "FAIL",
            reason=None if passed else "RESIDUAL_VIOLATIONS" if any(violations.values()) else "EMPTY_FOLD",
        ))
        start = end
    passed = all(fold["verdict"] == "PASS" for fold in result["folds"])
    return {**result, "verdict": "PASS" if passed else "FAIL", "reason": None if passed else "FOLD_FAILED"}


def _metric(value, reason=None, *, numerator=None, denominator=None, unit=None):
    return dict(value=value, status="OK" if reason is None else "UNDEFINED", reason=reason,
                numerator=numerator, denominator=denominator, unit=unit, source_refs=[])


def _sum(values):
    try:
        value = math.fsum(values)
        return value if _number(value) else None
    except (OverflowError, ValueError):
        return None


def _contribution(values):
    observed = [value for value in values if _number(value)]
    sharpe = _sharpe(observed)
    annualized = sharpe * _SQRT_252 if sharpe is not None and _number(sharpe * _SQRT_252) else None
    signed = _sum(observed) if observed else None
    positive = _sum(value for value in observed if value > 0) if observed else None
    reason = "NO_VERIFIED_PNL" if not observed else "NONFINITE_STATISTIC"
    return dict(observed=len(observed), nonzero=sum(value != 0 for value in observed),
                missing=len(values) - len(observed),
                signed_contribution=_metric(signed, reason if signed is None else None, unit="return"),
                positive_contribution=_metric(positive, reason if positive is None else None, unit="return"),
                annualized_sharpe=_metric(annualized, "SHARPE_UNDEFINED" if annualized is None else None))


def benchmark_regimes(sessions, benchmark_closes, alpha_pnl, *, preceding_session=None, benchmark=None,
                      calendar_verified=False, benchmark_verified=False, pnl_verified=False):
    """Label a frozen calendar origin using only verified adjusted closes.

    Closes and capital-normalized daily PnL are separate date-keyed mappings.
    A partial benchmark window remains unlabelled, including its observed PnL.
    """
    result = dict(benchmark=benchmark, windows=[], groups=[], unlabelled=None, coverage=None,
                  signed_total=None, positive_labelled_total=None, dominance_warnings=[],
                  method_version=METHOD_VERSION, reason=None)
    dates = _calendar(sessions)
    if calendar_verified is not True or not dates:
        return {**result, "reason": "SESSION_GRID_UNVERIFIED"}
    origin = _calendar([preceding_session, dates[0]])
    closes = benchmark_closes if benchmark_verified is True and isinstance(benchmark_closes, Mapping) else {}
    prior = _session_values(closes, origin[:1])[0] if origin else None
    close_values = [prior, *_session_values(closes, dates)]
    pnl = alpha_pnl if pnl_verified is True and isinstance(alpha_pnl, Mapping) else {}
    values = _session_values(pnl, dates)
    grouped = defaultdict(list)
    unlabelled = []
    for start in range(0, len(dates), 21):
        end = min(start + 21, len(dates))
        window = dict(start=dates[start].isoformat(), end=dates[end - 1].isoformat(), benchmark=benchmark,
                      cumulative_return=None, annualized_volatility=None, direction=None, volatility=None, reason=None)
        window_closes = close_values[start:end + 1]
        reason = None
        if end - start < 21:
            reason = "INCOMPLETE_WINDOW"
        elif not closes:
            reason = "BENCHMARK_UNVERIFIED_OR_MISSING"
        elif any(not _number(close) or close <= 0 for close in window_closes):
            reason = "MISSING_OR_INVALID_ADJUSTED_CLOSE"
        else:
            daily = [(b - a) / a for a, b in zip(window_closes, window_closes[1:])]
            cumulative = (window_closes[-1] - window_closes[0]) / window_closes[0]
            volatility = statistics.stdev(daily) * _SQRT_252 if all(map(_number, daily)) else None
            if _number(cumulative) and _number(volatility):
                direction = "bull" if cumulative >= 0.05 else "bear" if cumulative <= -0.05 else "sideways"
                vol_label = ("high-volatility" if volatility >= 0.30 else
                             "low-volatility" if volatility <= 0.12 else "normal-volatility")
                window.update(cumulative_return=cumulative, annualized_volatility=volatility,
                              direction=direction, volatility=vol_label)
                grouped[direction, vol_label].extend(values[start:end])
            else:
                reason = "NONFINITE_BENCHMARK_STATISTIC"
        if reason:
            window["reason"] = reason
            unlabelled.extend(values[start:end])
        result["windows"].append(window)
    labelled_observed = [value for group in grouped.values() for value in group if _number(value)]
    denominator = _sum(value for value in labelled_observed if value > 0) if labelled_observed else None
    for (direction, volatility), returns in sorted(grouped.items()):
        group = _contribution(returns)
        positive = group["positive_contribution"]["value"]
        share = positive / denominator if positive is not None and denominator else None
        reason = None if share is not None else "NO_LABELLED_POSITIVE_RETURN" if denominator == 0 else "ATTRIBUTION_UNAVAILABLE"
        group.update(direction=direction, volatility=volatility, positive_share=_metric(
            share, reason, numerator=positive, denominator=denominator, unit="fraction",
        ))
        result["groups"].append(group)
        if share is not None and share > 0.70:
            result["dominance_warnings"].append(dict(direction=direction, volatility=volatility, share=share,
                                                     numerator=positive, denominator=denominator))
    total = _contribution(values)
    unlabelled_group = _contribution(unlabelled)
    result.update(unlabelled=unlabelled_group, signed_total=total["signed_contribution"]["value"],
                  positive_labelled_total=denominator, coverage=dict(expected=len(dates), observed=total["observed"],
                      nonzero=total["nonzero"], missing=total["missing"], unlabelled=unlabelled_group["observed"],
                      unlabelled_sessions=len(unlabelled)))
    if not total["observed"]:
        result["reason"] = "NO_VERIFIED_PNL"
    elif not grouped:
        result["reason"] = "NO_VERIFIED_BENCHMARK_WINDOWS"
    elif total["signed_contribution"]["value"] is None:
        result["reason"] = "NONFINITE_STATISTIC"
    return result
