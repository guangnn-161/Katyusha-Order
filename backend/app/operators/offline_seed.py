"""Bundled offline REGULAR operator seed used before Operator Atlas/BRAIN is available.

This is intentionally a conservative syntax seed, not a claim that the live platform will always
support every operator/signature forever. On authenticated startup Operator Atlas should refresh
from BRAIN and supersede this fallback. Its purpose is deterministic local validation, clean-install
bootstrapping, tests, and repair prompts without requiring a network session.
"""
from __future__ import annotations

import pandas as pd

# Exact signatures are included where validation depends on arity/keyword semantics. Operators with
# platform-varying/large signatures are deliberately left unbounded by using only their name.
_SIGNATURES = {
    # arithmetic / cross-sectional
    "add": "add(x, y, ..)", "subtract": "subtract(x, y)", "multiply": "multiply(x, y, ..)",
    "divide": "divide(x, y)", "max": "max(x, y, ..)", "min": "min(x, y, ..)",
    "abs": "abs(x)", "sign": "sign(x)", "log": "log(x)", "inverse": "inverse(x)",
    "power": "power(x, y)", "signed_power": "signed_power(x, y)",
    "rank": "rank(x, rate=2)", "zscore": "zscore(x)", "scale": "scale(x, scale=1)",
    "normalize": "normalize(x, useStd=false, limit=0.0)", "winsorize": "winsorize(x, std=4)",
    "sigmoid": "sigmoid(x)",
    # time series
    "ts_rank": "ts_rank(x, d, constant=0)", "ts_zscore": "ts_zscore(x, d)",
    "ts_scale": "ts_scale(x, d, constant=0)", "ts_delta": "ts_delta(x, d)",
    "ts_mean": "ts_mean(x, d)", "ts_median": "ts_median(x, d)", "ts_sum": "ts_sum(x, d)",
    "ts_std_dev": "ts_std_dev(x, d)", "ts_av_diff": "ts_av_diff(x, d)",
    "ts_min": "ts_min(x, d)", "ts_max": "ts_max(x, d)", "ts_arg_max": "ts_arg_max(x, d)",
    "ts_arg_min": "ts_arg_min(x, d)", "ts_product": "ts_product(x, d)",
    "ts_corr": "ts_corr(x, y, d)", "ts_covariance": "ts_covariance(y, x, d)",
    "ts_regression": "ts_regression(y, x, d, lag=0, rettype=0)",
    "ts_decay_linear": "ts_decay_linear(x, d, dense=false)", "ts_backfill": "ts_backfill(x, d, k=1)",
    "ts_delay": "ts_delay(x, d)", "ts_step": "ts_step(1)",
    "kth_element": "kth_element(x, d, k=1)", "last_diff_value": "last_diff_value(x, d)",
    # group / classification
    "group_neutralize": "group_neutralize(x, group)", "group_zscore": "group_zscore(x, group)",
    "group_rank": "group_rank(x, group)", "group_scale": "group_scale(x, group)",
    "group_mean": "group_mean(x, weight, group)", "group_sum": "group_sum(x, group)",
    "group_max": "group_max(x, group)", "group_min": "group_min(x, group)",
    "bucket": 'bucket(x, range="0,1,0.1")', "densify": "densify(group)",
    # vector reducers
    "vec_avg": "vec_avg(x)", "vec_sum": "vec_sum(x)", "vec_max": "vec_max(x)",
    "vec_min": "vec_min(x)", "vec_stddev": "vec_stddev(x)", "vec_norm": "vec_norm(x)",
    "vec_count": "vec_count(x)", "vec_ir": "vec_ir(x)",
    # logical / gating / regression
    "if_else": "if_else(condition, true_value, false_value)",
    "trade_when": "trade_when(condition, alpha, exit)", "keep": "keep(x, f, period=5)",
    "and": "and(x, y, ..)", "or": "or(x, y, ..)", "not": "not(x)",
    "equal": "equal(x, y)", "not_equal": "not_equal(x, y)", "greater": "greater(x, y)",
    "greater_equal": "greater_equal(x, y)", "less": "less(x, y)", "less_equal": "less_equal(x, y)",
    "regression_neut": "regression_neut(y, x)", "regression_proj": "regression_proj(y, x)",
}


def dataframe(scope: str = "REGULAR") -> pd.DataFrame:
    scope = str(scope or "REGULAR").upper()
    return pd.DataFrame([{"name": name, "scope": scope, "definition": sig} for name, sig in sorted(_SIGNATURES.items())])
