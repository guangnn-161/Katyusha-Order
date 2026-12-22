"""Durable REGULAR simulation groups scoped to one verified BRAIN account."""

from __future__ import annotations

import json
import hashlib
import math
import re
import sqlite3
import time
from contextlib import closing, nullcontext
from datetime import datetime
from email.utils import parsedate_to_datetime

from wqb_sub.store import canonical_json

from .benchmark import digest
from .client import API, SessionGone, parse_pnl, simulation_receipt

SLOTS = 4
SUPER_SLOTS = 3
RESULT_WAIT = 600
LATE_POLL_INTERVAL = 30
TIMED_OUT = "TIMED_OUT_UNVERIFIED"
NATIVE_FAILED = "NATIVE_FAILED"
TERMINAL = {"COMPLETE", "COMPLETED", "DONE", "WARNING", "ERROR", "FAILED", "FAIL", "CANCELED", "CANCELLED"}
FAILED = {"ERROR", "FAILED", "FAIL", "CANCELED", "CANCELLED"}
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]+")
ACTIVE = {"sending", "polling", "reconcile"}
DEFAULT_TEST_PERIOD = "P0Y0M0D"
RESEARCH_CANDIDATES = "research-candidates"
MUTATIONS = "mutations"
EXTRA_CONTROL = "extra_control"
PRUNING = "pruning"
PRUNING_LIMIT = 4
ROUND_STAGES = ("terms", "candidates", RESEARCH_CANDIDATES, MUTATIONS, PRUNING, EXTRA_CONTROL)
SUPER_STAGES = ("super_preflight", "super_baseline", "super_combo", "super_m1_train")
ROUND_STAGE_PARAMS = ",".join("?" for _ in ROUND_STAGES)
OPERATOR_CALL = re.compile(r"\b([A-Za-z_]\w*)\(")


_SECRET_KV_RE = re.compile(
    r"(?i)\b(authorization|bearer|cookie|set-cookie|password|passwd|secret|token|api_key|apikey)\b\s*[:=]?\s*([^\s,;\"']+)"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]+")


def _redact_error_message(text, *, max_len=500):
    if text is None:
        return ""
    cleaned = _BEARER_RE.sub("Bearer [REDACTED]", str(text))
    cleaned = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[: max(0, max_len - 3)] + "..." if len(cleaned) > max_len else cleaned


def _extract_native_error(body):
    if not isinstance(body, dict):
        return "", ""
    err = body.get("error")
    err_dict = err if isinstance(err, dict) else {}
    code = str(
        body.get("code")
        or err_dict.get("code")
        or body.get("status")
        or ""
    ).strip()
    raw_msg = (
        err_dict.get("message")
        or body.get("message")
        or (err if isinstance(err, str) else "")
        or body.get("detail")
        or body.get("reason")
        or ""
    )
    return code, _redact_error_message(raw_msg)


def _is_super_payload(payload):
    return isinstance(payload, dict) and payload.get("type") == "SUPER"


def _group_is_super(payloads_or_json):
    items = json.loads(payloads_or_json) if isinstance(payloads_or_json, str) else payloads_or_json
    return isinstance(items, list) and any(_is_super_payload(item) for item in items)


def _super_account_slots(db, *, deadlines):
    if deadlines:
        rows = db.execute(
            "SELECT g.payloads FROM groups g LEFT JOIN simulation_deadlines d ON d.group_id=g.id "
            "WHERE g.status IN ('sending','polling','reconcile') AND d.remote_state IS NULL"
        )
    else:
        rows = db.execute("SELECT payloads FROM groups WHERE status IN ('sending','polling','reconcile')")
    return sum(1 for (raw_payloads,) in rows if _group_is_super(raw_payloads))


def stage_name(phase):
    stage = phase.rsplit(":", 1)[-1]
    return "candidates" if stage == RESEARCH_CANDIDATES else stage


class SimulationPaused(RuntimeError):
    """The persisted phase can be resumed from the notebook."""

    def __init__(self, message, *, reason="NEEDS_RECONCILIATION", retry_at=0):
        super().__init__(message)
        self.reason, self.retry_at = reason, retry_at


def account_path(root, account):
    return root / f"simulation_{digest(account)[:16]}.sqlite"


def _permits_separate_region(marker, region):
    if not region or not re.fullmatch(r"[0-9a-f]{64}", marker.stem) or marker.is_symlink():
        return False
    review = marker.with_suffix(".region-review.json")
    if review.is_symlink():
        return False
    try:
        data = json.loads(review.read_text(encoding="utf-8"))
        original = marker.stat()
        return (isinstance(data, dict) and data.get("outcome") == "unverified"
                and data.get("fingerprint") == marker.stem
                and original.st_size == 0 and data.get("marker_mtime_ns") == original.st_mtime_ns
                and isinstance(data.get("original_region"), str)
                and re.fullmatch(r"[A-Z]{2,6}", data["original_region"]) is not None
                and data["original_region"] != region and data.get("allowed_region") == region)
    except (OSError, ValueError):
        return False


def katyusha_pending(root, account, *, separate_region=None):
    """Unreviewed markers and same-market work continue to block dispatch."""
    key = hashlib.sha256(account.encode()).hexdigest()[:16]
    return any(not _permits_separate_region(marker, separate_region)
               for marker in (root / f"katyusha_native_{key}").glob("*.pending"))


def reserved_slots(root, account, *, display_only=False):
    path = account_path(root, account)
    if not path.exists():
        return 0
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        if display_only:
            # A new queue file can be visible before its first schema transaction.
            # Never use this fallback to grant slots to another issuer.
            db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='groups'").fetchone():
                return 0
        return _account_slots(db, deadlines=_has_deadlines(db))


def _has_deadlines(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='simulation_deadlines'").fetchone()


def unresolved(root, account, *, resuming=None, allow_detached=False):
    path = account_path(root, account)
    if not path.is_file():
        return False
    query = "SELECT 1 FROM groups WHERE status IN ('sending','polling','reconcile')"
    args = ()
    with closing(sqlite3.connect(path)) as db:
        if resuming is not None:
            profile, round_id = resuming
            query += f" AND NOT (status='polling' AND receipt IS NOT NULL AND profile=? AND phase IN ({ROUND_STAGE_PARAMS}))"
            args = (profile, *(f"{round_id}:{stage}" for stage in ROUND_STAGES))
        if allow_detached and _has_deadlines(db):
            query += " AND NOT EXISTS (SELECT 1 FROM simulation_deadlines d WHERE d.group_id=groups.id" \
                     " AND d.cutoff_at IS NOT NULL AND groups.receipt IS NOT NULL)"
            if resuming is not None:
                query += f" AND NOT (receipt IS NOT NULL AND profile=? AND phase IN ({ROUND_STAGE_PARAMS}) AND EXISTS " \
                         "(SELECT 1 FROM simulation_deadlines d WHERE d.group_id=groups.id AND d.due_at<=?))"
                args += (profile, *(f"{round_id}:{stage}" for stage in ROUND_STAGES), time.time())
        return db.execute(query + " LIMIT 1", args).fetchone() is not None


# A normal receipt can be read after a stop. A reconciliation stays reserved until
# its actual outcome is established. A cut-off receipt can still release a remote slot.
POLLABLE_RECEIPT = (
    "g.receipt IS NOT NULL AND g.status IN ('polling','reconcile') AND "
    "((g.status='polling' AND d.cutoff_at IS NULL) OR (d.cutoff_at IS NOT NULL AND d.remote_state IS NULL))"
)


def due_receipt_rounds(root, account, now, *, include_future=False):
    path = account_path(root, account)
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not _has_deadlines(db):
            return {}
        rows = db.execute(
            "SELECT g.id,g.phase FROM groups g JOIN simulation_deadlines d ON d.group_id=g.id "
            f"WHERE {POLLABLE_RECEIPT} AND (? OR (g.due<=? AND (SELECT due FROM throttle WHERE singleton=1)<=?))",
            (int(include_future), now, now),
        )
        return {key: phase.partition(":")[0] for key, phase in rows}


def _group_counts(db, group):
    key = group["id"]
    size = len(json.loads(group["payloads"]))
    if group["cutoff_at"] is not None:
        verified, failed, timeout = db.execute(
            "SELECT count(CASE WHEN state='VERIFIED' THEN 1 END), count(CASE WHEN state=? THEN 1 END), "
            "count(CASE WHEN state=? THEN 1 END) FROM simulation_outcomes WHERE group_id=?",
            (NATIVE_FAILED, TIMED_OUT, key),
        ).fetchone()
        late = db.execute(
            "SELECT count(*) FROM (SELECT c.fingerprint FROM simulation_late_children c "
            "JOIN simulation_outcomes o ON c.group_id=o.group_id AND c.fingerprint=o.fingerprint "
            "WHERE c.group_id=? AND o.state=? AND (c.result IS NOT NULL OR c.failed!=0) "
            "GROUP BY c.fingerprint HAVING count(*)=1)", (key, TIMED_OUT),
        ).fetchone()[0]
        return {"completed": size, "verified": verified, "native_failed": failed, "timed_out": timeout, "late": late}
    verified, failed = db.execute(
        "SELECT count(CASE WHEN result IS NOT NULL THEN 1 END), count(CASE WHEN failed!=0 THEN 1 END) "
        "FROM (SELECT result,failed FROM children WHERE group_id=? AND (result IS NOT NULL OR failed!=0) "
        "GROUP BY coalesce(fingerprint, native_id) HAVING count(*)=1)", (key,),
    ).fetchone()
    return {
        "completed": size if group["status"] == "complete" else verified + failed,
        "verified": verified,
        "native_failed": failed,
        "timed_out": 0,
        "late": 0,
    }


def _account_slots(db, *, deadlines):
    if deadlines:
        return db.execute("SELECT count(*) FROM groups g LEFT JOIN simulation_deadlines d ON d.group_id=g.id "
                          "WHERE g.status IN ('sending','polling','reconcile') AND d.remote_state IS NULL").fetchone()[0]
    return db.execute("SELECT count(*) FROM groups WHERE status IN ('sending','polling','reconcile')").fetchone()[0]


def _pnl_counts(db, profile, phase):
    counts = dict(db.execute("SELECT state,count(*) FROM term_pnl_reads WHERE profile=? AND phase=? GROUP BY state",
                             (profile, phase)))
    return {"pnl_pending": counts.get("PENDING", 0), "pnl_timed_out": counts.get("PNL_TIMED_OUT", 0)}


def queue_result_labels(queue):
    phases = queue.get("per_phase") or {"current": queue}
    labels = (("timed_out", "Mô phỏng quá 10 phút"), ("native_failed", "Lỗi BRAIN đã xác minh"),
              ("late", "Đối soát muộn"), ("replay_blocked", "Payload đã giữ để đối soát"),
              ("pnl_pending", "Đang chờ PnL"), ("pnl_timed_out", "PnL quá 10 phút"))
    return [f"{label} {total}" for key, label in labels
            if (total := sum(counts.get(key, 0) for counts in phases.values()))]


def round_simulation_progress(root, account, round_id):
    """Read phase counts and current queue counters from one SQLite snapshot."""
    path = account_path(root, account)
    if not path.is_file():
        return {}, {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"groups", "phases", "children", "throttle"} <= tables:
            return {}, {}
        plans = db.execute(f"SELECT * FROM phases WHERE phase IN ({ROUND_STAGE_PARAMS}) ORDER BY rowid",
                           tuple(f"{round_id}:{stage}" for stage in ROUND_STAGES)).fetchall()
        throttle = db.execute("SELECT due,remaining FROM throttle WHERE singleton=1").fetchone()
        deadlines = _has_deadlines(db)
        held = _account_slots(db, deadlines=deadlines)
        progress = {}
        queue = {}
        per_phase = {}
        for plan in plans:
            total = len(json.loads(plan["manifest"])[1])
            reused = len(json.loads(plan["reused"]))
            cutoff = "d.cutoff_at" if deadlines else "NULL AS cutoff_at"
            join = "LEFT JOIN simulation_deadlines d ON d.group_id=g.id" if deadlines else ""
            params = (plan["profile"], plan["phase"])
            groups = db.execute(f"SELECT g.*, {cutoff} FROM groups g {join} WHERE g.profile=? AND g.phase=?",
                                params).fetchall()
            skipped = db.execute("SELECT count(*) FROM simulation_skips WHERE profile=? AND phase=?",
                                 params).fetchone()[0] if deadlines else 0
            snapshots = [_group_counts(db, group) for group in groups]
            sizes = [(group, len(json.loads(group["payloads"]))) for group in groups]
            completed = sum(c["completed"] for c in snapshots) + skipped
            stage = stage_name(plan["phase"])
            progress[stage] = (min(completed + reused, total), total)
            queue = {
                "selected": total,
                "accepted": sum(size for group, size in sizes if group["accepted"] is not None),
                "completed": completed,
                "verified": sum(c["verified"] for c in snapshots),
                "native_failed": sum(c["native_failed"] for c in snapshots),
                "timed_out": sum(c["timed_out"] for c in snapshots),
                "late": sum(c["late"] for c in snapshots),
                "replay_blocked": skipped,
                "reserved": sum(size for group, size in sizes if group["accepted"] is None and
                                group["status"] in ("sending", "reconcile")),
                "active": held,
                "queued": sum(group["status"] == "queued" for group, _ in sizes),
                "reconcile": sum(group["status"] == "reconcile" and group["cutoff_at"] is None for group, _ in sizes),
                "reused": reused,
                "quota": throttle["remaining"],
                "retry_at": throttle["due"],
            }
            if stage == "terms" and deadlines:
                queue.update(_pnl_counts(db, *params))
            per_phase[stage] = queue
        if queue:
            queue = {**queue, "per_phase": per_phase}
        return progress, queue


def _candidate_evidence(db, group, payloads, account, receipt):
    if group["cutoff_at"] is None:
        source = db.execute("SELECT fingerprint,result FROM children WHERE group_id=? AND result IS NOT NULL",
                            (group["id"],))
    else:
        source = db.execute("SELECT fingerprint,result FROM simulation_outcomes WHERE group_id=? AND state='VERIFIED'",
                            (group["id"],))
    return [
        {"alpha_id": result["id"], "payload_key": key, "expr": payloads[key]["regular"], "receipt": receipt,
         "decay": payloads[key]["settings"].get("decay", 0)}
        for key, body in source
        if key in payloads and (result := json.loads(body)).get("id")
        and payload_matches(payloads[key], result, account, result["id"])
    ]


def round_campaign_evidence(root, account, profile, worker_ids):
    """Read one account/profile and only the specified campaign phases."""
    result = {worker_id: {"accepted": 0, "reused": 0, "pending": 0, "queued": 0, "timed_out": 0,
                          "late": 0, "reconcile": 0, "resumed_receipts": 0,
                          "held": 0, "reserved": 0, "receipts": set(), "alphas": []} for worker_id in worker_ids}
    path = account_path(root, account)
    if not result or not path.is_file():
        return result
    phases = [f"{worker_id}:{stage}" for worker_id in result for stage in ROUND_STAGES]
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"phases", "groups", "children"} <= tables:
            return result
        deadlines = "simulation_deadlines" in tables
        cutoff = "d.cutoff_at" if deadlines else "NULL AS cutoff_at"
        join = "LEFT JOIN simulation_deadlines d ON d.group_id=g.id" if deadlines else ""
        remote = "d.remote_state" if deadlines else "NULL AS remote_state"
        recovered = "e.group_id IS NOT NULL" if "simulation_recoveries" in tables else "0"
        recovery_join = ("LEFT JOIN simulation_recoveries e ON e.group_id=g.id"
                         if "simulation_recoveries" in tables else "")
        for start in range(0, len(phases), 450):
            batch = phases[start:start + 450]
            marks = ",".join("?" for _ in batch)
            params = (profile, *batch)
            for plan in db.execute(f"SELECT phase,manifest,reused FROM phases WHERE profile=? AND phase IN ({marks})",
                                   params):
                round_id, stage = plan["phase"].rsplit(":", 1)
                item = result[round_id]
                reused = json.loads(plan["reused"])
                item["reused"] += len(reused)
                if stage != "terms" and reused:
                    payloads = {digest(p): p for p in json.loads(plan["manifest"])[1]}
                    for key, alpha in reused.items():
                        if (key in payloads and alpha.get("id")
                                and payload_matches(payloads[key], alpha, account, alpha["id"])):
                            item["alphas"].append({"alpha_id": alpha["id"], "payload_key": key,
                                                   "expr": payloads[key]["regular"], "receipt": None,
                                                   "decay": payloads[key]["settings"].get("decay", 0)})
            for group in db.execute(
                f"SELECT g.*, {cutoff}, {remote}, {recovered} AS recovered FROM groups g {join} {recovery_join} "
                f"WHERE g.profile=? AND g.phase IN ({marks})", params,
            ):
                round_id, stage = group["phase"].rsplit(":", 1)
                item = result[round_id]
                payloads = {digest(p): p for p in json.loads(group["payloads"])}
                counts = _group_counts(db, group)
                size = len(payloads)
                if group["status"] in ACTIVE and group["remote_state"] is None:
                    item["held"] += 1
                    if group["accepted"] is None:
                        item["reserved"] += size
                receipt = None
                if group["accepted"] is not None and group["receipt"]:
                    item["accepted"] += size
                    try:
                        receipt = simulation_receipt(group["receipt"])
                    except ValueError:
                        pass
                    if receipt:
                        item["receipts"].add(receipt)
                    if stage != "terms":
                        item["alphas"].extend(_candidate_evidence(db, group, payloads, account, receipt))
                pending_key = "queued" if group["status"] == "queued" else "pending"
                item[pending_key] += max(0, size - counts["completed"])
                item["timed_out"] += counts["timed_out"]
                item["late"] += counts["late"]
                if group["status"] == "reconcile" and group["cutoff_at"] is None:
                    item["reconcile"] += 1
                item["resumed_receipts"] += group["recovered"]
    return result


def delay_header(value, now, default=0):
    if not value:
        return default
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            seconds = parsedate_to_datetime(value).timestamp() - now
        except (AttributeError, TypeError, ValueError, OverflowError, OSError):
            return default
    return max(0, seconds) if math.isfinite(seconds) else default


def _settings_match(payload, settings):
    return all(
        (key == "testPeriod" and key not in settings and value == DEFAULT_TEST_PERIOD)
        or (key in settings and canonical_json(settings[key]) == canonical_json(value))
        for key, value in payload["settings"].items()
    )


def super_payload_matches(payload, alpha, owner, alpha_id):
    return payload_matches(payload, alpha, owner, alpha_id, allow_super=True)


def payload_matches(payload, alpha, owner, alpha_id, *, allow_super=False):
    if (not isinstance(payload, dict) or not isinstance(alpha, dict)
            or alpha.get("id") != alpha_id or alpha.get("author") != owner
            or not isinstance(alpha.get("settings"), dict)
            or not isinstance(payload.get("settings"), dict)):
        return False
    settings = alpha["settings"]
    alpha_type = alpha.get("type")
    if alpha_type == "REGULAR":
        if not isinstance(alpha.get("regular"), dict) or not isinstance(payload.get("regular"), str):
            return False
        code = alpha["regular"].get("code")
        return (
            isinstance(code, str)
            and code.strip() == payload["regular"].strip()
            and _settings_match(payload, settings)
        )
    if allow_super and alpha_type == "SUPER" and payload.get("type") == "SUPER":
        if settings.get("componentActivation") != "IS":
            return False
        sel_obj = alpha.get("selection")
        cmb_obj = alpha.get("combo")
        if (not isinstance(sel_obj, dict) or not isinstance(cmb_obj, dict)
                or not isinstance(payload.get("selection"), str)
                or not isinstance(payload.get("combo"), str)):
            return False
        sel_code = sel_obj.get("code")
        cmb_code = cmb_obj.get("code")
        return (
            isinstance(sel_code, str) and sel_code.strip() == payload["selection"].strip()
            and isinstance(cmb_code, str) and cmb_code.strip() == payload["combo"].strip()
            and _settings_match(payload, settings)
        )
    return False


class SimulationQueue:
    def __init__(self, root, client, profile, *, slots=SLOTS, reuse=False, clock=time.time, sleep=time.sleep,
                 permit=nullcontext, run_rounds=(), alpha_limit=None, phase_limits=None, result_wait=None):
        if type(slots) is not int or not 1 <= slots <= SLOTS or not client.account:
            raise ValueError("Require a verified account and 1–4 simulation slots.")
        if result_wait is not None and (isinstance(result_wait, bool) or not isinstance(result_wait, (int, float)) or not math.isfinite(result_wait) or result_wait <= 0):
            raise ValueError("result_wait must be a finite positive number of seconds.")
        self.root = root
        self.client, self.profile, self.slots, self.reuse = client, profile, slots, reuse
        self.clock, self.sleep = clock, sleep
        self.permit, self.run_rounds, self.alpha_limit = permit, run_rounds, alpha_limit
        self.phase_limits = phase_limits if phase_limits is not None else {}
        self.result_wait = float(RESULT_WAIT if result_wait is None else result_wait)
        self.db = sqlite3.connect(account_path(root, client.account))
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.executescript("""
                BEGIN;
                CREATE TABLE IF NOT EXISTS groups (
                    id TEXT PRIMARY KEY, profile TEXT NOT NULL, phase TEXT NOT NULL,
                    payloads TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
                    receipt TEXT UNIQUE, due REAL NOT NULL DEFAULT 0, note TEXT,
                    created REAL NOT NULL, accepted REAL, finished REAL, posts INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS phase_groups ON groups(profile, phase);
                CREATE INDEX IF NOT EXISTS due_active_receipts ON groups(due)
                    WHERE receipt IS NOT NULL AND status IN ('polling','reconcile');
                CREATE TABLE IF NOT EXISTS phases (
                    profile TEXT NOT NULL, phase TEXT NOT NULL, manifest TEXT NOT NULL,
                    reused TEXT NOT NULL, PRIMARY KEY(profile,phase)
                );
                CREATE TABLE IF NOT EXISTS children (
                    group_id TEXT NOT NULL, native_id TEXT NOT NULL, alpha_id TEXT, fingerprint TEXT,
                    result TEXT, failed INTEGER NOT NULL DEFAULT 0, observed REAL,
                    PRIMARY KEY(group_id, native_id)
                );
                CREATE INDEX IF NOT EXISTS child_fingerprint ON children(fingerprint);
                CREATE TABLE IF NOT EXISTS simulation_preflight (
                    profile TEXT NOT NULL, phase TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    result TEXT NOT NULL, PRIMARY KEY(profile, phase, fingerprint)
                );
                CREATE TABLE IF NOT EXISTS throttle (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), due REAL NOT NULL DEFAULT 0,
                    remaining TEXT
                );
                INSERT OR IGNORE INTO throttle(singleton) VALUES(1);
                COMMIT;
            """)
            if "posts" not in {r[1] for r in self.db.execute("PRAGMA table_info(groups)")}:
                self.db.execute("ALTER TABLE groups ADD COLUMN posts INTEGER NOT NULL DEFAULT 0")
            child_cols = {r[1] for r in self.db.execute("PRAGMA table_info(children)")}
            if "observed" not in child_cols:
                self.db.execute("ALTER TABLE children ADD COLUMN observed REAL")
            if "error_code" not in child_cols:
                self.db.execute("ALTER TABLE children ADD COLUMN error_code TEXT")
            if "error_message" not in child_cols:
                self.db.execute("ALTER TABLE children ADD COLUMN error_message TEXT")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS simulation_deadlines (
                    group_id TEXT PRIMARY KEY, due_at REAL NOT NULL, cutoff_at REAL,
                    remote_state TEXT, remote_observed REAL
                );
                CREATE INDEX IF NOT EXISTS simulation_due ON simulation_deadlines(cutoff_at,due_at);
                CREATE TABLE IF NOT EXISTS simulation_recoveries (
                    group_id TEXT PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS simulation_outcomes (
                    group_id TEXT NOT NULL, fingerprint TEXT NOT NULL, state TEXT NOT NULL,
                    native_id TEXT, observed REAL, result TEXT,
                    PRIMARY KEY(group_id, fingerprint)
                );
                CREATE INDEX IF NOT EXISTS simulation_outcome_fingerprint
                    ON simulation_outcomes(fingerprint, state);
                CREATE TABLE IF NOT EXISTS simulation_late_children (
                    group_id TEXT NOT NULL, native_id TEXT NOT NULL, alpha_id TEXT, fingerprint TEXT,
                    result TEXT, failed INTEGER NOT NULL DEFAULT 0, observed REAL,
                    PRIMARY KEY(group_id, native_id)
                );
                CREATE TABLE IF NOT EXISTS simulation_skips (
                    profile TEXT NOT NULL, phase TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    group_id TEXT NOT NULL, PRIMARY KEY(profile, phase, fingerprint)
                );
                CREATE TABLE IF NOT EXISTS term_pnl_reads (
                    profile TEXT NOT NULL, phase TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    alpha_id TEXT NOT NULL, started REAL NOT NULL, due REAL NOT NULL, state TEXT NOT NULL,
                    PRIMARY KEY(profile, phase, fingerprint)
                );
            """)
            dl_cols = {r[1] for r in self.db.execute("PRAGMA table_info(simulation_deadlines)")}
            if "missing_404_count" not in dl_cols:
                self.db.execute("ALTER TABLE simulation_deadlines ADD COLUMN missing_404_count INTEGER NOT NULL DEFAULT 0")
            if "last_404_at" not in dl_cols:
                self.db.execute("ALTER TABLE simulation_deadlines ADD COLUMN last_404_at REAL")
            if "last_404_receipt" not in dl_cols:
                self.db.execute("ALTER TABLE simulation_deadlines ADD COLUMN last_404_receipt TEXT")
            if "slow_poll_count" not in dl_cols:
                self.db.execute("ALTER TABLE simulation_deadlines ADD COLUMN slow_poll_count INTEGER NOT NULL DEFAULT 0")
            if "local_released_at" not in dl_cols:
                self.db.execute("ALTER TABLE simulation_deadlines ADD COLUMN local_released_at REAL")
            if "local_release_reason" not in dl_cols:
                self.db.execute("ALTER TABLE simulation_deadlines ADD COLUMN local_release_reason TEXT")
            late_cols = {r[1] for r in self.db.execute("PRAGMA table_info(simulation_late_children)")}
            if "error_code" not in late_cols:
                self.db.execute("ALTER TABLE simulation_late_children ADD COLUMN error_code TEXT")
            if "error_message" not in late_cols:
                self.db.execute("ALTER TABLE simulation_late_children ADD COLUMN error_message TEXT")
            self.db.execute("INSERT OR IGNORE INTO simulation_deadlines(group_id,due_at) "
                            "SELECT id,accepted+? FROM groups WHERE receipt IS NOT NULL AND accepted IS NOT NULL "
                            "AND status IN ('polling','reconcile')", (self.result_wait,))
            self.db.execute("UPDATE groups SET status='reconcile', note='interrupted POST' WHERE status='sending'")

    def close(self):
        self.db.close()

    def _groups(self, phase):
        return self._group_rows("g.phase=? AND g.profile=?", (phase, self.profile))

    def _group_rows(self, condition, params=()):
        return list(self.db.execute(
            "SELECT g.*, d.due_at, d.cutoff_at, d.remote_state, "
            "coalesce(d.missing_404_count, 0) AS missing_404_count, "
            "coalesce(d.slow_poll_count, 0) AS slow_poll_count, "
            "d.local_released_at, d.local_release_reason FROM groups g "
            "LEFT JOIN simulation_deadlines d ON d.group_id=g.id WHERE " + condition + " ORDER BY g.rowid", params,
        ))

    def _children(self, group, *, late=False):
        table = "simulation_late_children" if late else "children"
        return {row["native_id"]: row for row in self.db.execute(
            f"SELECT * FROM {table} WHERE group_id=?", (group,)
        )}

    def replay_source(self, fingerprint):
        row = self.db.execute("SELECT group_id FROM simulation_outcomes "
                              "WHERE fingerprint=? AND state=? ORDER BY rowid LIMIT 1",
                              (fingerprint, TIMED_OUT)).fetchone()
        return row[0] if row else None

    def _skipped(self, phase):
        return {row["fingerprint"]: row["group_id"] for row in self.db.execute(
            "SELECT fingerprint,group_id FROM simulation_skips WHERE profile=? AND phase=?", (self.profile, phase),
        )}

    def _validate(self, payloads, size):
        if type(size) is not int or not 1 <= size <= 10:
            raise ValueError("Simulation batch size must be between 1 and 10.")
        if payloads and any(_is_super_payload(p) for p in payloads):
            if size != 1:
                raise ValueError("SUPER simulation requires single batch size == 1.")
            if not all(
                isinstance(p, dict) and p.get("type") == "SUPER"
                and isinstance(p.get("selection"), str) and p["selection"].strip()
                and isinstance(p.get("combo"), str) and p["combo"].strip()
                and isinstance(p.get("settings"), dict)
                and p["settings"].get("componentActivation") == "IS"
                and type(p["settings"].get("delay")) is int and p["settings"]["delay"] in (0, 1)
                and isinstance(p["settings"].get("region"), str) and p["settings"]["region"].strip()
                and type(p["settings"].get("selectionLimit")) is int and p["settings"]["selectionLimit"] >= 10
                for p in payloads
            ):
                raise ValueError("Require valid IS SUPER payloads with selection, combo, region, delay and selectionLimit >= 10.")
        elif not all(isinstance(p, dict) and p.get("type") == "REGULAR" and isinstance(p.get("regular"), str)
                     and p["regular"].strip() and isinstance(p.get("settings"), dict)
                     and type(p["settings"].get("delay")) is int and isinstance(p["settings"].get("region"), str)
                     for p in payloads):
            raise ValueError("Require REGULAR payloads with region and delay.")
        if len({(p["settings"]["region"], p["settings"]["delay"]) for p in payloads}) > 1:
            raise ValueError("A simulation phase must share region and delay.")
        if len({digest(p) for p in payloads}) != len(payloads):
            raise ValueError("Duplicate simulation payload in phase.")

    def _verified_reuse(self, payloads, reused):
        """Original queue keys are immutable. Revalidate evidence before any reuse."""
        if not getattr(self.client, "katyusha_regular", False):
            return reused
        expected = {digest(p): p for p in payloads}
        for key, result in reused.items():
            payload = expected.get(key)
            if (not payload or payload.get("type") != "REGULAR" or not isinstance(result, dict)
                    or not result.get("id")
                    or not payload_matches(payload, result, self.client.account, result["id"])
                    or payload["settings"].get("language", "FASTEXPR") != "FASTEXPR"
                    or result["settings"].get("language", "FASTEXPR") != "FASTEXPR"):
                raise SimulationPaused("Cached Regular identity mismatch. Reconcile before continuing.")
        return reused

    def _prepare_plan(self, phase, payloads, size):
        self._validate(payloads, size)
        if _group_is_super(payloads) and (":" not in phase or phase.rpartition(":")[2] not in SUPER_STAGES):
            raise ValueError("SUPER phase must use <campaign_id>:super_* outside ROUND_STAGES.")
        manifest = canonical_json([size, payloads])
        existing = self.db.execute("SELECT * FROM phases WHERE profile=? AND phase=?", (self.profile, phase)).fetchone()
        if existing:
            if existing["manifest"] != manifest:
                raise ValueError("Simulation manifest changed after it was queued.")
            return manifest, self._verified_reuse(payloads, json.loads(existing["reused"])), {}, [], [], None
        reused, skipped = {}, {}
        previous = [(g["id"], g["payloads"]) for g in self._groups(phase)]
        if not previous:
            for payload in payloads:
                fp = digest(payload)
                if source := self.replay_source(fp):
                    skipped[fp] = source
                    continue
                if not self.reuse:
                    continue
                cached = self.db.execute(
                    "SELECT c.result, c.alpha_id, g.payloads FROM children c JOIN groups g ON c.group_id=g.id "
                    "WHERE c.fingerprint=? AND c.result IS NOT NULL AND g.status='complete' "
                    "ORDER BY c.observed DESC LIMIT 1", (fp,),
                ).fetchone()
                if cached:
                    alpha = json.loads(cached["result"])
                    if getattr(self.client, "katyusha_regular", False) and (
                            not isinstance(alpha, dict) or alpha.get("id") != cached["alpha_id"]
                            or not any(canonical_json(p) == canonical_json(payload)
                                       for p in json.loads(cached["payloads"]))):
                        raise SimulationPaused("Cached Regular payload mismatch.")
                    reused[fp] = alpha
        self._verified_reuse(payloads, reused)
        planned = [p for p in payloads if digest(p) not in reused and digest(p) not in skipped]
        preflight = {}
        callback = getattr(self.client, "quality_preflight", None)
        if callback and planned and not previous and not _group_is_super(planned):
            preflight = callback(phase, self.profile, planned)
            planned = [p for p in planned if preflight.get(digest(p), {}).get("status")
                       not in {"REJECT", "QUARANTINED"}]
        return manifest, reused, skipped, previous, planned, preflight

    def plan(self, phase, payloads, size, *, prepared=None):
        manifest, reused, skipped, previous, planned, preflight = (
            self._prepare_plan(phase, payloads, size) if prepared is None else prepared
        )
        if preflight is None:
            return reused
        batches = [planned[i:i + size] for i in range(0, len(planned), size)]
        plans = [(digest([self.profile, phase, batch]), canonical_json(batch)) for batch in batches]
        if previous and previous != plans:
            raise ValueError("Simulation manifest changed after it was queued.")
        with self.db:
            self.db.execute("INSERT INTO phases VALUES(?,?,?,?)",
                            (self.profile, phase, manifest, canonical_json(reused)))
            self.db.executemany("INSERT INTO simulation_skips VALUES(?,?,?,?)",
                                [(self.profile, phase, fp, group) for fp, group in skipped.items()])
            self.db.executemany("INSERT INTO simulation_preflight VALUES(?,?,?,?)",
                                [(self.profile, phase, fp, canonical_json(row)) for fp, row in preflight.items()])
            if not previous:
                self.db.executemany(
                    "INSERT INTO groups(id,profile,phase,payloads,created) VALUES(?,?,?,?,?)",
                    [(key, self.profile, phase, payload, self.clock()) for key, payload in plans],
                )
        return reused

    def _throttle(self, headers, *, rejected=False, poll_hint=False):
        now = self.clock()
        delay = 0 if poll_hint else delay_header(headers.get("Retry-After"), now, 5 if rejected else 0)
        remaining = headers.get("X-Ratelimit-Remaining")
        if remaining == "0":
            delay = max(delay, delay_header(headers.get("X-Ratelimit-Reset"), now, 60))
        with self.db:
            self.db.execute(
                "UPDATE throttle SET due=max(due, ?), remaining=coalesce(?,remaining) WHERE singleton=1",
                (now + delay, remaining),
            )

    def _post(self, group):
        key = group["id"]
        payloads = json.loads(group["payloads"])
        is_super = _group_is_super(payloads)
        separate_region = None
        if getattr(self.client, "katyusha_regular", False) and payloads:
            regions = {p.get("settings", {}).get("region") if p.get("type") == "REGULAR" else None
                       for p in payloads}
            if len(regions) == 1:
                separate_region = regions.pop()
        with self.permit(), self.db:
            if katyusha_pending(self.root, self.client.account, separate_region=separate_region):
                raise SimulationPaused("Katyusha còn nhóm chưa đối soát.", reason="ACCOUNT_BUSY")
            self.db.execute("BEGIN IMMEDIATE")
            current = self.db.execute("SELECT status,posts,payloads FROM groups WHERE id=?", (key,)).fetchone()
            if (current["status"] != "queued" or self._slots_held() >= self.slots
                    or (is_super and self._super_slots_held() >= SUPER_SLOTS)):
                return False
            if current["payloads"] != group["payloads"]:
                raise SimulationPaused("Simulation group changed before reservation.")
            if self._other_active(group["phase"]):
                raise SimulationPaused("Tài khoản có nhóm đang xử lý ở lượt khác. Mở đúng cấu hình để tiếp tục.")
            round_id, _, _ = group["phase"].partition(":")
            stage = stage_name(group["phase"])
            size = len(payloads)
            if getattr(self.client, "katyusha_regular", False):
                limit = self.db.execute("SELECT remaining FROM throttle WHERE singleton=1").fetchone()
                if is_super or (limit and str(limit[0]).isdigit() and size > int(limit[0])):
                    raise SimulationPaused("Regular group outside available quota.", reason="BUDGET_EXHAUSTED")
            if any(self.replay_source(digest(payload)) for payload in payloads):
                raise SimulationPaused("Kế hoạch có payload quá hạn đã được giữ để đối soát.")
            if self.alpha_limit is not None or stage in self.phase_limits:
                reservations = [(row["phase"], len(json.loads(row["payloads"]))) for row in self.db.execute(
                    "SELECT payloads,phase FROM groups WHERE profile=? AND (accepted IS NOT NULL "
                    "OR status IN ('sending','reconcile'))", (self.profile,)
                )]
                total = sum(n for phase, n in reservations if phase.partition(":")[0] in self.run_rounds)
                if self.alpha_limit is not None and total + size > self.alpha_limit:
                    raise SimulationPaused("Đã hết ngân sách alpha của ca.", reason="BUDGET_EXHAUSTED")
                phase_total = sum(n for phase, n in reservations
                                  if phase.partition(":")[0] == round_id and stage_name(phase) == stage)
                if stage in self.phase_limits and phase_total + size > self.phase_limits[stage]:
                    raise SimulationPaused("Đã hết ngân sách alpha của pha.", reason="BUDGET_EXHAUSTED")
            self.db.execute("UPDATE groups SET status='sending',posts=posts+1 WHERE id=?", (key,))
        try:
            if hasattr(self.client, "post_reserved"):
                response = self.client.post_reserved(payloads, group_id=key, attempt=current["posts"] + 1,
                                                     payload_digest=digest(payloads))
            else:
                response = self.client.post_simulations(payloads)
            if response.status_code in (401, 403):
                raise SessionGone("Simulation access refused", status=response.status_code)
        except SessionGone as error:
            if error.status == 401:
                with self.db:
                    self.db.execute("UPDATE groups SET status='queued' WHERE id=?", (key,))
            else:
                self._reconcile(key, "POST access outcome could not be verified")
            raise
        except RuntimeError:
            self._reconcile(key, "POST outcome unknown")
            return True
        code = response.status_code
        if 200 <= code < 300:
            try:
                receipt = simulation_receipt(response.headers.get("Location"))
                accepted = self.clock()
                # A successful POST's Retry-After paces GET on this receipt.
                poll_at = accepted + delay_header(response.headers.get("Retry-After"), accepted)
                with self.db:
                    self.db.execute("UPDATE groups SET status='polling',receipt=?,accepted=?,due=? WHERE id=?",
                                    (receipt, accepted, poll_at, key))
                    self.db.execute("INSERT INTO simulation_deadlines(group_id,due_at) VALUES(?,?)",
                                    (key, accepted + self.result_wait))
            except (ValueError, sqlite3.IntegrityError):
                self._reconcile(key, "POST returned no usable unique receipt")
        elif code == 429:
            with self.db:
                self.db.execute("UPDATE groups SET status='queued' WHERE id=?", (key,))
        elif code in {400, 404, 405, 406, 413, 415, 422}:
            self._finish(key, f"BRAIN rejected the group (HTTP {code})")
        else:
            self._reconcile(key, f"POST outcome unknown (HTTP {code})")
        self._throttle(response.headers, rejected=code == 429, poll_hint=200 <= code < 300)
        return True

    def _reconcile(self, key, note):
        with self.db:
            self.db.execute("UPDATE groups SET status='reconcile',note=? WHERE id=?", (note, key))

    def _finish(self, key, note=None, *, finished=None):
        with self.db:
            self.db.execute("UPDATE groups SET status='complete',note=?,finished=? WHERE id=?",
                            (note, self.clock() if finished is None else finished, key))

    def attach_receipt(self, group, url):
        url = simulation_receipt(url)
        existing = self.db.execute("SELECT receipt,status FROM groups WHERE id=? AND profile=?",
                                   (group, self.profile)).fetchone()
        if existing and existing["receipt"]:
            if existing["receipt"] == url:
                return
            raise ValueError("This group already has a different verified receipt.")
        with self.db:
            changed = self.db.execute(
                "UPDATE groups SET receipt=?,status='polling',note=NULL,accepted=coalesce(accepted,?),due=0 "
                "WHERE id=? AND profile=? AND status='reconcile'",
                (url, self.clock(), group, self.profile),
            ).rowcount
            if not changed:
                raise ValueError("This profile has no matching group to reconcile.")
            self.db.execute("INSERT OR IGNORE INTO simulation_deadlines(group_id,due_at) "
                            "SELECT id,accepted+? FROM groups WHERE id=?", (RESULT_WAIT, group))

    def attach_alpha(self, group, alpha_id):
        """Recover one interrupted single simulation using a verified BRAIN result."""
        if not isinstance(alpha_id, str) or not IDENTIFIER.fullmatch(alpha_id):
            raise ValueError("Invalid Alpha ID for reconciliation.")

        pending = self.db.execute("SELECT * FROM groups WHERE id=? AND profile=?",
                                  (group, self.profile)).fetchone()
        child_key = "alpha:" + alpha_id
        if pending and pending["status"] == "complete" and child_key in self._children(group):
            return
        if not pending or pending["status"] != "reconcile" or pending["receipt"] or pending["posts"] < 1:
            raise ValueError("Alpha ID recovery requires an interrupted group without a receipt.")

        payloads = json.loads(pending["payloads"])
        if len(payloads) != 1:
            raise ValueError("Alpha ID recovery requires a single simulation.")
        payload = payloads[0]
        alpha = self.client.alpha_result(alpha_id)
        if not payload_matches(payload, alpha, self.client.account, alpha_id, allow_super=_is_super_payload(payload)):
            raise ValueError("BRAIN Alpha ID does not match the frozen payload and account.")
        try:
            created_at = datetime.fromisoformat(alpha["dateCreated"])
            if created_at.utcoffset() is None:
                raise ValueError("Missing timezone.")
            created = created_at.timestamp()
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            raise ValueError("BRAIN result has no verifiable creation time.") from None
        observed = self.clock()
        if not pending["created"] <= created <= observed:
            raise ValueError("BRAIN result was created outside this simulation group's lifetime.")

        with self.db:
            changed = self.db.execute(
                "UPDATE groups SET status='complete',note=?,accepted=coalesce(accepted,?),finished=? "
                "WHERE id=? AND profile=? AND status='reconcile' AND receipt IS NULL",
                ("Recovered from verified Alpha ID", created, observed, group, self.profile),
            ).rowcount
            if not changed:
                raise ValueError("The group's recovery state changed during verification.")
            if self.db.execute("SELECT 1 FROM children WHERE group_id=? OR alpha_id=? LIMIT 1",
                               (group, alpha_id)).fetchone():
                raise ValueError("BRAIN result is already linked or this group already has child evidence.")
            self.db.execute(
                "INSERT INTO children(group_id,native_id,alpha_id,fingerprint,result,observed) VALUES (?,?,?,?,?,?)",
                (group, child_key, alpha_id, digest(payload), canonical_json(alpha), observed),
            )

    def reject_field_drift(self, group, requested_field, returned_field):
        """Reject a verified, specific terminal field substitution without re-posting."""
        pending = self.db.execute(
            "SELECT * FROM groups WHERE id=? AND profile=? AND status='reconcile' "
            "AND note='Child result did not uniquely match the frozen payload' AND receipt IS NOT NULL",
            (group, self.profile),
        ).fetchone()
        if pending is None:
            return 0
        payloads = json.loads(pending["payloads"])
        known = self._children(group)
        ids = {row["alpha_id"] for row in known.values()}
        if len(payloads) != len(known) or len(ids) != len(known) or not all(
            isinstance(alpha_id, str) and IDENTIFIER.fullmatch(alpha_id) for alpha_id in ids
        ):
            return 0
        parent = self._read(simulation_receipt(pending["receipt"]), group, parent_receipt=True)
        if not parent or parent.get("status") != "COMPLETE" or not isinstance(parent.get("children"), list):
            return 0
        children = parent["children"]
        if len(children) != len(known) or not all(isinstance(i, str) for i in children) or set(children) != set(known):
            return 0

        substitution = re.compile(r"\b" + re.escape(requested_field) + r"\b")
        matched = set()
        rejected = []
        for native_id, row in known.items():
            alpha_id = row["alpha_id"]
            result = json.loads(row["result"]) if row["result"] is not None else self.client.alpha_result(alpha_id)
            exact = [index for index, payload in enumerate(payloads)
                     if payload_matches(payload, result, self.client.account, alpha_id)]
            if row["result"] is not None:
                if len(exact) != 1 or row["fingerprint"] != digest(payloads[exact[0]]) or row["failed"]:
                    return 0
                matches = exact
            else:
                if exact or row["fingerprint"] is not None or row["failed"]:
                    return 0
                matches = [index for index, payload in enumerate(payloads)
                           if substitution.search(payload["regular"]) and payload_matches(
                               {**payload, "regular": substitution.sub(returned_field, payload["regular"])},
                               result, self.client.account, alpha_id)]
                rejected.append(native_id)
            if len(matches) != 1 or matches[0] in matched:
                return 0
            matched.add(matches[0])
        if not rejected:
            return 0

        with self.db:
            changed = self.db.execute(
                "UPDATE groups SET status='complete',note=?,finished=? "
                "WHERE id=? AND status='reconcile' AND receipt=?",
                ((
                    f"BRAIN returned a different field for {len(rejected)} results: "
                    f"{requested_field} -> {returned_field}. Excluded from term analysis."
                ),
                 self.clock(), group, pending["receipt"]),
            ).rowcount
            if changed != 1:
                raise ValueError("Simulation group changed during reconciliation.")
            changed = self.db.executemany(
                "UPDATE children SET failed=1 WHERE group_id=? AND native_id=? AND result IS NULL AND failed=0",
                [(group, native_id) for native_id in rejected],
            ).rowcount
            if changed != len(rejected):
                raise ValueError("Child evidence changed during reconciliation.")
        return len(rejected)

    def _other_active(self, phase):
        return self.db.execute(
            "SELECT 1 FROM groups g LEFT JOIN simulation_deadlines d ON d.group_id=g.id "
            "WHERE (g.profile<>? OR g.phase<>?) AND g.status IN ('sending','polling','reconcile') "
            "AND (d.cutoff_at IS NULL OR g.receipt IS NULL) LIMIT 1", (self.profile, phase),
        ).fetchone()

    def _slots_held(self):
        return _account_slots(self.db, deadlines=True)

    def _super_slots_held(self):
        return _super_account_slots(self.db, deadlines=True)

    def _outcomes(self, group):
        return self.db.execute("SELECT * FROM simulation_outcomes WHERE group_id=?", (group,)).fetchall()

    @staticmethod
    def _unique_children(children, *, due_at=None):
        by_payload, duplicates = {}, set()
        for child in children:
            fp = child["fingerprint"]
            if not fp or not (child["result"] or child["failed"]) or (
                due_at is not None and (child["observed"] is None or child["observed"] > due_at)
            ):
                continue
            if fp in by_payload:
                duplicates.add(fp)
            by_payload[fp] = child
        return {fp: child for fp, child in by_payload.items() if fp not in duplicates}

    def _late_evidence(self, group):
        wanted = {row["fingerprint"] for row in self._outcomes(group) if row["state"] == TIMED_OUT}
        return {fp: child for fp, child in self._unique_children(self._children(group, late=True).values()).items()
                if fp in wanted}

    def _expire(self):
        groups = self._group_rows("d.due_at<=? AND d.cutoff_at IS NULL AND g.receipt IS NOT NULL "
                                 "AND g.status IN ('polling','reconcile')", (self.clock(),))
        for group in groups:
            key, due_at = group["id"], group["due_at"]
            known = self._unique_children(self._children(key).values(), due_at=due_at)
            outcomes = []
            for payload in json.loads(group["payloads"]):
                fp = digest(payload)
                child = known.get(fp)
                state = ("VERIFIED" if child["result"] else NATIVE_FAILED) if child else TIMED_OUT
                outcomes.append((key, fp, state, child["native_id"] if child else None,
                                 child["observed"] if child else None, child["result"] if child else None))
            with self.db:
                if not self.db.execute("UPDATE simulation_deadlines SET cutoff_at=? "
                                       "WHERE group_id=? AND cutoff_at IS NULL", (due_at, key)).rowcount:
                    continue
                self.db.executemany("INSERT INTO simulation_outcomes VALUES(?,?,?,?,?,?)", outcomes)
                self.db.execute("UPDATE groups SET due=max(due,?) WHERE id=?", (due_at + 3, key))
                if group["remote_state"] is not None:
                    self._finish(key, "Local result deadline reached", finished=due_at)

    def stats(self, phase):
        groups = self._groups(phase)
        children = [c for g in groups for c in (self._outcomes(g["id"]) if g["cutoff_at"] is not None
                                                else self._children(g["id"]).values())]
        observed = [g["cutoff_at"] if g["cutoff_at"] is not None else g["finished"] for g in groups
                    if g["cutoff_at"] is not None or g["finished"] is not None]
        accepted = [g for g in groups if g["accepted"] is not None]
        arrivals = [c["observed"] for c in children if c["result"] and c["observed"] is not None]
        started = min((g["created"] for g in groups), default=0)
        outcomes = [o for g in groups for o in self._outcomes(g["id"])]
        return {"posts": sum(g["posts"] for g in groups), "accepted_groups": len(accepted),
                "payloads_in_accepted_groups": sum(len(json.loads(g["payloads"])) for g in accepted),
                "verified_alpha_results": sum(c["result"] is not None for c in children),
                "timed_out": sum(o["state"] == TIMED_OUT for o in outcomes),
                "late": sum(len(self._late_evidence(g["id"])) for g in groups if g["cutoff_at"] is not None),
                "first_verified_seconds": min(arrivals) - started if arrivals else None,
                "elapsed_seconds": max(observed) - started if observed else None}

    def occurrences(self, phase):
        """Read the exact planned occurrences for this queue profile and phase."""
        plan = self.db.execute("SELECT manifest,reused FROM phases WHERE profile=? AND phase=?",
                               (self.profile, phase)).fetchone()
        if not plan:
            return []
        payloads = json.loads(plan["manifest"])[1]
        rows = {digest(p): {"fingerprint": digest(p), "payload": p, "disposition": "queued"}
                for p in payloads}
        for key, alpha in json.loads(plan["reused"]).items():
            rows[key].update(disposition="reused", alpha=alpha)
        for key, group in self._skipped(phase).items():
            rows[key].update(disposition="replay_blocked", group_id=group)
        for group in self._groups(phase):
            results = self._group_results(group)
            children_by_fp = self._unique_children(self._children(group["id"]).values())
            late = self._late_evidence(group["id"]) if group["cutoff_at"] is not None else {}
            for payload in json.loads(group["payloads"]):
                key = digest(payload)
                alpha = results.get(key) or {}
                child_row = children_by_fp.get(key)
                accepted = group["accepted"] is not None and group["receipt"] is not None
                reserved = not accepted and group["status"] in {"sending", "reconcile"}
                disposition = ("rejected" if group["status"] == "complete" else "queued")
                if accepted:
                    disposition = alpha.get("status") if alpha.get("error") else (
                        "verified" if alpha.get("id") else "accepted")
                    if disposition not in (TIMED_OUT, NATIVE_FAILED, "verified"):
                        disposition = "accepted" if group["status"] != "complete" else "missing_native"
                rows[key].update(group_id=group["id"], receipt=group["receipt"], accepted_at=group["accepted"],
                                 accepted_new=accepted, reserved=reserved, late=key in late,
                                 disposition="reserved" if reserved else disposition,
                                 alpha=alpha if alpha.get("id") else None,
                                 error_code=(child_row["error_code"] or "") if child_row is not None else "",
                                 error_message=(child_row["error_message"] or "") if child_row is not None else "",
                                 group_note=group["note"] or "",
                                 created_at=group["created"],
                                 due_at=group["due_at"],
                                 cutoff_at=group["cutoff_at"],
                                 finished_at=group["finished"],
                                 missing_404_count=int(group["missing_404_count"] or 0),
                                 slow_poll_count=int(group["slow_poll_count"] or 0),
                                 local_released_at=group["local_released_at"],
                                 local_release_reason=group["local_release_reason"] or "")
        return list(rows.values())

    def _defer(self, key, seconds):
        with self.db:
            self.db.execute("UPDATE groups SET due=max(due,?) WHERE id=?", (self.clock() + seconds, key))

    def local_release_missing_404(self, group_id, *, threshold=3, reason="HTTP 404 receipt missing >= 3 times"):
        now = self.clock()
        with self.db:
            changed = self.db.execute(
                "UPDATE simulation_deadlines SET local_released_at=?, local_release_reason=?, "
                "remote_state='MISSING_404', remote_observed=last_404_at "
                "WHERE group_id=? AND cutoff_at IS NOT NULL AND remote_state IS NULL "
                "AND missing_404_count>=? AND local_released_at IS NULL "
                "AND EXISTS (SELECT 1 FROM groups WHERE id=group_id AND receipt=last_404_receipt "
                "AND status IN ('polling','reconcile'))",
                (now, reason, group_id, int(threshold)),
            ).rowcount
            if changed:
                self._finish(group_id, reason, finished=now)
                return True
        return False

    def _read(self, url, key, deadline=None, *, parent_receipt=False):
        if deadline is not None and self.clock() >= deadline:
            return None
        read = getattr(self.client, "bounded_get", None)
        if read is not None and deadline is not None:
            response = read(url, deadline, self.clock)
        else:
            response = self.client.simulation_status(url)
        if response is None:
            self._defer(key, 5)
            return None
        retry = delay_header(response.headers.get("Retry-After"), self.clock())
        if response.status_code == 429:
            self._throttle(response.headers, rejected=True)
        if parent_receipt:
            with self.db:
                if response.status_code == 404:
                    # An older counter may include child 404s. Start fresh until the parent is identified.
                    self.db.execute(
                        "UPDATE simulation_deadlines SET missing_404_count=CASE WHEN last_404_receipt=? "
                        "THEN missing_404_count+1 ELSE 1 END, last_404_at=?, last_404_receipt=? WHERE group_id=?",
                        (url, self.clock(), url, key),
                    )
                else:
                    self.db.execute(
                        "UPDATE simulation_deadlines SET missing_404_count=0 WHERE group_id=? AND missing_404_count!=0",
                        (key,),
                    )
        if response.status_code != 200 or retry:
            self._defer(key, max(3, retry))
            return None
        value = response.json()
        return value if isinstance(value, dict) else None

    def _matching_payloads(self, payloads, result, alpha):
        matches = [
            p for p in payloads
            if payload_matches(p, result, self.client.account, alpha, allow_super=_is_super_payload(p))
        ]
        if len(matches) == 1 and "testPeriod" not in result["settings"]:
            for other in payloads:
                if other is matches[0] or "testPeriod" not in other["settings"]:
                    continue
                candidate = {**other, "settings": {**other["settings"], "testPeriod": DEFAULT_TEST_PERIOD}}
                if payload_matches(candidate, result, self.client.account, alpha):
                    return []
        return matches

    def _child(self, group, native_id, body, payloads, deadline, *, late=False):
        key = group["id"]
        if body.get("author", self.client.account) != self.client.account:
            return
        table = "simulation_late_children" if late else "children"
        state = str(body.get("status", "")).upper()
        alpha = body.get("alpha") or body.get("alphaId") or body.get("alpha_id")
        if isinstance(alpha, dict):
            alpha = alpha.get("id")
        if isinstance(alpha, str) and IDENTIFIER.fullmatch(alpha):
            with self.db:
                self.db.execute(f"INSERT OR IGNORE INTO {table}(group_id,native_id,alpha_id) VALUES(?,?,?)",
                                (key, native_id, alpha))
            if self.clock() >= deadline:
                return
            if hasattr(self.client, "bounded_get"):
                result = self._read(f"{API}/alphas/{alpha}", key, deadline)
                if result is None:
                    return
            else:
                result = self.client.alpha_result(alpha)
            matches = self._matching_payloads(payloads, result, alpha)
            if len(matches) != 1:
                if not late:
                    self._reconcile(key, "Child result did not uniquely match the frozen payload")
                return
            result, failed, err_code, err_msg = canonical_json(result), 0, None, None
        elif state in FAILED and (native_id != "single" or len(payloads) == 1):
            evidence = body.get("payload")
            if evidence is None and all(field in body for field in ("type", "regular", "settings")):
                evidence = {field: body[field] for field in ("type", "regular", "settings")}
            elif evidence is None and all(field in body for field in ("type", "selection", "combo", "settings")):
                evidence = {field: body[field] for field in ("type", "selection", "combo", "settings")}
            if evidence is None and native_id == "single":
                matches = payloads
            else:
                matches = [p for p in payloads if isinstance(evidence, dict) and digest(evidence) == digest(p)]
            if len(matches) != 1:
                return
            err_code, err_msg = _extract_native_error(body)
            alpha, result, failed = None, None, 1
        else:
            return
        observed = self.clock()
        if not late and group["due_at"] is not None and observed > group["due_at"]:
            table = "simulation_late_children"
        with self.db:
            self.db.execute(
                f"INSERT OR REPLACE INTO {table}(group_id,native_id,alpha_id,fingerprint,result,failed,observed,error_code,error_message) "
                "VALUES(?,?,?,?,?,?,?,?,?)", (key, native_id, alpha, digest(matches[0]), result, failed, observed, err_code, err_msg),
            )

    def _poll(self, group, deadline, *, late=False):
        key = group["id"]
        payloads = json.loads(group["payloads"])
        with self.db:
            self.db.execute("UPDATE groups SET due=? WHERE id=?",
                            (self.clock() + (LATE_POLL_INTERVAL if late else 3), key))
            if late:
                self.db.execute(
                    "UPDATE simulation_deadlines SET slow_poll_count=slow_poll_count+1 WHERE group_id=?",
                    (key,),
                )
        receipt = simulation_receipt(group["receipt"])
        parent = self._read(receipt, key, deadline, parent_receipt=True)
        if parent is None:
            if late:
                self.local_release_missing_404(key)
            return
        if parent.get("author", self.client.account) != self.client.account:
            return
        state = str(parent.get("status", "")).upper()
        if state in TERMINAL:
            with self.db:
                self.db.execute("UPDATE simulation_deadlines SET remote_state=coalesce(remote_state,?), "
                                "remote_observed=coalesce(remote_observed,?) WHERE group_id=?",
                                (state, self.clock(), key))
                if late and group["status"] != "complete":
                    self._finish(key, "BRAIN confirmed terminal receipt", finished=group["cutoff_at"])
        ids = parent.get("children")
        if len(payloads) == 1 and not ids:
            known = self._children(key)
            saved = known.get("single")
            if saved is None or not (saved["result"] or saved["failed"]):
                self._child(group, "single", parent, payloads, deadline, late=late)
            ids = ["single"]
        elif isinstance(ids, list):
            ids = list(dict.fromkeys(i for i in ids if isinstance(i, str) and IDENTIFIER.fullmatch(i)))
            known = self._children(key)
            if late:
                known.update(self._children(key, late=True))
            for child in ids:
                if self.clock() >= deadline or self.db.execute("SELECT due FROM throttle").fetchone()[0] > self.clock():
                    break
                saved = known.get(child)
                if saved is not None and (saved["result"] or saved["failed"]):
                    continue
                if saved is not None and saved["alpha_id"]:
                    body = {"alpha": saved["alpha_id"]}
                else:
                    body = self._read(f"{API}/simulations/{child}", key, deadline)
                if body is not None:
                    self._child(group, child, body, payloads, deadline, late=late)
        else:
            return
        if late or (group["due_at"] is not None and self.clock() > group["due_at"]):
            return
        known = self._children(key)
        status = self.db.execute("SELECT status FROM groups WHERE id=?", (key,)).fetchone()[0]
        if status != "polling":
            return
        if len(ids) == len(payloads) and all(i in known and (known[i]["result"] or known[i]["failed"]) for i in ids):
            fingerprints = [known[i]["fingerprint"] for i in ids]
            if len(fingerprints) != len(set(fingerprints)):
                self._reconcile(key, "More than one child matched the same payload")
            elif len(set(fingerprints)) == len(payloads) and None not in fingerprints and (
                state in TERMINAL or (not state and ids == ["single"])
            ):
                self._finish(key, "BRAIN child simulation failed" if any(known[i]["failed"] for i in ids) else None)

    def _report_progress(self, groups, reused, skipped, progress, *, phase=None):
        throttle = self.db.execute("SELECT due,remaining FROM throttle WHERE singleton=1").fetchone()
        sizes = [(group, len(json.loads(group["payloads"]))) for group in groups]
        snapshots = [_group_counts(self.db, g) for g in groups]
        held = self._slots_held()
        waiting = sum(g["status"] == "queued" for g in groups)
        counts = {
            "total": len(reused) + len(skipped) + sum(size for _, size in sizes),
            "accepted": sum(size for g, size in sizes if g["accepted"] is not None),
            "completed": len(skipped) + sum(c["completed"] for c in snapshots),
            "verified": sum(c["verified"] for c in snapshots),
            "native_failed": sum(c["native_failed"] for c in snapshots),
            "timed_out": sum(c["timed_out"] for c in snapshots),
            "late": sum(c["late"] for c in snapshots),
            "replay_blocked": len(skipped),
            "reserved": sum(size for g, size in sizes if g["accepted"] is None and
                            g["status"] in ("sending", "reconcile")),
            "active": held,
            "queued": waiting,
            "waiting_slots": bool(waiting and held >= self.slots),
            "slots": self.slots,
            "quota": throttle["remaining"],
            "reused": len(reused),
            "retry_at": throttle["due"] if throttle["due"] > self.clock() else None,
            "reconcile": [g["id"] for g in groups if g["status"] == "reconcile" and g["cutoff_at"] is None],
        }
        phase = phase or (groups[0]["phase"] if groups else None)
        if phase and stage_name(phase) == "terms":
            counts.update(_pnl_counts(self.db, self.profile, phase))
        progress(counts)

    def term_pnls(self, phase, attempts, save, *, progress=None):
        """Advance due read-only PnL attempts independently and resume their first-read deadlines."""
        pending = dict(attempts)
        while pending:
            next_wakeup = []
            for fp, aid in tuple(pending.items()):
                now = self.clock()
                key = (self.profile, phase, fp)
                row = self.db.execute("SELECT * FROM term_pnl_reads WHERE profile=? AND phase=? AND fingerprint=?",
                                      key).fetchone()
                if row and row["alpha_id"] != aid:
                    raise ValueError("Term PnL Alpha ID changed after the read was recorded.")
                state = row["state"] if row else "PENDING"
                end = row["started"] + RESULT_WAIT if row else now + RESULT_WAIT
                throttle = self.db.execute("SELECT due FROM throttle").fetchone()[0]
                due = max(throttle, row["due"] if row else now)
                if state == "PENDING":
                    if now >= end:
                        state = "PNL_TIMED_OUT"
                    elif due > now:
                        next_wakeup.append(min(due, end) if row else due)
                        continue
                    else:
                        with self.db:
                            self.db.execute("INSERT OR IGNORE INTO term_pnl_reads VALUES(?,?,?,?,?,?,?)",
                                            (*key, aid, now, now, state))
                        value = self.client.pnl_status(aid, end, self.clock)
                        now = self.clock()
                        retry = delay_header(value.headers.get("Retry-After"), now) if value is not None else 0
                        if value is not None and value.status_code == 429:
                            self._throttle(value.headers, rejected=True)
                        pnl = None
                        if value is not None and value.status_code == 200 and not retry and now <= end:
                            try:
                                pnl = parse_pnl(value.json())
                            except ValueError:
                                pass
                        if pnl is not None:
                            save(aid, pnl)
                            state = "VERIFIED"
                        elif now >= end:
                            state = "PNL_TIMED_OUT"
                        elif retry or value is None or value.status_code in {202, 429} or value.status_code >= 500:
                            due = now + max(3, retry)
                            with self.db:
                                self.db.execute("UPDATE term_pnl_reads SET due=? WHERE profile=? AND phase=? "
                                                "AND fingerprint=?", (due, *key))
                            next_wakeup.append(min(due, end))
                            continue
                        else:
                            state = "PNL_MISSING"
                    with self.db:
                        self.db.execute("UPDATE term_pnl_reads SET state=? WHERE profile=? AND phase=? "
                                        "AND fingerprint=?", (state, *key))
                del pending[fp]
                yield fp, state
            if progress:
                saved = self.db.execute("SELECT reused FROM phases WHERE profile=? AND phase=?",
                                        (self.profile, phase)).fetchone()
                self._report_progress(self._groups(phase), json.loads(saved["reused"]) if saved else {},
                                      self._skipped(phase), progress, phase=phase)
            if next_wakeup:
                wait = min(next_wakeup) - self.clock()
                if wait > 0:
                    # Refresh notebook progress and honor a nearer durable deadline.
                    self.sleep(min(wait, 3))

    def _read_group(self, group, deadline, *, late=False):
        try:
            self._poll(group, deadline, late=late)
        except (ValueError, RuntimeError) as error:
            if isinstance(error, SessionGone):
                raise
            self._defer(group["id"], 5)

    def record_resumed_receipts(self, round_id):
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO simulation_recoveries SELECT id FROM groups "
                f"WHERE profile=? AND phase IN ({ROUND_STAGE_PARAMS}) AND status='polling' AND receipt IS NOT NULL",
                (self.profile, *(f"{round_id}:{stage}" for stage in ROUND_STAGES)),
            )

    def read_stopped_receipts(self, group_ids):
        """Read already accepted groups without creating a plan or obtaining a POST permit."""
        if not group_ids:
            return
        self._expire()
        deadline = self.clock() + 5
        marks = ",".join("?" for _ in group_ids)
        for group in self._group_rows(
            f"g.id IN ({marks}) AND {POLLABLE_RECEIPT} AND g.due<=?", (*group_ids, self.clock()),
        ):
            now = self.clock()
            if now >= deadline or self.db.execute("SELECT due FROM throttle").fetchone()[0] > now:
                break
            late = group["cutoff_at"] is not None
            self._read_group(group, deadline if late else min(deadline, group["due_at"] or deadline), late=late)
        self._expire()

    def _poll_detached(self, deadline):
        groups = self._group_rows(
            "d.cutoff_at IS NOT NULL AND d.local_released_at IS NULL AND g.due<=? AND g.receipt IS NOT NULL",
            (self.clock(),),
        )
        # Exhaust this read window on slot holders before recovering late evidence from finished groups.
        groups.sort(key=lambda g: (g["status"] not in ACTIVE or g["remote_state"] is not None, g["due"]))
        for group in groups:
            now = self.clock()
            if now >= deadline or self.db.execute("SELECT due FROM throttle").fetchone()[0] > now:
                break
            if group["remote_state"] and len(self._late_evidence(group["id"])) == self.db.execute(
                "SELECT count(*) FROM simulation_outcomes WHERE group_id=? AND state=?", (group["id"], TIMED_OUT),
            ).fetchone()[0]:
                continue
            self._read_group(group, deadline, late=True)

    @staticmethod
    def _unverified(group, fingerprint):
        return {"error": "Quá 10 phút chưa xác minh kết quả BRAIN", "status": TIMED_OUT,
                "group_id": group, "fingerprint": fingerprint}

    def _group_results(self, group):
        key = group["id"]
        if group["cutoff_at"] is not None:
            results = {}
            for outcome in self._outcomes(key):
                fp = outcome["fingerprint"]
                if outcome["state"] == TIMED_OUT:
                    results[fp] = self._unverified(key, fp)
                elif outcome["state"] == NATIVE_FAILED:
                    results[fp] = {"error": "BRAIN child simulation failed", "status": NATIVE_FAILED}
                else:
                    results[fp] = json.loads(outcome["result"])
            return results
        children = self._unique_children(self._children(key).values())
        return {fp: json.loads(child["result"]) if child["result"] else
                {"error": "BRAIN child simulation failed", "status": NATIVE_FAILED}
                for fp, child in children.items()}

    def execute(self, phase, payloads, size, *, progress=None, max_wait=1800, blocked_ops=frozenset(), stop_check=None):
        self._expire()
        prepared = self._prepare_plan(phase, payloads, size)
        reused = self.plan(phase, payloads, size, prepared=prepared)
        skipped = self._skipped(phase)
        guarded = {}
        for fp, encoded in self.db.execute(
            "SELECT fingerprint,result FROM simulation_preflight WHERE profile=? AND phase=?", (self.profile, phase),
        ):
            verdict = json.loads(encoded)
            if verdict["status"] in {"REJECT", "QUARANTINED"}:
                guarded[fp] = {"error": "Quality guard blocked the candidate", "status": verdict["status"],
                               "preflight": verdict}
        if guarded and len(guarded) == len(payloads):
            return [guarded[digest(p)] for p in payloads]
        is_super_phase = _group_is_super(payloads)
        deadline = self.clock() + max_wait
        maintained = False
        while True:
            self._expire()
            groups = self._groups(phase)
            pending = [g for g in groups if g["status"] != "complete" and g["cutoff_at"] is None]
            active = [g for g in pending if g["status"] in ACTIVE]
            throttle = self.db.execute("SELECT due,remaining FROM throttle WHERE singleton=1").fetchone()
            if progress:
                self._report_progress(groups, reused, skipped, progress)
            if not pending:
                if not maintained:
                    self._poll_detached(min(deadline, self.clock() + 5))
                    if progress:
                        self._report_progress(self._groups(phase), reused, skipped, progress)
                break
            now = self.clock()
            if self._other_active(phase):
                raise SimulationPaused("Tài khoản có nhóm đang xử lý ở lượt khác. Mở đúng cấu hình để tiếp tục.")
            blocked = [g for g in active if g["status"] == "reconcile"]
            if blocked and len(blocked) == len(active):
                resume = min((g["due_at"] for g in blocked if g["due_at"] is not None), default=0)
                raise SimulationPaused(f"Cần đối soát nhóm: {', '.join(g['id'] for g in blocked)}",
                                       retry_at=resume if all(g["receipt"] for g in blocked) else 0)
            super_full = is_super_phase and self._super_slots_held() >= SUPER_SLOTS
            if not active and (self._slots_held() >= self.slots or super_full):
                self._poll_detached(min(deadline, now + 5))
                maintained = True
                super_full = is_super_phase and self._super_slots_held() >= SUPER_SLOTS
                if self._slots_held() >= self.slots or super_full:
                    retry = self.db.execute(
                        "SELECT min(g.due) FROM groups g JOIN simulation_deadlines d ON d.group_id=g.id "
                        "WHERE d.cutoff_at IS NOT NULL AND d.remote_state IS NULL AND g.status IN ('polling','reconcile')",
                    ).fetchone()[0]
                    raise SimulationPaused("Đang chờ BRAIN giải phóng slot simulation.", reason="WAITING_SLOTS",
                                           retry_at=max(self.clock() + 3, retry or 0, throttle["due"]))
            super_full = is_super_phase and self._super_slots_held() >= SUPER_SLOTS
            if now >= deadline or (not active and throttle["due"] >= deadline and self._slots_held() < self.slots and not super_full):
                if any(g["status"] == "queued" for g in pending) and (self._slots_held() >= self.slots or super_full):
                    raise SimulationPaused("Đang chờ BRAIN giải phóng slot simulation.", reason="WAITING_SLOTS",
                                           retry_at=max(now + 3, throttle["due"]))
                raise SimulationPaused("Đã lưu tiến độ. Chạy lại ô này khi đến thời điểm tiếp tục.",
                                       reason="WAITING_RATE", retry_at=max(now + 3, throttle["due"]))
            for group in active:
                now = self.clock()
                if (group["status"] == "polling" and group["due"] <= now
                        and self.db.execute("SELECT due FROM throttle").fetchone()[0] <= now):
                    self._read_group(group, min(deadline, group["due_at"] or deadline))
                    self._expire()
                    if progress:
                        self._report_progress(self._groups(phase), reused, skipped, progress)
            # Poll accepted receipts first, particularly when a phase resumes after authentication.
            groups = self._groups(phase)
            active = [g for g in groups if g["status"] in ACTIVE and g["cutoff_at"] is None]
            blocked = any(g["status"] == "reconcile" for g in active)
            throttle = self.db.execute("SELECT due,remaining FROM throttle WHERE singleton=1").fetchone()
            started = False
            now = self.clock()
            if not blocked and throttle["due"] <= now < deadline:
                queued = [g for g in groups if g["status"] == "queued"]
                if blocked_ops and not is_super_phase:
                    allowed = [
                        g for g in queued if not any(
                            not _is_super_payload(p) and blocked_ops.intersection(OPERATOR_CALL.findall(p["regular"]))
                            for p in json.loads(g["payloads"])
                        )
                    ]
                    if queued and not allowed and not active:
                        raise SimulationPaused(
                            f"Catalog REGULAR đã thay đổi: {', '.join(sorted(blocked_ops))}.",
                            reason="ACCESS_BLOCKED",
                        )
                    queued = allowed
                room = max(0, self.slots - self._slots_held())
                if is_super_phase:
                    room = min(room, max(0, SUPER_SLOTS - self._super_slots_held()))
                for group in queued[:room]:
                    if stop_check is not None and stop_check():
                        raise SimulationPaused(
                            "Đã dừng gửi simulation mới theo yêu cầu STOP_NOW.",
                            reason="STOP_NOW",
                            retry_at=0,
                        )
                    started = self._post(group) or started
                    if progress:
                        self._report_progress(self._groups(phase), reused, skipped, progress)
                    state = self.db.execute("SELECT status FROM groups WHERE id=?", (group["id"],)).fetchone()[0]
                    if state == "reconcile" or self.clock() >= deadline or (
                        self.db.execute("SELECT due FROM throttle").fetchone()[0] > self.clock()
                    ):
                        break
            if not started:
                if stop_check is not None and stop_check():
                    raise SimulationPaused(
                        "Đã dừng theo yêu cầu STOP_NOW.",
                        reason="STOP_NOW",
                        retry_at=0,
                    )
                self._poll_detached(min(deadline, self.clock() + 5))
                maintained = True
                self.sleep(min(1, max(0, deadline - self.clock())))
        results = {**reused, **guarded}
        results.update((fp, self._unverified(group, fp)) for fp, group in skipped.items())
        for group in groups:
            decided = self._group_results(group)
            results.update((digest(p), decided.get(digest(p), {"error": group["note"] or "Missing child result"}))
                           for p in json.loads(group["payloads"]))
        self._verified_reuse(payloads, {k: v for k, v in results.items() if "error" not in v})
        callback = getattr(self.client, "quality_refinements", None)
        if callback and phase.rpartition(":")[2] == MUTATIONS and any("error" not in row for row in results.values()):
            callback(phase, self.profile)
        return [results[digest(p)] for p in payloads]
