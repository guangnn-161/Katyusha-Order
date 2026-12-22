
import json
from datetime import datetime, timedelta

from app.ops_center import jobs
from app.ops_center.service import JobTransaction
from .errors import CampaignError
from .identity import digest


def manifest_of(job):
    return json.loads(job.manifest_json)


def basis(campaign, job, who):
    return jobs.BoundaryState(
        who.account, campaign.region, who.generation, job.plan_revision, campaign.preview["digest"],
        campaign.id == job.target_ref and campaign.owner == who.account and campaign.region in who.regions,
        source_send_cap=manifest_of(job).get("source_send_cap"),
        warning_ids=frozenset(manifest_of(job).get("warnings", ())),
    )


def confirm(db, campaign, job, who, now, operation, manifest_digest, job_revision, minutes):
    manifest = manifest_of(job)
    if digest(manifest) != manifest_digest or job.revision != job_revision:
        raise CampaignError("MANIFEST_CHANGED", "Refresh and review the current manifest.")
    if operation not in jobs.OPERATIONS or type(minutes) is not int or not 1 <= minutes <= 30:
        raise CampaignError("INVALID_APPROVAL", "Invalid approval operation or expiry.", status=422)
    allowed = {
        "DISPATCH": {"QUEUED"},
        "TRACK_RECEIPT": {"RECEIPT_KNOWN", "POLLING"},
        "RECONCILE_READ": {"RECONCILE_REQUIRED"},
    }
    if job.status not in allowed[operation] or operation == "DISPATCH" and campaign.state not in {"RUNNING", "DRAINING"}:
        raise CampaignError("STATE_CONFLICT", "This operation is unavailable in the current state.")
    expiry = now + timedelta(minutes=minutes)
    if who.expires_at is not None:
        expiry = min(expiry, datetime.fromtimestamp(who.expires_at, now.tzinfo))
    scope = jobs.Scope(who.account, campaign.region, who.account, "UI")
    try:
        JobTransaction(db, now).confirm_job(
            scope, job.id, job_revision, state=basis(campaign, job, who), expires_at=expiry,
            allowed_operations=[operation], approved_send_cap=int(operation == "DISPATCH"),
            acknowledged_warning_ids=manifest.get("warnings", ()),
        )
    except jobs.JobCenterError as exc:
        raise CampaignError(exc.code, "This attempt cannot be approved.") from None


def permitted(job, who, now, operation):
    seal = jobs._read_confirmation(job)
    return bool(seal and seal["session_generation"] == who.generation and operation in seal["allowed_operations"]
                and job.confirm_expires_at > jobs._utc(now))
