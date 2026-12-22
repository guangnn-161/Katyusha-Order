from sqlalchemy import select

from .models import Event

ALLOWED = frozenset({
    "step", "reason", "status", "candidate", "job", "parent", "trial",
    "source", "phase", "corrects", "arm", "family", "round", "received", "held", "released",
})


def record(db, campaign_id, source_key, now, **payload):
    from app.core.redaction import redact_text
    if set(payload) - ALLOWED or any(not isinstance(value, (str, int)) for value in payload.values()):
        raise ValueError("Unsupported campaign event fields.")
    if payload.get("phase") not in {None, "TRAIN", "VALIDATION", "LOCKED", "FINAL"}:
        raise ValueError("Unknown evidence phase.")
    original = db.scalar(select(Event).filter_by(campaign_id=campaign_id, source_key=source_key))
    safe = {k: redact_text(v) if isinstance(v, str) else v for k, v in payload.items()}
    if original:
        if original.payload != safe:
            raise ValueError("Event replay changed the evidence.")
        return original.cursor
    if "corrects" in safe:
        target = db.get(Event, safe["corrects"])
        if target is None or target.campaign_id != campaign_id:
            raise ValueError("Event correction must belong to the same campaign.")
    new = Event(campaign_id=campaign_id, source_key=source_key, time=now.isoformat(), payload=safe)
    db.add(new)
    db.flush()
    if safe.get("step")=="campaign" and safe.get("status") in ("COMPLETED","STOPPED"):
        # Only publish a terminal transition once its transaction has succeeded.
        from .models import Campaign
        from sqlalchemy import event
        from app.memetic.studio_telegram import notify_finished
        campaign = db.get(Campaign,campaign_id)
        if campaign is not None:
            owner = campaign.owner
            state = "done" if safe["status"]=="COMPLETED" else "cancelled"
            ticket = object()
            db.info[ticket] = True

            def committed(session):
                if not session.in_nested_transaction() and session.info.pop(ticket,None):
                    notify_finished(owner,"orchestrator",campaign_id,state)

            event.listen(db,"after_commit",committed)
            event.listen(db,"after_rollback",lambda session: session.info.pop(ticket,None),once=True)
    return new.cursor
