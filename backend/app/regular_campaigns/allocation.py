"""Reserve exploration and immutably apportion one bounded search round."""
from fractions import Fraction
from math import ceil

from sqlalchemy import select

from . import events
from .identity import digest
from .models import AllocationRound, Event


def apportion(slots, weights, caps):
    """Largest remainder with iterative saturation and input-order ties."""
    grants = [0] * len(caps)
    active = [i for i, (weight, cap) in enumerate(zip(weights, caps, strict=True)) if weight > 0 and cap > 0]
    while slots and active:
        total = sum(weights[i] for i in active)
        share = {i: slots * weights[i] / total for i in active}
        saturated = [i for i in active if share[i] >= caps[i]]
        if saturated:
            for i in saturated:
                grants[i] = caps[i]
                slots -= caps[i]
            active = [i for i in active if i not in saturated]
            continue
        for i in active:
            grants[i] = int(share[i])
        remainder = slots - sum(grants[i] for i in active)
        for i in sorted(active, key=lambda i: (grants[i] - share[i], i))[:remainder]:
            grants[i] += 1
        break
    return grants


def eligible_samples(samples, watermark):
    unique = {}
    for row in sorted(samples, key=lambda row: (row["event"], row["trial"])):
        if row["event"] > watermark:
            continue
        previous = unique.get(row["trial"])
        if previous is None or not previous.get("eligible", True) and row.get("eligible", True):
            unique[row["trial"]] = row
    return sorted(unique.values(), key=lambda row: (row["event"], row["trial"]))


def allocate(policy, rows, n, cursor=0):
    adaptive = policy["mode"] == "ADAPTIVE"
    reserved = ceil(Fraction(n * policy["exploration_pct"], 100)) if adaptive else 0
    remaining = reserved
    caps = [max(0, row["capacity"]) if row["eligible"] and row["signal"] not in {"RED", "DEAD"} else 0
            for row in rows]
    explored = [0] * len(rows)
    while remaining:
        in_order = [(cursor + offset) % len(rows) for offset in range(len(rows))]
        eligible = [i for i in in_order if rows[i]["explore"] and explored[i] < caps[i]]
        index = next((i for i in eligible if rows[i]["reserve"]), eligible[0] if eligible else None)
        if index is None:
            break
        explored[index] += 1
        remaining -= 1
        cursor = (index + 1) % len(rows)

    candidates = [i for i, row in enumerate(rows)
                  if caps[i] > explored[i] and (not adaptive or not row["reserve"])]
    competing = [i for i in candidates if rows[i]["signal"] == "GREEN" or not adaptive]
    observed = [i for i in candidates if rows[i]["signal"] == "GREEN" or not rows[i].get("sample_count", 0)]
    rates = [Fraction(row["passed"], row["total"]) if row["total"] else Fraction(0) for row in rows]
    basis, weights = "FIXED", [Fraction(str(row["weight"])) for row in rows]
    if adaptive:
        if any(rows[i]["total"] < policy["minimum_samples"] for i in observed) or not competing and observed:
            basis, competing = "FIXED_INSUFFICIENT_SAMPLE", observed
        elif not sum(rates[i] for i in competing):
            basis, competing = "FIXED_ZERO_SCORE", competing or observed
        else:
            basis, weights = "TRAIN_RATE", rates
    active = set(competing)
    exploited = apportion(n - reserved, weights, [cap - explored[i] if i in active else 0
                                                  for i, cap in enumerate(caps)])
    grants = []
    for i, row in enumerate(rows):
        reasons = list(row["reasons"])
        if explored[i]:
            reasons.append("PROTECTED_EXPLORATION")
        if exploited[i]:
            reasons.append(basis)
        if not reasons:
            if row["signal"] == "YELLOW" or row["reserve"]:
                reasons.append("AWAITING_EXPLORATION")
            elif basis == "TRAIN_RATE" and not rates[i]:
                reasons.append("ZERO_TRAIN_RATE")
            else:
                reasons.append("NO_SHARE_THIS_ROUND")
        grants.append({"direction": row["direction"], "explore": explored[i], "exploit": exploited[i],
                       "grant_reasons": reasons})
    return {"basis": basis, "grants": grants, "exploration_reserved": reserved, "exploration_unallocated": remaining,
            "exploration_cursor": cursor, "unallocated": n - sum(explored) - sum(exploited)}


def freeze(db, campaign, number, watermark, policy, directions, samples, n, cursor, now, *, budget=None, families=None, closed=()):
    key = campaign.id, "SINGLE", number
    if saved := db.get(AllocationRound, key):
        return saved.snapshot
    decision = allocate(policy, directions, n, cursor)
    snapshot = {"campaign": campaign.id, "arm": "SINGLE", "round": number,
                "watermark": watermark, "policy": policy, "available": n, "directions": directions,
                "families": families or {}, "closed_families": sorted(closed), "samples": eligible_samples(samples, watermark),
                "budget_before": budget if budget is not None else {"available": n},
                "budget_after": {"planned": n - decision["unallocated"], "unallocated": decision["unallocated"]},
                **decision}
    snapshot["digest"] = digest(snapshot)
    db.add(AllocationRound(campaign_id=campaign.id, arm="SINGLE", number=number, snapshot=snapshot))
    events.record(db, campaign.id, f"allocation:{number}", now, step="allocation", status="FROZEN",
                  reason=decision["basis"] if decision["unallocated"] < n else "NO_ELIGIBLE_DIRECTION",
                  arm="SINGLE", phase="TRAIN", round=number)
    return snapshot


def settlements(db, campaign, number=None):
    query = select(Event).filter_by(campaign_id=campaign.id)
    query = query.where(Event.source_key == f"allocation:close:{number}") if number is not None else (
        query.where(Event.source_key.startswith("allocation:close:")))
    return [{key: row.payload[key] for key in ("round", "received", "held", "released")}
            for row in db.scalars(query.order_by(Event.cursor))]


def snapshots(db, campaign):
    return [row.snapshot for row in db.scalars(select(AllocationRound).filter_by(campaign_id=campaign.id)
                                            .order_by(AllocationRound.number))]
