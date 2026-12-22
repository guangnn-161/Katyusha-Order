from uuid import uuid4

from sqlalchemy import select
from .errors import CampaignError
from .ledger import settle
from .models import Dispatch, Member
from .ops import register_group


def register(db, campaign, stage, trials, now, *, manifest=None):
    if not trials or len(trials) != len(set(trials)) or (stage == "robustness" and len(trials) > 8):
        raise ValueError("Invalid simulation group.")
    for key in trials:
        other = db.scalar(select(Member.dispatch_id).where(
            Member.owner == campaign.owner, Member.trial == key, Member.state == "HELD",
        ))
        if other:
            raise CampaignError("TRIAL_HELD", "A group already holds this trial.")
    group_id = str(uuid4())
    job = register_group(db, campaign, stage, group_id, manifest or {"trials": list(trials)}, now,
                         simulation=manifest is not None)
    db.flush()
    dispatch = Dispatch(id=group_id, campaign_id=campaign.id, job_id=job.id, lease_owner=group_id,
                        lease_until=int(now.timestamp()) + 120)
    db.add(dispatch)
    db.flush()
    db.add_all(Member(dispatch_id=dispatch.id, owner=campaign.owner, trial=trial, state="HELD") for trial in trials)
    db.flush()
    return dispatch


def observe_child(db, group, trial, receipt, *, received=True):
    member = db.get(Member, (group.id, trial))
    state = "RECEIVED" if received else "RELEASED"
    if member is None or not receipt:
        raise CampaignError("RECEIPT_MISMATCH", "Child evidence does not match the group.")
    if member.state != "HELD" and (member.state, member.receipt) != (state, receipt):
        raise CampaignError("RECEIPT_MISMATCH", "Child evidence conflicts with prior settlement.")
    settle(db, group.campaign_id, trial, state, proof=receipt)
    member.state, member.receipt = state, receipt
    db.flush()
