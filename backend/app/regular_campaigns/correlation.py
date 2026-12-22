
"""A shared 027 correlation admission path for campaign and 022 dossiers."""
import json
from uuid import uuid4

from sqlalchemy import select

from app.db.models import CorrelationRecheckJob, OpsCenterAuditEvent, OpsCorrelationQueueItem
from app.heuristics import dossier as lab
from app.ops_center import jobs
from app.ops_center.service import JobTransaction
from . import dossier, events
from .errors import CampaignError
from .identity import digest
from .models import Campaign, Candidate
from .schema import schema_ready

NAMES = {"SELF": "SELF_CORRELATION", "PRODUCTION": "PROD_CORRELATION"}
LEGACY = {"SELF": "SELF_CORR", "PRODUCTION": "PROD_CORR"}


def enqueue(db, owner, region, alpha_id, kind, *, source, reference, now):
    queue = OpsCorrelationQueueItem
    active = db.scalar(select(queue).where(queue.account_id == owner, queue.alpha_id == alpha_id,
                       queue.check_kind == kind, queue.status.in_(jobs.ACTIVE_QUEUE)))
    if active is None:
        old = lab._open_job(db, owner, alpha_id, LEGACY[kind])
        if old is not None:
            return dict(id=old.id, status=old.status, job_id=None, deduplicated=True,
                        kind=kind, source="LEGACY_022", wait_until=jobs._iso(old.retry_at), position=None)
    scope = jobs.Scope(owner, region, owner, "SERVICE")
    attempt_id = str(uuid4())
    payload = {"alpha_id": alpha_id, "check_kind": kind}
    attempt = dict(
        source_branch=source, source_attempt_key=attempt_id, source_ref=attempt_id, action="CORRELATION",
        target_ref=alpha_id, plan_revision=1, plan_hash=digest([owner, region, payload]),
        manifest={"budget_key": attempt_id, "source_send_cap": 1, "payload": payload},
    )
    try:
        result = JobTransaction(db, now).enqueue(scope, alpha_id=alpha_id, check_kind=kind,
            subject={"verified": True}, requester={"source_branch": source, "source_ref": reference}, attempt=attempt)
    except jobs.JobCenterError as exc:
        raise CampaignError(exc.code, str(exc)) from None
    item = result.get("item")
    return dict(id=item["id"] if item else None, status=item["status"] if item else "WAITING_SCOPE",
                job_id=item["job_id"] if item else None, kind=kind, position=item["position"] if item else None,
                source="OPS_027", deduplicated=result["deduplicated"], wait_until=item["retry_not_before"] if item else None)


def eligibility(db, campaign, candidate, checks):
    identity = dossier.alpha_id(db, campaign, candidate)
    try:
        allowed = lab.evaluate_recheck_eligibility(identity, checks, kind="REGULAR")
    except (lab.DossierConflictError, lab.DossierValidationError) as exc:
        return {"available": [], "reason": exc.code, "items": []}
    queue = OpsCorrelationQueueItem
    items = db.scalars(select(queue).filter_by(account_id=campaign.owner, region=campaign.region, alpha_id=identity)
                      .where(queue.status.in_(jobs.ACTIVE_QUEUE)).order_by(queue.enqueue_seq))
    result = [{"kind": row.check_kind, "status": row.status, "id": row.id,
               "wait_until": jobs._iso(row.retry_not_before)} for row in items if row.check_kind in NAMES]
    for kind, check_type in LEGACY.items():
        old = lab._open_job(db, campaign.owner, identity, check_type)
        if old and not any(item["kind"] == kind for item in result):
            result.append({"kind": kind, "status": old.status, "id": old.id, "wait_until": jobs._iso(old.retry_at)})
    return {"available": [kind for kind, name in NAMES.items() if name in allowed], "reason": None, "items": result}


def request(db, campaign, candidate_id, kinds, now):
    candidate = dossier.by_reference(db, campaign.owner, candidate_id, campaign_id=campaign.id)[1]
    identity = dossier.alpha_id(db, campaign, candidate)
    _, _, _, checks = dossier._read(db, campaign, candidate)
    options = eligibility(db, campaign, candidate, checks)
    if options["reason"]:
        raise CampaignError(options["reason"], "No correlation check can be requested for this dossier.")
    allowed = options["available"]
    if not kinds or len(kinds) != len(set(kinds)) or any(kind not in allowed for kind in kinds):
        raise CampaignError("CHECK_NOT_ELIGIBLE", "Only unresolved, eligible correlation checks can be requested.")
    outcomes = []
    for kind in kinds:
        item = enqueue(db, campaign.owner, campaign.region, identity, kind,
                       source="STAGED_SIMULATION", reference=candidate.id, now=now)
        outcomes.append(item)
        events.record(db, campaign.id, digest(["recheck", candidate.id, kind, item["id"]]), now,
                      step="correlation", status="REQUESTED", reason=kind, candidate=candidate.local_ref,
                      job=item["job_id"] or "", arm=candidate.arm)
    campaign.revision += 1
    return {"campaign_id": campaign.id, "candidate_id": candidate.id, "revision": campaign.revision, "items": outcomes}


def record_settlement(db, owner, region, alpha_id, kind, evidence, reference, now):
    """Only called inside an existing source settlement transaction."""
    name = NAMES.get(kind)
    check = evidence.get("check")
    if (name is None or evidence.get("verified") is not True or evidence.get("alpha_id") != alpha_id
            or evidence.get("check_kind") != kind or not isinstance(check, dict)
            or check.get("name") != name or not schema_ready(db.connection())):
        return
    rows = lab.normalize_checks([check], source="brain", include_missing=False)
    if not rows or rows[0]["status"] not in {"PASS", "FAIL", "WARNING"} or rows[0]["value"] is None:
        return
    check = rows[0]
    _attach_022(db, owner, region, alpha_id, reference, check, now)
    matches = db.execute(select(Campaign, Candidate).join(Candidate, Candidate.campaign_id == Campaign.id).where(
        Campaign.owner == owner, Campaign.region == region, Candidate.alpha_id == alpha_id,
    ))
    for campaign, candidate in list(matches):
        if dossier.alpha_id(db, campaign, candidate) != alpha_id or not dossier.final_unlocked(db, campaign, candidate.arm):
            continue
        dossier.observe(db, candidate, "CORRELATION_CHECK", now=now, phase="FINAL", source="brain",
                        key=digest(["corr", reference, kind]), checks=[check])
        events.record(db, campaign.id, digest(["corr-settlement", reference, candidate.id, kind]), now,
                      step="correlation", status=check["status"], candidate=candidate.local_ref, reason=kind,
                      arm=candidate.arm, phase="FINAL")


def _attach_022(db, owner, region, alpha_id, job_id, check, now):
    queue = db.scalar(select(OpsCorrelationQueueItem).filter_by(account_id=owner, region=region, job_id=job_id))
    if queue is None:
        return
    audit = db.scalars(select(OpsCenterAuditEvent).filter_by(
        account_id=owner, region=region, queue_id=queue.id, event_type="CORRELATION_REQUESTED"))
    refs = {saved["source_ref"] for row in audit if (saved := json.loads(row.evidence_json).get("requester"))
            and saved.get("source_branch") == "HEURISTICS"}
    for ref in refs:
        try:
            subject = lab._resolve(db, owner, ref)
        except lab.DossierNotFoundError:
            continue
        if subject.alpha_id == alpha_id:
            lab._new_observation(db, owner, subject.key, "CHECK_UPDATED", now=now, source="brain",
                                 event_key=f"corr-027:{job_id}:{subject.key}", alpha_id=alpha_id,
                                 evidence={"checks": [check]})


def legacy_can_dispatch(db, owner, legacy_job, now):
    queue = OpsCorrelationQueueItem
    kind = "SELF" if legacy_job.check_type == "SELF_CORR" else "PRODUCTION"
    duplicate_or_occupied = db.scalar(select(queue.id).where(
        queue.account_id == owner, queue.status.in_(jobs.ACTIVE_QUEUE),
        queue.holds_slot.is_(True) | ((queue.alpha_id == legacy_job.alpha_id) & (queue.check_kind == kind)),
    ).limit(1))
    old_running = db.scalar(select(CorrelationRecheckJob.id).where(
        CorrelationRecheckJob.account_id == owner, CorrelationRecheckJob.status == "RUNNING",
        CorrelationRecheckJob.id != legacy_job.id,
    ).limit(1))
    deadline, hold = jobs._throttle(db, owner)
    return not (legacy_job.status == "RUNNING" or duplicate_or_occupied or old_running or hold
                or (deadline and deadline > jobs._utc(now)))
