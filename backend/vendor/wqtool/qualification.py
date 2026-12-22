"""Interpret the evidence for a REGULAR Consultant research result."""

import math

VERSION = "consultant-v2"
REQUIRED = frozenset({
    "LOW_SHARPE", "LOW_FITNESS", "LOW_TURNOVER", "HIGH_TURNOVER", "CONCENTRATED_WEIGHT",
    "LOW_SUB_UNIVERSE_SHARPE", "LOW_2Y_SHARPE", "SELF_CORRELATION", "PROD_CORRELATION",
    "DATA_DIVERSITY", "REGULAR_SUBMISSION",
})
INFORMATIONAL = frozenset({"UNITS", "MATCHES_COMPETITION", "MATCHES_THEMES", "MATCHES_PYRAMID"})


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def threshold_failures(metrics, region, delay):
    if region != "USA" or delay not in (0, 1):
        return []
    sr, fit = (1.58, 1.) if delay == 1 else (2.69, 1.5)
    bounds = {"sharpe": (sr, None), "fitness": (fit, None), "turnover": (.01, .7)}
    failures = []
    for name, (lower, upper) in bounds.items():
        value = metrics.get(name)
        if finite(value) and (value <= lower or (upper is not None and value >= upper)):
            failures.append(f"METRIC_{name.upper()}({value})")
    return failures


def gate_map(rows):
    checks = {}
    for row in rows or ():
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            continue
        name = row["name"]
        state = row.get("result")
        result = [state if isinstance(state, str) else None, row.get("value")]
        checks[name] = result if checks.get(name, result) == result else ["CONFLICT", None]
    return checks


def assess(metrics, checks, *, has_pnl, region, delay, require_pyramid=False, recent_gate="LOW_2Y_SHARPE"):
    if recent_gate not in ("LOW_2Y_SHARPE", "IS_LADDER_SHARPE"):
        raise ValueError("Unknown native recent Sharpe gate")
    required = (REQUIRED - {"LOW_2Y_SHARPE"}) | {recent_gate} | ({"MATCHES_PYRAMID"} if require_pyramid else set())
    ignored = INFORMATIONAL - required
    failed = threshold_failures(metrics, region, delay)
    failed += [name for name, (state, _) in checks.items() if name not in ignored and
               (state in {"FAIL", "ERROR"} or (name in required and state == "WARNING"))]
    if failed:
        return "check_fail", failed
    pending = [name for name, (state, _) in checks.items() if name not in ignored and state == "PENDING"]
    if pending:
        return "pending", pending
    missing = sorted(name for name in required if checks.get(name, [None])[0] != "PASS")
    missing.extend(name for name in ("sharpe", "fitness", "turnover") if not finite(metrics.get(name)))
    if not has_pnl:
        missing.append("PNL")
    return ("unverified", missing) if missing else ("pass", [])
