"""Durable Telegram outbox. Only trusted state transitions enter this table."""

import json
import re

SCHEMA = """
CREATE TABLE IF NOT EXISTS kt_bot (
 owner TEXT PRIMARY KEY, source_ref TEXT, revision INTEGER NOT NULL, state TEXT NOT NULL,
 notifications INTEGER NOT NULL, linked_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS kt_events (
 transition_seq INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL,
 binding_revision INTEGER NOT NULL, run_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
 event_type TEXT NOT NULL, created REAL NOT NULL, state TEXT NOT NULL DEFAULT 'PENDING',
 attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0, message_id INTEGER,
 UNIQUE(binding_revision,run_id,ordinal,event_type,transition_seq)
);
CREATE UNIQUE INDEX IF NOT EXISTS kt_milestones ON kt_events(owner,binding_revision,run_id,ordinal,event_type)
 WHERE event_type IN ('start','round','complete','stop');
CREATE TABLE IF NOT EXISTS kt_settings_commands (
 owner TEXT, command_id TEXT, revision INTEGER, operation TEXT, result TEXT,
 PRIMARY KEY(owner,command_id)
);
CREATE TABLE IF NOT EXISTS kt_actions (
 code TEXT PRIMARY KEY, owner TEXT, binding_revision INTEGER, run_id TEXT,
 scope TEXT, auth_id TEXT, revision INTEGER, operation TEXT, expires_at REAL,
 state TEXT, session_epoch TEXT, card_scope TEXT, message_id INTEGER
);
CREATE INDEX IF NOT EXISTS kt_actions_owner ON kt_actions(owner,state);
CREATE TRIGGER IF NOT EXISTS kt_started AFTER INSERT ON katyusha_events WHEN NEW.event='started'
BEGIN
 INSERT OR IGNORE INTO kt_events(owner,binding_revision,run_id,ordinal,event_type,created)
 SELECT owner,revision,NEW.run_id,1,'start',NEW.created FROM kt_active WHERE id=NEW.run_id;
END;
CREATE VIEW IF NOT EXISTS kt_active AS
 SELECT b.owner,b.revision,r.id FROM runs r JOIN katyusha_runs k ON k.run_id=r.id
 JOIN kt_bot b ON b.owner=r.account AND k.owner=b.owner
 WHERE b.state='LINKED' AND b.notifications=1 AND k.controller='katyusha'
 AND r.digest=k.config_digest AND coalesce(json_extract(r.manifest,'$.run_kind'),'regular')='regular';
CREATE TRIGGER IF NOT EXISTS kt_clear_auth AFTER UPDATE OF status ON runs
 WHEN OLD.status='WAITING_AUTH' AND NEW.status!='WAITING_AUTH'
BEGIN
 UPDATE kt_actions SET state='VOID' WHERE owner=NEW.account AND run_id=NEW.id
 AND scope IN ('request','live') AND state IN ('OPEN','PENDING');
END;
CREATE TRIGGER IF NOT EXISTS kt_transition AFTER UPDATE OF completed,status,detail ON runs
 WHEN NEW.completed<>OLD.completed OR NEW.status<>OLD.status OR NEW.detail<>OLD.detail
BEGIN
 INSERT OR IGNORE INTO kt_events(owner,binding_revision,run_id,ordinal,event_type,created)
 SELECT owner,revision,NEW.id,NEW.completed,'round',NEW.updated FROM kt_active
 WHERE id=NEW.id AND NEW.completed>OLD.completed;
 INSERT OR IGNORE INTO kt_events(owner,binding_revision,run_id,ordinal,event_type,created)
 SELECT owner,revision,NEW.id,max(1,NEW.completed+CASE WHEN NEW.status IN ('COMPLETED','CANCELLED')
 THEN 0 ELSE 1 END),kind,NEW.updated FROM kt_active CROSS JOIN (SELECT CASE
 WHEN NEW.status='COMPLETED' THEN 'complete'
 WHEN NEW.status='CANCELLED' THEN 'stop'
 WHEN NEW.status='BUDGET_EXHAUSTED' OR NEW.detail LIKE '%QUOTA%' THEN 'quota'
 WHEN NEW.status='WAITING_AUTH' THEN 'auth'
 WHEN OLD.status IN ('WAITING_AUTH','PAUSED') AND NEW.status IN ('READY','RUNNING') THEN 'resume'
 WHEN NEW.detail LIKE '%RECONCIL%' THEN 'reconcile'
 WHEN NEW.status IN ('ERROR','FAILED') OR (NEW.status='PAUSED' AND NEW.detail NOT IN ('','MANUAL')) THEN 'error'
 END AS kind) WHERE id=NEW.id AND kind IS NOT NULL AND
 (NEW.status<>OLD.status OR (NEW.detail<>OLD.detail AND NEW.status='PAUSED'));
END;
"""

LABELS = {
    "start": "Đã bắt đầu",
    "round": "Đã chốt vòng",
    "auth": "Chờ xác thực · Mở Katyusha hoặc bắt đầu trên thẻ.",
    "reconcile": "Cần đối soát · Kiểm tra biên nhận trên web.",
    "quota": "Hết quota · Kiểm tra hạn mức.",
    "resume": "Đã tiếp tục",
    "error": "Gián đoạn · Xem chi tiết trên web.",
    "stop": "Đã dừng",
    "complete": "Hoàn tất",
    "status": "Trạng thái",
}
PHASES = {
    "terms": "Probe",
    "candidates": "Ứng viên",
    "research-candidates": "Ứng viên",
    "mutations": "Mutation",
    "pruning": "Bỏ term",
    "memetic": "Tìm tổ hợp",
}


def install(db):
    db.executescript(SCHEMA)


def recover(db, owner, now):
    # Called under the single sender lock after restart, never resend unacknowledged requests.
    db.execute("UPDATE kt_events SET state='UNKNOWN' WHERE owner=? AND state='SENDING'", (owner,))
    db.execute(
        """INSERT OR IGNORE INTO kt_events(owner,binding_revision,run_id,ordinal,event_type,created)
        SELECT a.owner,a.revision,a.id,1,'start',e.created FROM kt_active a JOIN kt_bot b ON b.owner=a.owner
        JOIN katyusha_events e ON e.run_id=a.id AND e.event='started'
        WHERE a.owner=? AND e.created>=b.linked_at AND e.created>=?""",
        (owner, now - 86400),
    )


def brief(store, owner, rid, kind, ordinal=None):
    """Use the dashboard projection and a fixed message vocabulary. No raw phase/reason or expression."""
    from ..campaign_progress import regular_view

    view = regular_view(store.path.parent, owner, rid)
    if not view:
        raise LookupError
    totals = (view.get("progress") or {}).get("total", {})
    row = store.get(rid)
    conf = json.loads(row["manifest"])["settings"]

    def safe(s):
        return s if isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", s) else "—"

    def count(key):
        return int(totals.get(key) or 0)

    ordinal = ordinal or view["ordinal"]
    cycle, number = divmod(ordinal - 1, max(1, view["rounds"]))
    phase = PHASES.get(view["phase"], safe(view["status"]))
    ds = view["dataset"]
    if ordinal != view["ordinal"]:
        earlier = store.round_record(rid, ordinal)
        if earlier:
            ds = earlier["dataset"]
            phase = PHASES.get(earlier["phase"], "Đã chốt")
    app = "Katyusha" if view["controller"] == "katyusha" else "Grand Order"
    return (
        f"{app} · Memetic Regular · {safe(rid)[:12]} · {LABELS[kind]}\n"
        f"{safe(conf.get('region'))} D{int(conf.get('delay', 1))} {safe(conf.get('universe'))} · {safe(ds)}\n"
        f"Chu kỳ {cycle + 1} · Vòng {number + 1}/{view['rounds']} · {phase}\n"
        f"Toàn ca · Nhận mới {count('accepted')} · Dùng lại {count('reused')} · Chờ {count('pending')} · PASS {count('passed')}\n"
        f"Cập nhật {int(view['updated'])}"
    )
