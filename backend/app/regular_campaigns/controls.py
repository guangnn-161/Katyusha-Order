
from sqlalchemy import select

from app.core.config import get_settings
from app.db.models import OpsDurableJob
from app.ops_center.jobs import Scope
from app.ops_center.service import JobTransaction
from . import events, groups
from .adapters import rescue
from .errors import CampaignError
from .models import Dispatch, GroupWork, Member


def admission_enabled():
    return get_settings().campaign_admission_enabled


def require_admission():
    if not admission_enabled():
        raise CampaignError("CAMPAIGN_ADMISSION_CLOSED",
                            "New campaigns and dispatches are paused. Receipt reconciliation remains available.",
                            status=403)


def owned(db, campaign, job_id):
    dispatch = db.scalar(select(Dispatch).filter_by(campaign_id=campaign.id, job_id=job_id))
    work = db.get(GroupWork, dispatch.id) if dispatch else None
    job = db.get(OpsDurableJob, job_id) if work else None
    if job is None:
        raise CampaignError("NOT_FOUND", "Campaign job unavailable.", status=404)
    return dispatch, work, job


def set_control(db, campaign, command, now):
    allowed = {
        "PAUSE": ({"RUNNING"}, "PAUSED", "NONE"),
        "RESUME": ({"PAUSED"}, "RUNNING", "NONE"),
        "STOP_AFTER_ROUND": ({"RUNNING", "PAUSED"}, "DRAINING", "AFTER_ROUND"),
        "STOP_NOW": ({"RUNNING", "PAUSED", "DRAINING"}, "STOPPED", "NOW"),
    }
    if command not in allowed or campaign.state not in allowed[command][0]:
        raise CampaignError("STATE_CONFLICT", "This control is unavailable for the current campaign state.")
    _, campaign.state, campaign.stop_mode = allowed[command]
    campaign.revision += 1
    if command == "STOP_NOW":
        _cancel_unsent(db, campaign, now)
    events.record(db, campaign.id, f"control:{campaign.revision}", now, step="campaign",
                  status=campaign.state, reason=command)


def _cancel_unsent(db, campaign, now):
    pairs = db.execute(select(Dispatch, OpsDurableJob).join(GroupWork, GroupWork.dispatch_id == Dispatch.id).join(
        OpsDurableJob, OpsDurableJob.id == Dispatch.job_id,
    ).where(Dispatch.campaign_id == campaign.id, OpsDurableJob.status.in_(("QUEUED", "RESERVED")),
            OpsDurableJob.post_intent_at.is_(None))).all()
    for dispatch, job in pairs:
        cancel_unsent_job(db, campaign, dispatch, job, now, reason="CAMPAIGN_STOPPED_UNSENT")


def cancel_unsent_job(db, campaign, dispatch, job, now, *, reason):
    if job.status not in {"QUEUED", "RESERVED"} or job.post_intent_at is not None:
        return False
    scope = Scope(campaign.owner, campaign.region, campaign.owner, "SERVICE")
    JobTransaction(db, now).cancel_job(scope, job.id, job.revision, reason=reason)
    work = db.get(GroupWork, dispatch.id)
    work.blocking = reason
    rescue.update_charge(work, state="CANCELLED_UNSENT", proof="GUARANTEED_UNSENT")
    for member in db.scalars(select(Member).filter_by(dispatch_id=dispatch.id, state="HELD")):
        groups.observe_child(db, dispatch, member.trial, f"unsent:{job.id}:{member.trial}", received=False)
    return True
