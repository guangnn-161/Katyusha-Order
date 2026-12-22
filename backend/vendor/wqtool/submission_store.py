"""Durable per-account daily review and submission ledger."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

VIETNAM = ZoneInfo("Asia/Ho_Chi_Minh")
LEDGER = "daily_submissions.sqlite"
OPEN = ("INTENT", "RECONCILE")


def policy_day(timestamp):
    return datetime.fromtimestamp(timestamp, VIETNAM).date().isoformat()


def day_bounds(day):
    start = datetime.combine(datetime.fromisoformat(day).date(), time(), VIETNAM)
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def native_timestamp(text):
    parsed = datetime.fromisoformat(text)
    if parsed.utcoffset() is None:
        raise ValueError("BRAIN timestamp has no timezone")
    return parsed.timestamp()


SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_review (
    account_id TEXT NOT NULL, day TEXT NOT NULL, status TEXT NOT NULL,
    updated_at REAL NOT NULL, next_check_at REAL, reason TEXT NOT NULL DEFAULT '',
    selected_alpha TEXT, PRIMARY KEY(account_id, day)
);
CREATE TABLE IF NOT EXISTS candidate_review (
    account_id TEXT NOT NULL, day TEXT NOT NULL, alpha_id TEXT NOT NULL,
    passed_at REAL, payload TEXT NOT NULL, require_pyramid INTEGER NOT NULL,
    result TEXT NOT NULL DEFAULT 'PENDING'
        CHECK(result IN ('PENDING','INELIGIBLE','SUBMITTABLE','ALREADY_SUBMITTED')),
    checked_at REAL, reason TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(account_id, day, alpha_id),
    FOREIGN KEY(account_id, day) REFERENCES daily_review(account_id, day),
    CHECK(result <> 'SUBMITTABLE' OR checked_at IS NOT NULL)
);
CREATE TABLE IF NOT EXISTS submission_intent (
    account_id TEXT NOT NULL, day TEXT NOT NULL, alpha_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('INTENT','RECONCILE','CONFIRMED','REJECTED')),
    created_at REAL NOT NULL, evidence TEXT NOT NULL, next_check_at REAL,
    PRIMARY KEY(account_id, day),
    FOREIGN KEY(account_id, day, alpha_id) REFERENCES candidate_review(account_id, day, alpha_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS submission_one_open ON submission_intent(account_id)
WHERE state IN ('INTENT','RECONCILE');
CREATE TABLE IF NOT EXISTS submitted_alpha (
    account_id TEXT NOT NULL, alpha_id TEXT NOT NULL, submitted_at REAL NOT NULL,
    observed_at REAL NOT NULL, source TEXT NOT NULL CHECK(source IN ('AUTO','BRAIN_HISTORY')),
    PRIMARY KEY(account_id, alpha_id)
);
CREATE INDEX IF NOT EXISTS submission_day_lookup ON submitted_alpha(account_id, submitted_at);
PRAGMA user_version = 1;
"""


class SubmissionStore:
    def __init__(self, root, *, read_only=False):
        self.path = root.resolve() / LEDGER
        if not read_only:
            with self.db(write=True) as db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    for sql in SCHEMA.split(";"):
                        if sql.strip():
                            db.execute(sql)
                elif version != 1:
                    raise ValueError("Phiên bản sổ submit chưa được hỗ trợ.")

    @contextmanager
    def db(self, *, write=False):
        mode = "rwc" if write else "ro"
        db = sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=3)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with db:
                yield db
        finally:
            db.close()

    def begin(self, account, day, candidates, now):
        with self.db(write=True) as db:
            added = db.execute("""INSERT OR IGNORE INTO daily_review
                (account_id,day,status,updated_at) VALUES (?,?,'SCANNING',?)""",
                (account, day, now)).rowcount
            if added:
                db.executemany("""INSERT INTO candidate_review
                    (account_id,day,alpha_id,passed_at,payload,require_pyramid) VALUES (?,?,?,?,?,?)""",
                    ((account, day, alpha, passed, json.dumps(payload), pyramid)
                     for alpha, passed, payload, pyramid in candidates))

    def report(self, account, day):
        if not self.path.is_file():
            return None
        with self.db() as db:
            row = db.execute("""SELECT day,status,updated_at,next_check_at,reason,selected_alpha
                FROM daily_review WHERE account_id=? AND day=?""", (account, day)).fetchone()
            if row is None:
                return None
            counts = db.execute("""SELECT count(*),count(checked_at),
                count(CASE WHEN result='SUBMITTABLE' THEN 1 END)
                FROM candidate_review WHERE account_id=? AND day=?""", (account, day)).fetchone()
            reasons = dict(db.execute("""SELECT reason,count(*) FROM candidate_review
                WHERE account_id=? AND day=? AND checked_at IS NOT NULL GROUP BY reason""",
                (account, day)).fetchall())
        return dict(row, total=counts[0], checked=counts[1], eligible=counts[2], reasons=reasons)

    def update(self, account, day, status, now, *, reason="", due=None, alpha=None):
        with self.db(write=True) as db:
            db.execute("""UPDATE daily_review SET status=?,updated_at=?,reason=?,next_check_at=?,
                          selected_alpha=? WHERE account_id=? AND day=?""",
                       (status, now, reason, due, alpha, account, day))

    def candidates(self, account, day, *, eligible=False, limit):
        condition = "result = 'SUBMITTABLE'" if eligible else "checked_at IS NULL"
        with self.db() as db:
            return db.execute(f"""SELECT alpha_id,payload,require_pyramid FROM candidate_review
                WHERE account_id=? AND day=? AND {condition}
                ORDER BY passed_at IS NULL,passed_at,alpha_id LIMIT ?""",
                (account, day, limit)).fetchall()

    def checked(self, account, day, alpha, result, reason, now):
        with self.db(write=True) as db:
            db.execute("""UPDATE candidate_review SET result=?,reason=?,checked_at=?
                          WHERE account_id=? AND day=? AND alpha_id=?""",
                       (result, reason, now, account, day, alpha))

    def intent(self, account, day=None):
        with self.db() as db:
            if day is None:
                return db.execute("""SELECT * FROM submission_intent WHERE account_id=?
                    AND state IN ('INTENT','RECONCILE')""", (account,)).fetchone()
            return db.execute("SELECT * FROM submission_intent WHERE account_id=? AND day=?",
                              (account, day)).fetchone()

    def used(self, account, day):
        start, end = day_bounds(day)
        with self.db() as db:
            return db.execute("""SELECT alpha_id FROM submitted_alpha WHERE account_id=?
                AND submitted_at>=? AND submitted_at<? ORDER BY submitted_at LIMIT 1""",
                (account, start, end)).fetchone()

    def reserve(self, account, day, alpha, now):
        if day != policy_day(now):
            return False
        start, end = day_bounds(day)
        with self.db(write=True) as db:
            return bool(db.execute("""INSERT OR IGNORE INTO submission_intent
                (account_id,day,alpha_id,state,created_at,evidence)
                SELECT account_id,day,alpha_id,'INTENT',?,reason FROM candidate_review
                WHERE account_id=? AND day=? AND alpha_id=? AND result='SUBMITTABLE'
                  AND NOT EXISTS(SELECT 1 FROM submitted_alpha WHERE account_id=?
                      AND (alpha_id=? OR (submitted_at>=? AND submitted_at<?)))""",
                (now, account, day, alpha, account, alpha, start, end)).rowcount)

    def record_history(self, account, records, now):
        if records:
            with self.db(write=True) as db:
                db.executemany("""INSERT INTO submitted_alpha VALUES (?,?,?,?,'BRAIN_HISTORY')
                    ON CONFLICT(account_id,alpha_id) DO UPDATE SET
                    submitted_at=excluded.submitted_at,observed_at=excluded.observed_at""",
                               ((account, alpha, submitted, now) for alpha, submitted in records.items()))

    def finish_intent(self, intent, state, evidence, now, *, submitted=None, due=None):
        account, day, alpha = (intent[k] for k in ("account_id", "day", "alpha_id"))
        if state not in ("RECONCILE", "CONFIRMED", "REJECTED") or (state == "CONFIRMED") != (submitted is not None):
            raise ValueError("Invalid reconciliation outcome")
        with self.db(write=True) as db:
            changed = db.execute("""UPDATE submission_intent SET state=?,evidence=?,next_check_at=?
                WHERE account_id=? AND day=? AND alpha_id=? AND state IN ('INTENT','RECONCILE')""",
                (state, evidence, due, account, day, alpha)).rowcount
            if not changed:
                return
            if submitted is not None:
                db.execute("""INSERT INTO submitted_alpha VALUES (?,?,?,?,'AUTO')
                    ON CONFLICT(account_id,alpha_id) DO UPDATE SET
                    submitted_at=excluded.submitted_at,observed_at=excluded.observed_at,source='AUTO'""",
                    (account, alpha, submitted, now))
            status = "NEEDS_RECONCILIATION" if state == "RECONCILE" else state
            db.execute("""UPDATE daily_review SET status=?,updated_at=?,reason=?,selected_alpha=?,next_check_at=?
                          WHERE account_id=? AND day=?""",
                       (status, now, evidence, alpha, due, account, day))

    def projection(self, account):
        if not self.path.is_file():
            return {}
        view = {}
        with self.db() as db:
            for row in db.execute("""SELECT alpha_id,result,checked_at FROM candidate_review
                WHERE account_id=? AND checked_at IS NOT NULL ORDER BY day""", (account,)):
                state = "SUBMITTABLE" if row["result"] == "SUBMITTABLE" else "INELIGIBLE"
                view[row["alpha_id"]] = {"state": state, "checked_at": row["checked_at"]}
            for row in db.execute("""SELECT alpha_id,state FROM submission_intent
                WHERE account_id=? AND state<>'CONFIRMED' ORDER BY day""", (account,)):
                state = "RECONCILE" if row["state"] in OPEN else "REJECTED"
                view.setdefault(row["alpha_id"], {})["state"] = state
            for row in db.execute("""SELECT alpha_id,submitted_at,source FROM submitted_alpha
                WHERE account_id=?""", (account,)):
                view.setdefault(row["alpha_id"], {}).update(
                    state="CONFIRMED", submitted_at=row["submitted_at"], source=row["source"])
        return view
