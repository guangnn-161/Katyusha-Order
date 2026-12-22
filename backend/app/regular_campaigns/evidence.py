from datetime import date
from math import isfinite


def measurement(row, *, phase, days, sources):
    if not isinstance(row, dict) or row.get("phase") != phase or not days or row.get("source") not in sources:
        return None, "WRONG_EVIDENCE_PHASE_OR_SOURCE"
    period = row.get("period")
    if not isinstance(period, (list, tuple)) or len(period) != 2:
        return None, "MISSING_PERIOD"
    try:
        start, end = (date.fromisoformat(day) for day in period)
        allowed = {date.fromisoformat(day) for day in days}
        observed = [date.fromisoformat(day) for day in row.get("dates", [])]
    except (TypeError, ValueError):
        return None, "INVALID_PERIOD"
    if (not observed or sorted(set(observed)) != observed or
            start != observed[0] or end != observed[-1] or not set(observed) <= allowed):
        return None, "OUTSIDE_ALLOWED_DAYS"
    if row.get("conflict"):
        return None, "CONFLICTING_EVIDENCE"
    values = row.get("metrics")
    if not isinstance(values, dict) or any(
        value is not None and (type(value) not in {int, float} or not isfinite(value))
        for value in values.values()
    ):
        return None, "INVALID_MEASUREMENT"
    return dict(values), None


def quality_pass(metrics, thresholds):
    return all(metrics.get(key) is not None and metrics[key] >= thresholds[key]
               for key in ("sharpe", "fitness"))
