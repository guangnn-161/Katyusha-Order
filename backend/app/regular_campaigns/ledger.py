from sqlalchemy import func, select

from .errors import CampaignError
from .models import Campaign, Claim, Dispatch, Member

ACTIVE = ("HELD", "RECEIVED")


def hold(db, campaign_id, owner, arm, trial, step, *, total_cap, step_cap):
    if any(type(cap) is not int or cap < 0 for cap in (total_cap, step_cap)):
        raise ValueError("Caps must be nonnegative integers.")
    if arm in {"A", "B"}:
        total_cap = min(total_cap, 40)
    campaign = db.get(Campaign, campaign_id)
    if not campaign or campaign.owner != owner:
        raise CampaignError("NOT_FOUND", "Campaign unavailable.", status=404)
    if campaign.stop_mode == "NOW":
        return False
    existing = db.get(Claim, (campaign_id, arm, trial))
    if existing:
        return False
    counted = select(func.count()).select_from(Claim).where(
        Claim.campaign_id == campaign_id, Claim.arm == arm, Claim.state.in_(ACTIVE),
    )
    physical = select(func.count(func.distinct(Claim.trial))).where(
        Claim.campaign_id == campaign_id, Claim.state.in_(ACTIVE),
    )
    if db.scalar(counted) >= total_cap or db.scalar(counted.where(Claim.step == step)) >= step_cap:
        return False
    same_trial = db.scalar(select(Claim.trial).where(
        Claim.campaign_id == campaign_id, Claim.trial == trial, Claim.state.in_(ACTIVE),
    ).limit(1))
    if not same_trial and db.scalar(physical) >= (80 if arm in {"A", "B"} else total_cap):
        return False
    db.add(Claim(campaign_id=campaign_id, arm=arm, trial=trial, step=step, state="HELD"))
    db.flush()
    return True


def physical_member(db, campaign_id, owner, trial):
    return db.scalar(select(Member).join(Dispatch, Dispatch.id == Member.dispatch_id).where(
        Dispatch.campaign_id == campaign_id, Member.owner == owner, Member.trial == trial,
    ))


def join_verified(db, *, campaign_id, owner, arm, trial, step, total_cap, step_cap):
    """Attach an independently committed request to an existing physical trial."""
    member = physical_member(db, campaign_id, owner, trial)
    if member is None or member.state not in ACTIVE or (member.state == "RECEIVED" and not member.receipt):
        return False
    if not hold(db, campaign_id, owner, arm, trial, step, total_cap=total_cap, step_cap=step_cap):
        return False
    if member.state == "RECEIVED":
        claim = db.get(Claim, (campaign_id, arm, trial))
        claim.state, claim.proof = "RECEIVED", member.receipt
        db.flush()
    return True


def reused(db, campaign_id, arm, trial, step, proof):
    if not proof:
        raise ValueError("Reuse requires evidence.")
    if not db.get(Claim, (campaign_id, arm, trial)):
        db.add(Claim(campaign_id=campaign_id, arm=arm, trial=trial, step=step, state="REUSED", proof=proof))
        db.flush()


def settle(db, campaign_id, trial, state, *, proof):
    if state not in {"RECEIVED", "RELEASED"} or not proof:
        raise CampaignError("PROOF_REQUIRED", "Child settlement requires explicit evidence.")
    rows = list(db.scalars(select(Claim).filter_by(campaign_id=campaign_id, trial=trial).where(Claim.state != "REUSED")))
    if not rows or any(row.state != "HELD" and (row.state != state or row.proof != proof) for row in rows):
        raise CampaignError("SETTLEMENT_CONFLICT", "Settlement conflicts with existing evidence.")
    for row in rows:
        row.state, row.proof = state, proof
    db.flush()


def search_capacity(db, campaign, round_cap):
    limits = campaign.preview["limits"]
    rows = list(db.scalars(select(Claim).filter_by(campaign_id=campaign.id, arm="SINGLE").where(Claim.state.in_(ACTIVE))))
    search = sum(row.step == "search" for row in rows)
    reserved = sum(max(0, limits[step] - sum(row.step == step for row in rows))
                   for step in ("pilot", "rescue", "robustness"))
    return {"received": sum(row.state == "RECEIVED" for row in rows),
            "held": sum(row.state == "HELD" for row in rows),
            "search_committed": search, "reserved_other_steps": reserved, "search_cap": limits["search"],
            "campaign_cap": campaign.preview["budget"],
            "available": max(0, min(round_cap, limits["search"] - search,
                                    campaign.preview["budget"] - len(rows) - reserved))}


def totals(db, campaign_id):
    rows = list(db.scalars(select(Claim).filter_by(campaign_id=campaign_id)))
    steps = ["pilot", "rescue", "robustness"]
    if db.get(Campaign, campaign_id).draft.get("direction_plan"):
        steps.append("search")
    return {
        "received": len({row.trial for row in rows if row.state == "RECEIVED"}),
        "held": len({row.trial for row in rows if row.state == "HELD"}),
        "reused": len({row.trial for row in rows if row.state == "REUSED"}),
        "steps": {step: sum(row.step == step and row.state == "RECEIVED" for row in rows)
                  for step in steps},
    }
