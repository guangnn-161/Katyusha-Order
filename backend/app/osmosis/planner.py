"""Order native Osmosis writes and verify the full-scope point budget."""

from collections.abc import Mapping

ORDER_VERSION = "027-osmosis-execution-v1"


def order_changes(before, target, *, native_cap=100_000, frozen=()):
    """Return the ordered writes and totals, preserving native nulls."""
    if (not isinstance(before, Mapping) or not isinstance(target, Mapping)
            or type(native_cap) is not int or native_cap <= 0):
        raise ValueError("SCOPE_POINTS_OR_CAP_UNVERIFIED")
    if before.keys() != target.keys():
        raise ValueError("SCOPE_MEMBERSHIP_MISMATCH")
    if (any(not isinstance(key, str) or not key for key in before)
            or any(p is not None and (type(p) is not int or p < 0)
                   for p in (*before.values(), *target.values()))):
        raise ValueError("SCOPE_POINTS_OR_CAP_UNVERIFIED")
    frozen = set(frozen)
    if not frozen <= before.keys():
        raise ValueError("SCOPE_RULES_UNVERIFIED")
    if any(before[key] != target[key] for key in frozen):
        raise ValueError("PROTECTED_OR_UNWRITABLE_CHANGE")

    cap = min(100_000, native_cap)
    total_before = sum(p or 0 for p in before.values())
    total_target = sum(p or 0 for p in target.values())
    if max(total_before, total_target) > cap:
        raise ValueError("SCOPE_CAP_EXCEEDED")

    reductions, increases = [], []
    for key in sorted(before):
        old, new = before[key], target[key]
        if old == new:
            continue
        if new is None or (new or 0) < (old or 0):
            reductions.append(key)
        else:
            # A verified null-to-zero restoration is a non-decrease.
            increases.append(key)

    subtotal = after_reductions = total_before
    changes = []
    for phase, keys in (("REDUCTION", reductions), ("INCREASE", increases)):
        for key in keys:
            old, new = before[key], target[key]
            after = subtotal - (old or 0) + (new or 0)
            if not 0 <= after <= cap:
                raise ValueError("INTERMEDIATE_CAP_VIOLATION")
            changes.append(dict(alpha_id=key, before_points=old, target_points=new,
                                phase=phase, total_before=subtotal, total_after=after))
            subtotal = after
        if phase == "REDUCTION":
            after_reductions = subtotal
    return dict(order_version=ORDER_VERSION, changes=changes, effective_cap=cap, total_before=total_before,
                total_after_reductions=after_reductions, total_target=total_target)
