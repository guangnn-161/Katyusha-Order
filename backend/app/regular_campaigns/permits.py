
"""Account-wide checks performed immediately before the durable send intent."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select

from app.db.models import OpsDurableJob
from .errors import CampaignError
from .models import Dispatch, GroupWork, Member


@dataclass(frozen=True)
class Capacity:
    observed_at: datetime
    remaining: int | None
    group_limit: int | None
    external_groups: int = 0
    ownership_verified: bool = True


def check_capacity(snapshot, now, *, held_groups, held_children, size, campaign_cap):
    if not snapshot.ownership_verified or type(snapshot.external_groups) is not int or snapshot.external_groups < 0:
        raise CampaignError("OWNERSHIP_UNKNOWN", "Account ownership is not verified.")
    if not 0 <= (now - snapshot.observed_at).total_seconds() <= timedelta(minutes=2).total_seconds():
        raise CampaignError("QUOTA_UNKNOWN", "Quota snapshot is stale or otherwise unavailable.")
    if type(snapshot.remaining) is not int or snapshot.remaining < 0:
        raise CampaignError("QUOTA_UNKNOWN", "Quota has not been verified.")
    if snapshot.remaining < held_children + size:
        raise CampaignError("QUOTA_EXHAUSTED", "Not enough verified simulation slots for this group.")
    if type(snapshot.group_limit) is not int or snapshot.group_limit < 1:
        raise CampaignError("OWNERSHIP_UNKNOWN", "The concurrent group limit is unverified.")
    if snapshot.external_groups + held_groups >= min(snapshot.group_limit, campaign_cap):
        raise CampaignError("GROUP_LIMIT", "The concurrent group limit is reached.")


def check_account(db, campaign, dispatch_id, snapshot, now, size):
    active = select(Member.dispatch_id, Member.trial).join(
        GroupWork, GroupWork.dispatch_id == Member.dispatch_id,
    ).join(Dispatch, Dispatch.id == Member.dispatch_id).join(
        OpsDurableJob, OpsDurableJob.id == Dispatch.job_id,
    ).where(Member.owner == campaign.owner, Member.state == "HELD", Member.dispatch_id != dispatch_id,
            OpsDurableJob.post_intent_at.is_not(None)).subquery()
    groups, children = db.execute(select(func.count(func.distinct(active.c.dispatch_id)), func.count()).select_from(active)).one()
    check_capacity(snapshot, now, held_groups=groups, held_children=children, size=size,
                   campaign_cap=campaign.preview["max_groups"])


@contextmanager
def native_account_permit(root, owner):
    """Join the lock/marker protocol shared by Staged, Evolution and Grand Order."""
    from contextlib import ExitStack
    from app.memetic.gateway import simulation_permit

    with ExitStack() as stack:
        try:
            stack.enter_context(simulation_permit(root, owner))
        except (RuntimeError, OSError):
            raise CampaignError("EXTERNAL_OWNER", "An existing runner or pending native group owns the account.") from None
        yield
