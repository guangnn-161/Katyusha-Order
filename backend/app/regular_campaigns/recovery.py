
"""Merge verified transport observations without releasing ambiguous children."""
from dataclasses import asdict
from datetime import datetime
import re

from sqlalchemy import select

from app.ops_center import jobs
from app.ops_center.service import JobTransaction
from . import groups
from .approvals import manifest_of
from .identity import digest
from .models import Member, SimulationBackoff
from .transport import ChildProof, GroupRead


def receipt_for(job, reference):
    if not isinstance(reference, str) or not reference.startswith(("/simulations/", "https://api.worldquantbrain.com/simulations/")):
        return None
    receipt = jobs.Receipt(reference)
    try:
        jobs._receipt_identity(job, receipt, False)
    except jobs.JobCenterError:
        return None
    return receipt


def throttle(db, campaign, work, now, retry):
    row = db.get(SimulationBackoff, campaign.owner)
    if row is None:
        row = SimulationBackoff(owner=campaign.owner)
        db.add(row)
    deadline = jobs.retry_after_deadline(retry, now)
    if deadline is None:
        row.unknown = True
        work.blocking = "RETRY_AFTER_UNKNOWN"
    else:
        known = datetime.fromisoformat(row.wait_until.removesuffix("Z")) if row.wait_until else deadline
        row.wait_until = work.wait_until = max(deadline, known).isoformat() + "Z"
        work.blocking = "RATE_LIMITED"


def throttled(db, campaign, now):
    row = db.get(SimulationBackoff, campaign.owner)
    return bool(row and (row.unknown or row.wait_until
                         and datetime.fromisoformat(row.wait_until.replace("Z", "")) > jobs._utc(now)))


def reconcile_state(db, scope, job, now, reason):
    JobTransaction(db, now)._ambiguous(db, scope, job, jobs._utc(now), reason)


def valid_group(job, reply):
    if not isinstance(reply, GroupRead) or reply.status != 200:
        return False
    receipt = receipt_for(job, reply.receipt)
    if not receipt or reply.job_id != job.id or reply.manifest != digest(manifest_of(job)):
        return False
    return job.receipt_hash is None or jobs._receipt_identity(job, receipt, False)[1] == job.receipt_hash


def observe_children(reply, work, dispatch, db):
    members = {row.trial: row for row in db.scalars(select(Member).filter_by(dispatch_id=dispatch.id))}
    usable, conflicts = {}, set()
    for proof in reply.children:
        if (not isinstance(proof, ChildProof) or not isinstance(proof.trial, str) or proof.trial not in members
                or not isinstance(proof.receipt_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", proof.receipt_id)
                or type(proof.received) is not bool or proof.evidence is not None and not isinstance(proof.evidence, dict)):
            continue
        before = usable.setdefault(proof.trial, proof)
        if before != proof:
            conflicts.add(proof.trial)
    by_receipt = {}
    for trial, proof in usable.items():
        other = by_receipt.setdefault(proof.receipt_id, trial)
        if other != trial:
            conflicts.update((trial, other))
    by_receipt.update({value["receipt_id"]: trial for trial, value in work.outcomes.items()})
    return [proof for trial, proof in usable.items()
            if trial not in conflicts and by_receipt[proof.receipt_id] == trial
            and (members[trial].state == "HELD" or work.outcomes.get(trial) == asdict(proof))]


def merge_child(db, work, dispatch, proof):
    previous = work.outcomes.get(proof.trial)
    value = asdict(proof)
    if previous is not None:
        return previous == value
    if any(saved["receipt_id"] == proof.receipt_id for saved in work.outcomes.values()):
        return False
    groups.observe_child(db, dispatch, proof.trial, proof.receipt_id, received=proof.received)
    work.outcomes = {**work.outcomes, proof.trial: value}
    return True
