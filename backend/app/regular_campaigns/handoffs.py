"""Persist the outcome of a Lab handoff, separately from any attempt to simulate."""
from uuid import uuid4

from sqlalchemy import select

from .errors import CampaignError
from .events import record
from .identity import digest
from .models import Handoff


def resolve(db, candidate, *, sender, receiver, purpose, version, state, reason, now,
            previous=None, context=None, draft=None):
    if state not in {"ACCEPTED", "WAITING", "REJECTED"} or not version or not reason:
        raise ValueError("A handoff outcome, reason, and evidence version are required.")
    route = [candidate.id, candidate.arm, sender, receiver, purpose]
    key = digest([candidate.campaign_id, *route, version])
    decision = {"reason": reason, "context": context or {}, "draft": draft}
    old = db.scalar(select(Handoff).where(Handoff.key == key))
    if old is not None:
        if old.initial_state != state or old.decision != decision or (previous and old.previous != previous):
            raise CampaignError("HANDOFF_REPLAY_CONFLICT", "Recorded handoff evidence changed.")
        return old
    if previous:
        prior = db.get(Handoff, previous)
        if not prior or [prior.candidate_id, prior.arm, prior.sender, prior.receiver, prior.purpose] != route:
            raise CampaignError("HANDOFF_SCOPE_CHANGED", "Previous handoff is outside this route.")
    row = Handoff(
        id=str(uuid4()), key=key, candidate_id=candidate.id, arm=candidate.arm,
        campaign_id=candidate.campaign_id, sender=sender, receiver=receiver, purpose=purpose,
        version=version, initial_state=state, state=state, decision=decision, previous=previous,
        work_id=str(uuid4()) if state == "ACCEPTED" else None, created_at=now.isoformat(),
    )
    db.add(row)
    db.flush()
    record(db, row.campaign_id, "handoff:" + row.id, now, step="handoff", phase="TRAIN",
           status=state, reason=reason, candidate=candidate.local_ref, arm=candidate.arm, source=sender + " → " + receiver)
    return row


def complete(db, row, observation, now):
    if row.state == "COMPLETED" and row.observation == observation:
        return row
    if row.state != "ACCEPTED" or not observation:
        raise CampaignError("HANDOFF_NOT_ACCEPTED", "Handoff lacks an accepted work item.")
    row.state = "COMPLETED"
    row.observation = observation
    record(db, row.campaign_id, "handoff:done:" + row.id, now, step="handoff", phase="TRAIN",
           status=row.state, reason="EVIDENCE_RETURNED", arm=row.arm, source=row.receiver)
    return row


def public(row):
    context = row.decision["context"]
    return {
        "id": row.id, "sender": row.sender, "receiver": row.receiver, "purpose": row.purpose,
        "version": row.version, "state": row.state, "reason": row.decision["reason"],
        "work_id": row.work_id, "previous": row.previous, "observation": row.observation,
        **{key: context[key] for key in ("next_evidence", "rule", "alternatives", "remaining") if key in context},
    }
