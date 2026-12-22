"""Adaptive simulation orchestration policy.

This module never decides alpha quality.  It only allocates BRAIN work: batch size,
concurrency and progress telemetry. POST retries are disabled.  All counters are configuration based
so changing batch geometry cannot make completed work move backwards.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
import math
from typing import Iterable


@dataclass(frozen=True)
class ResourcePlan:
    profile: str
    initial_concurrency: int
    max_concurrency: int
    initial_batch_size: int
    max_batch_size: int
    retry_limit: int
    stats_concurrency: int
    adaptive: bool = True

    def as_dict(self) -> dict:
        return asdict(self)


_PROFILE_DEFAULTS = {
    "economy": dict(concurrency=2, batch_size=5, max_concurrency=2, max_batch_size=6, retry_limit=0, stats_concurrency=2),
    "balanced": dict(concurrency=3, batch_size=8, max_concurrency=4, max_batch_size=10, retry_limit=0, stats_concurrency=3),
    "aggressive": dict(concurrency=4, batch_size=10, max_concurrency=6, max_batch_size=10, retry_limit=0, stats_concurrency=4),
}


def resolve_resource_plan(profile: str, *, requested_concurrency: int = 3, requested_batch_size: int = 10,
                          adaptive: bool = True) -> ResourcePlan:
    mode = str(profile or "custom").lower().strip()
    requested_concurrency = max(1, min(8, int(requested_concurrency or 1)))
    requested_batch_size = max(2, min(10, int(requested_batch_size or 2)))
    if mode not in _PROFILE_DEFAULTS:
        return ResourcePlan("custom", requested_concurrency, requested_concurrency,
                            requested_batch_size, requested_batch_size, 0, min(4, requested_concurrency), bool(adaptive))
    d = _PROFILE_DEFAULTS[mode]
    return ResourcePlan(mode, d["concurrency"], d["max_concurrency"], d["batch_size"], d["max_batch_size"],
                        d["retry_limit"], d["stats_concurrency"], bool(adaptive))


def estimate_plan(*, fresh_configurations: int, profile: str, requested_concurrency: int,
                  requested_batch_size: int, adaptive: bool = True) -> dict:
    plan = resolve_resource_plan(profile, requested_concurrency=requested_concurrency,
                                 requested_batch_size=requested_batch_size, adaptive=adaptive)
    n = max(0, int(fresh_configurations or 0))
    batches = math.ceil(n / plan.initial_batch_size) if n else 0
    waves = math.ceil(batches / plan.initial_concurrency) if batches else 0
    return {**plan.as_dict(), "fresh_configurations": n, "initial_batches": batches, "initial_waves": waves,
            "cost_unit": "unique semantic trial configurations",
            "note": "This is a work-count estimate, not a wall-clock ETA."}


def adapt_geometry(*, current_concurrency: int, current_batch_size: int, plan: ResourcePlan,
                   wave_configs: int, wave_failures: int, average_batch_seconds: float,
                   throttle_events: int = 0) -> tuple[int, int, str]:
    """Adjust geometry within profile caps using only operational evidence.

    The thresholds are intentionally conservative.  One healthy fast wave may grow by one
    worker/batch slot; failures, throttling or very slow waves shrink immediately.
    """
    conc = max(1, int(current_concurrency)); batch = max(2, int(current_batch_size))
    if not plan.adaptive:
        return conc, batch, "fixed by policy"
    denom = max(1, int(wave_configs)); fail_rate = max(0.0, float(wave_failures) / denom)
    if throttle_events or fail_rate >= 0.20:
        return max(1, conc - 1), max(2, batch - 2), "backoff after throttling/failures"
    if average_batch_seconds >= 180:
        return max(1, conc - 1), max(2, batch - 1), "backoff after slow BRAIN wave"
    if fail_rate == 0 and average_batch_seconds and average_batch_seconds <= 75:
        return min(plan.max_concurrency, conc + 1), min(plan.max_batch_size, batch + 1), "healthy wave; cautiously increased throughput"
    return conc, batch, "kept current geometry"


def throughput_per_minute(completed: int, elapsed_seconds: float) -> float:
    if completed <= 0 or elapsed_seconds <= 0:
        return 0.0
    return round(float(completed) * 60.0 / float(elapsed_seconds), 2)


def summarize_failure_kinds(rows: Iterable[dict]) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in rows:
        kind = str((row or {}).get("error_kind") or "brain_failure")
        out[kind] = out.get(kind, 0) + 1
    return out
