"""Restricted, durable ACE terminal notifications shared by the studio and its sender."""
import re

KINDS = {
    "simulate":"Simulation", "batch-queue":"Batch Queue", "transfer-simulation":"Transfer",
    "cross-region-sweep":"Cross-region", "walk-forward":"Walk-forward",
    "evolution-study":"Evolution", "super":"SuperAlpha", "super-adaptive":"SuperAlpha Adaptive",
    "selection":"SuperAlpha Selection", "super_suggest":"Đề xuất SuperAlpha",
    "orchestrator":"Orchestrator Regular",
}
STATES = {"done":"Hoàn tất", "error":"Có lỗi", "cancelled":"Đã dừng",
          "partial":"Có mục lỗi hoặc chưa xác định"}


def enqueue(store, owner, kind, jid, state, done=0, total=0):
    if kind not in KINDS or state not in STATES or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}",jid):
        return
    # No user-supplied messages, names, expressions or exception strings in the outbox.
    done, total = max(0,int(done or 0)), max(0,int(total or 0))
    key = "ace-" + kind + "-" + jid
    with store.db(write=True) as db:
        db.execute("""INSERT INTO kt_events(owner,binding_revision,run_id,ordinal,event_type,created)
                    SELECT owner,revision,?,0,?,? FROM kt_bot
                    WHERE owner=? AND state='LINKED' AND notifications=1 AND NOT EXISTS (
                        SELECT 1 FROM kt_events WHERE owner=? AND run_id=? AND ordinal=0)""",
                   (key, f"ace:{kind}:{state}:{done}:{total}", store.clock(), owner, owner, key))


def render(kind):
    _, task, state, done, total = kind.split(":")
    progress = f" · Tiến độ {int(done)}/{int(total)}" if int(total)>0 else ""
    return f"ACE Studio · {KINDS[task]} · {STATES[state]}{progress}"


def repeated(db, event):
    # Collapse repeated interruption/recovery pairs for the same round, not milestones.
    kind=event["event_type"]
    if kind not in ("error","resume"):
        return False
    previous=db.execute("""SELECT event_type,state FROM kt_events WHERE owner=? AND binding_revision=?
           AND run_id=? AND ordinal=? AND created>? AND transition_seq<?
           ORDER BY transition_seq DESC LIMIT 2""",
           (event["owner"],event["binding_revision"],event["run_id"],event["ordinal"],
            event["created"]-600,event["transition_seq"])).fetchall()
    if not previous:
        return False
    if kind=="resume" and previous[0]["event_type"]=="error" and previous[0]["state"]=="VOID":
        return True
    return previous[0]["event_type"]==kind or (kind=="error" and len(previous)==2
            and previous[0]["event_type"]=="resume" and previous[1]["event_type"]=="error")
