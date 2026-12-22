"""Durable handoff and resumption for a notebook-confirmed Memetic run."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from uuid import uuid4

from filelock import FileLock, Timeout

from .client import BrainUnavailable, SessionGone
from .katyusha_bridge.readonly import katyusha_snapshot
from .simulation_queue import (
    PRUNING,
    PRUNING_LIMIT,
    SLOTS,
    SimulationPaused,
    SimulationQueue,
    due_receipt_rounds,
    katyusha_pending,
    reserved_slots,
    round_simulation_progress,
)

ACTIVE = ("READY", "RUNNING", "WAITING_AUTH", "PAUSED")
FINITE = "finite"
CONTINUOUS = "continuous"
COOLDOWN = 30
COVERAGE_RECHECK = 300
TELEGRAM_TEST_TTL = 300
LOCAL_SQLITE_RETRY_SECONDS = 15
log = logging.getLogger(__name__)


def campaign_mode(mode):
    if mode not in (FINITE, CONTINUOUS):
        raise ValueError("Chọn chế độ chạy theo số vòng hoặc chạy liên tục.")
    return mode


RUN_KINDS = ("regular", "superalpha")


def manifest_run_kind(manifest):
    if isinstance(manifest, str):
        manifest = json.loads(manifest)
    kind = str((manifest or {}).get("run_kind") or "regular").strip().lower()
    return kind if kind in RUN_KINDS else "regular"


def normalize_stop_kind_to_db(kind):
    normalized = str(kind or "now").strip().lower()
    mapping = {"now": "now", "after_round": "after_round", "after_cycle": "after_round"}
    if normalized not in mapping:
        raise ValueError(f"Unsupported stop kind {kind!r}")
    return mapping[normalized]


def format_stop_kind_for_run(db_kind, *, run_kind="regular"):
    kind = str(db_kind or "").strip().lower()
    if str(run_kind or "regular").strip().lower() == "superalpha":
        if kind == "after_round":
            return "AFTER_CYCLE"
        if kind == "now":
            return "NOW"
    return db_kind


def cycle_position(ordinal, rounds_per_cycle):
    cycle, index = divmod(ordinal - 1, rounds_per_cycle)
    return cycle + 1, index + 1


def sqlite_lock_code(error):
    """Return a safe diagnostic code only for retryable SQLite contention."""
    code = getattr(error, "sqlite_errorcode", None)
    if isinstance(code, int) and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return error.sqlite_errorname
    return None


class TelegramRunActive(RuntimeError):
    """The account already has a saved Telegram run."""


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()


def account_lock(root, account):
    return FileLock(str(root / f"account_{fingerprint(account)[:16]}.lock"), timeout=0)


def runner_presence_lock(root, account, *, timeout=0):
    return FileLock(str(root / f"telegram_presence_{fingerprint(account)[:16]}.lock"), timeout=timeout)


def runner_is_present(root, account):
    lock = runner_presence_lock(root, account)
    if not Path(lock.lock_file).is_file():
        return False
    try:
        with lock:
            return False
    except Timeout:
        return True


def private_vault(name):
    from wqb_sub.vault import SessionVault

    appdata = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return SessionVault(appdata / "MemeticTelegram" / name)


def brain_session_vault(account):
    return private_vault(f"brain_{fingerprint(account)[:16]}")


def telegram_runner_locks(root, config, *, mode="live"):
    token = config.get("token")
    bot_id = token.partition(":")[0] if isinstance(token, str) and ":" in token else ""
    if not bot_id.isascii() or not bot_id.isdecimal():
        raise ValueError("Token bot không hợp lệ. Cấu hình Telegram lại.")
    identity = fingerprint(json.dumps([token, config["account"], config.get("user"), config.get("chat")]))[:16]
    return (FileLock(str(root / f"telegram_bot_{bot_id}.lock"), timeout=0),
            FileLock(str(root / f"telegram_{mode}_{identity}.lock"), timeout=0))


def telegram_test_account(config):
    bot_id = config["token"].partition(":")[0]
    scope = [bot_id, config["user"], config["chat"], config["account"]]
    return "telegram-test/" + fingerprint(json.dumps(scope))[:24]


def enqueue_telegram_test(state, config):
    account = telegram_test_account(config)
    previous = state.current(account)
    if previous and state.clock() - previous["created"] >= TELEGRAM_TEST_TTL:
        with state.db(write=True) as db:
            state.cancel(db, previous["id"])
    return state.enqueue(account, {"rounds": 2, "seeds": 0}, [], limit_alpha=0)


def phase_alpha_limits(seeds, mutation_size=0, control_size=0, *, pruning_size=0, candidate_limit=None):
    from .worker import CANDIDATE_LIMITS, N_SIM

    if candidate_limit is None:
        candidate_limit = N_SIM
    if type(candidate_limit) is not int or candidate_limit not in CANDIDATE_LIMITS:
        raise ValueError("Candidate shortlist limit must be 6, 10 or 20.")
    return {"terms": seeds, "candidates": candidate_limit, "mutations": mutation_size, "extra_control": control_size,
            PRUNING: pruning_size}


def planned_alpha_limit(seeds, rounds, mutation_size=0, *, pruning_size=0, candidate_limit=None):
    limits = phase_alpha_limits(seeds, mutation_size, pruning_size=pruning_size, candidate_limit=candidate_limit)
    return rounds * sum(limits.values())


class RunStore:
    def __init__(self, root, *, clock=time.time):
        root.mkdir(parents=True, exist_ok=True)
        self.path, self.clock = root / "telegram_runs.sqlite", clock
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, account TEXT NOT NULL, manifest TEXT NOT NULL,
                    digest TEXT NOT NULL, limit_alpha INTEGER NOT NULL,
                    status TEXT NOT NULL, completed INTEGER NOT NULL DEFAULT 0,
                    detail TEXT NOT NULL DEFAULT '', due REAL NOT NULL DEFAULT 0,
                    created REAL NOT NULL, updated REAL NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS active_run_account ON runs(account)
                    WHERE status IN ('READY','RUNNING','WAITING_AUTH','PAUSED');
                CREATE TABLE IF NOT EXISTS katyusha_runs (
                    run_id TEXT PRIMARY KEY, preview_id TEXT NOT NULL UNIQUE, owner TEXT NOT NULL,
                    origin TEXT NOT NULL, controller TEXT NOT NULL, schema_version INTEGER NOT NULL,
                    config_digest TEXT NOT NULL, control_revision INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS katyusha_commands (
                    run_id TEXT, command_id TEXT, revision INTEGER, action TEXT, reply TEXT, at REAL,
                    PRIMARY KEY(run_id, command_id)
                );
                CREATE TABLE IF NOT EXISTS katyusha_profiles (
                    run_id TEXT PRIMARY KEY, profile TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS katyusha_events (
                    run_id TEXT NOT NULL, event TEXT NOT NULL, created REAL NOT NULL,
                    PRIMARY KEY(run_id,event)
                );
                CREATE TABLE IF NOT EXISTS katyusha_attempts (
                    run_id TEXT NOT NULL, group_id TEXT NOT NULL, attempt INTEGER NOT NULL,
                    payload_digest TEXT NOT NULL, PRIMARY KEY(run_id,group_id,attempt)
                );
                CREATE TABLE IF NOT EXISTS rounds (
                    run_id TEXT NOT NULL, ordinal INTEGER NOT NULL, worker_id TEXT NOT NULL UNIQUE,
                    dataset TEXT, phase TEXT, progress TEXT, complete INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(run_id,ordinal)
                );
                CREATE TABLE IF NOT EXISTS run_coverage_skips (
                    run_id TEXT NOT NULL, dataset TEXT NOT NULL, checked_at REAL NOT NULL,
                    PRIMARY KEY(run_id,dataset)
                );
                CREATE TABLE IF NOT EXISTS round_outcomes (
                    run_id TEXT NOT NULL, ordinal INTEGER NOT NULL, outcome TEXT NOT NULL,
                    PRIMARY KEY(run_id,ordinal)
                );
                CREATE TABLE IF NOT EXISTS run_stops (
                    run_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL CHECK (kind IN ('now','after_round')),
                    target_ordinal INTEGER NOT NULL,
                    requested_at REAL NOT NULL,
                    effective_at REAL
                );
                CREATE TABLE IF NOT EXISTS auth (
                    id TEXT PRIMARY KEY, run_id TEXT NOT NULL, status TEXT NOT NULL,
                    generation INTEGER NOT NULL DEFAULT 0, opens INTEGER NOT NULL DEFAULT 0,
                    verifies INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
                    link_digest TEXT, revision INTEGER NOT NULL DEFAULT 0
                );
                CREATE UNIQUE INDEX IF NOT EXISTS open_auth_run ON auth(run_id)
                    WHERE status NOT IN ('verified','cancelled');
                CREATE TABLE IF NOT EXISTS commands (
                    id TEXT PRIMARY KEY, run_id TEXT NOT NULL, auth_id TEXT NOT NULL,
                    revision INTEGER NOT NULL, kind TEXT NOT NULL,
                    processed INTEGER NOT NULL DEFAULT 0
                );
            """)

            # Keep notification transitions atomic with run updates from both processes.
            from .katyusha_bridge.notifications import install
            install(db)

    @contextmanager
    def db(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db

    @contextmanager
    def _admission(self, account, run_id, binding, separate_region):
        # An acknowledgement retry only re-reads the immutable run binding. A new
        # confirmation must compete for the notebook/runner lock before enqueue.
        if binding is None or (run_id and self.get(run_id) is not None):
            yield
            return
        root = self.path.parent
        try:
            with account_lock(root, account):
                if (katyusha_pending(root, account, separate_region=separate_region)
                        or reserved_slots(root, account)):
                    raise TelegramRunActive("Tài khoản còn nhóm cần đối soát.")
                yield
        except Timeout:
            raise TelegramRunActive("Một công cụ khác đang giữ quyền mô phỏng.") from None

    def enqueue(self, account, settings, datasets, *, limit_alpha=None, resume_round=None, run_id=None,
                planned_rounds=(), completed_rounds=0, mode=FINITE, run_kind="regular", extra_manifest=None,
                katyusha_binding=None):
        mode = campaign_mode(mode)
        kind_clean = str(run_kind or "regular").strip().lower()
        if kind_clean not in RUN_KINDS:
            raise ValueError(f"Unsupported run_kind {run_kind!r}")
        payload = {"settings": settings, "datasets": datasets}
        if kind_clean != "regular":
            payload["run_kind"] = kind_clean
            if isinstance(extra_manifest, dict):
                payload.update(extra_manifest)
        if mode == CONTINUOUS:
            cycle_count = settings.get("planned_cycles", settings.get("rounds")) if kind_clean == "superalpha" else settings["rounds"]
            if type(cycle_count) is not int or cycle_count < 1:
                raise ValueError("Số vòng mỗi chu kỳ phải là số nguyên dương.")
            payload["mode"] = mode
        manifest = json.dumps(payload, sort_keys=True, allow_nan=False)
        digest = fingerprint(manifest)
        if limit_alpha is None:
            if kind_clean == "superalpha":
                limit_alpha = int(settings.get("budget_total", 12))
            else:
                extra_size = settings.get("probe_batch_size", 2) if settings.get("mutations_enabled") or settings.get("extra_control") else 0
                limit_alpha = planned_alpha_limit(settings["seeds"], settings["rounds"], extra_size,
                                                 pruning_size=PRUNING_LIMIT if settings.get("pruning_enabled") else 0,
                                                 candidate_limit=settings.get("candidate_limit"))
        if planned_rounds and (len(planned_rounds) != settings["rounds"] or
                               len(set(planned_rounds)) != len(planned_rounds) or
                               not 0 <= completed_rounds < len(planned_rounds) or
                               (resume_round and planned_rounds[completed_rounds] != resume_round[0])):
            raise ValueError("Saved notebook rounds are inconsistent with the handoff.")
        separate_region = settings.get("region") if katyusha_binding and kind_clean == "regular" else None
        with self._admission(account, run_id, katyusha_binding, separate_region), self.db(write=True) as db:
            if run_id is not None:
                existing = db.execute("SELECT account,digest FROM runs WHERE id=?", (run_id,)).fetchone()
                if existing:
                    if katyusha_binding is not None:
                        proof = db.execute("SELECT * FROM katyusha_runs WHERE run_id=?", (run_id,)).fetchone()
                        if (not proof or proof["owner"] != account or katyusha_binding["owner"] != account
                                or proof["config_digest"] != digest or katyusha_binding["config_digest"] != digest
                                or proof["preview_id"] != katyusha_binding["preview_id"]):
                            raise ValueError("Inconsistent binding")
                    if existing["account"] == account and existing["digest"] == digest:
                        return run_id
                    raise ValueError("Run ID belongs to a different account or configuration.")
            if katyusha_pending(self.path.parent, account, separate_region=separate_region):
                raise TelegramRunActive("Katyusha còn nhóm chưa đối soát.")
            pending = db.execute(
                "SELECT id,digest FROM runs WHERE account=? AND status IN (?,?,?,?)", (account, *ACTIVE)
            ).fetchone()
            if pending:
                if run_id is None and pending["digest"] == digest:
                    return pending["id"]
                raise TelegramRunActive("Tài khoản đã có ca Telegram đang giữ quyền chạy.")
            if resume_round is not None and db.execute(
                "SELECT 1 FROM rounds WHERE worker_id=?", (resume_round[0],)
            ).fetchone():
                raise RuntimeError("Checkpoint đã gắn với một ca Telegram trước đó. Tiếp tục qua ca đó.")
            run_id = run_id or uuid4().hex
            db.execute(
                "INSERT INTO runs(id,account,manifest,digest,limit_alpha,status,completed,created,updated) "
                "VALUES(?,?,?,?,?,'READY',?,?,?)",
                (run_id, account, manifest, digest, limit_alpha, completed_rounds, self.clock(), self.clock()),
            )
            if katyusha_binding is not None:
                binding = katyusha_binding
                if (kind_clean != "regular" or not run_id or type(settings.get("rounds")) is not int
                        or not 1 <= settings["rounds"] <= 15
                        or binding["owner"] != account or not binding["preview_id"]
                        or binding["config_digest"] != digest):
                    raise ValueError("Inconsistent Regular binding")
                db.execute("INSERT INTO katyusha_runs VALUES(?,?,?,'katyusha','katyusha',1,?,1)",
                           (run_id, binding["preview_id"], account, digest))
                db.execute("INSERT INTO katyusha_events VALUES(?,'started',?)", (run_id, self.clock()))
            if planned_rounds:
                db.executemany("INSERT INTO rounds(run_id,ordinal,worker_id,dataset,complete) VALUES(?,?,?,?,?)", [
                    (run_id, i, worker_id, resume_round[1] if resume_round and worker_id == resume_round[0] else None,
                     int(i <= completed_rounds))
                    for i, worker_id in enumerate(planned_rounds, start=1)
                ])
            elif resume_round is not None:
                worker_id, dataset = resume_round
                db.execute("INSERT INTO rounds(run_id,ordinal,worker_id,dataset) VALUES(?,1,?,?)",
                           (run_id, worker_id, dataset))
            return run_id

    def _handoff(self, db, row, manifest):
        from .notebook_app import Settings, worker_profile
        from .simulation_queue import unresolved
        root, owner, rid = self.path.parent, row["account"], row["id"]
        config = Settings.from_saved(manifest["settings"])
        config.validate()
        if config.research_only or config.extra_control:
            raise ValueError("Unsupported benchmark")
        profile, _ = worker_profile(owner, config, manifest["datasets"])
        current = db.execute("SELECT * FROM rounds WHERE run_id=? AND ordinal=?", (rid, row["completed"]+1)).fetchone()
        if (db.execute("SELECT 1 FROM run_stops WHERE run_id=?", (rid,)).fetchone()
                or db.execute("SELECT 1 FROM auth WHERE run_id=? AND status NOT IN ('verified','cancelled')",
                              (rid,)).fetchone() or katyusha_pending(root, owner)
                or unresolved(root, owner, resuming=(profile, current["worker_id"]) if current else None,
                              allow_detached=True)):
            raise ValueError("Pending control or ambiguous send")
        folder = root / profile
        if not folder.resolve().is_relative_to(root.resolve()):
            raise ValueError("Profile outside research root")
        pending, saved = folder / "round_pending.json", folder / "state.json"
        completed = json.loads(saved.read_text(encoding="utf-8")).get("completed_run") if saved.is_file() else None
        if pending.is_file():
            checkpoint = json.loads(pending.read_text(encoding="utf-8"))
            if checkpoint["id"] != completed and (not current or current["worker_id"] != checkpoint["id"]
                    or current["dataset"] != checkpoint["dataset"] or checkpoint.get("seeds") != config.seeds
                    or checkpoint.get("size") != config.probe_batch_size):
                raise ValueError("Checkpoint mismatch")
        elif current and current["dataset"] and current["worker_id"] != completed:
            raise ValueError("Missing checkpoint")
        db.execute("INSERT INTO katyusha_runs VALUES(?,?,?,'grand_order','katyusha',1,?,0)",
                   (rid, "handoff-" + rid, owner, row["digest"]))
        db.execute("INSERT INTO katyusha_profiles VALUES(?,?)", (rid, profile))

    def apply_control(self, account, run_id, command_id, expected_revision, action, confirmed=False):
        from contextlib import ExitStack
        if (action not in ("pause", "resume", "stop_new", "stop_after_round", "handoff")
                or not isinstance(command_id, str) or not 1 <= len(command_id) <= 100
                or type(expected_revision) is not int or expected_revision < 0 or type(confirmed) is not bool
                or (action == "handoff") != confirmed):
            raise ValueError("Invalid command")
        with ExitStack() as locks:
            if action == "handoff" and not self.binding(run_id):
                locks.enter_context(runner_presence_lock(self.path.parent, account))
                locks.enter_context(account_lock(self.path.parent, account))
            db = locks.enter_context(self.db(write=True))
            row = db.execute("SELECT * FROM runs WHERE id=? AND account=?", (run_id, account)).fetchone()
            if not row:
                raise LookupError
            manifest = json.loads(row["manifest"])
            if manifest.get("run_kind", "regular") != "regular" or fingerprint(row["manifest"]) != row["digest"]:
                raise ValueError("Invalid Regular manifest")
            previous = db.execute("SELECT * FROM katyusha_commands WHERE run_id=? AND command_id=?",
                                  (run_id, command_id)).fetchone()
            if previous:
                if previous["action"] != action or previous["revision"] != expected_revision:
                    raise ValueError("Command collision")
                return json.loads(previous["reply"])
            if row["status"] not in ACTIVE:
                raise ValueError("Terminal run")
            binding = db.execute("SELECT * FROM katyusha_runs WHERE run_id=?", (run_id,)).fetchone()
            if action == "handoff":
                if binding or expected_revision:
                    raise ValueError("Already linked")
                self._handoff(db, row, manifest)
            elif (not binding or binding["control_revision"] != expected_revision or binding["owner"] != account
                  or binding["config_digest"] != row["digest"] or binding["controller"] != "katyusha"
                  or binding["schema_version"] != 1):
                raise ValueError("Stale control")
            now = self.clock()
            if action in ("pause", "handoff"):
                if action == "pause" and row["status"] not in ("RUNNING", "READY", "PAUSED"):
                    raise ValueError("Cannot pause")
                db.execute("UPDATE runs SET status='PAUSED',detail='MANUAL',due=0,updated=? WHERE id=?", (now,run_id))
            elif action == "resume":
                if row["status"] not in ("PAUSED", "WAITING_AUTH") or row["due"] > now:
                    raise ValueError("Not resumable")
                db.execute("UPDATE runs SET status='READY',detail='',due=0,updated=? WHERE id=?", (now, run_id))
            elif action == "stop_new":
                self.cancel(db, run_id)
            else:
                target = self._stop_target(db, row)
                if db.execute("SELECT 1 FROM run_stops WHERE run_id=?", (run_id,)).fetchone():
                    raise ValueError("Stop already saved")
                db.execute("INSERT INTO run_stops(run_id,kind,target_ordinal,requested_at) VALUES(?,'after_round',?,?)",
                           (run_id, target, now))
                if target == row["completed"]:
                    self._finish_stop(db, run_id, now)
            revision = expected_revision + 1
            db.execute("UPDATE katyusha_runs SET control_revision=? WHERE run_id=?", (revision, run_id))
            stop = db.execute("SELECT target_ordinal FROM run_stops WHERE run_id=?", (run_id,)).fetchone()
            reply = dict(command_id=command_id, run_id=run_id, action=action, control_revision=revision,
                         target_ordinal=stop[0] if stop else None)
            db.execute("INSERT INTO katyusha_commands VALUES(?,?,?,?,?,?)",
                       (run_id, command_id, expected_revision, action, json.dumps(reply), now))
            return reply

    def activate(self, run_id, account):
        with self.db(write=True) as db:
            return db.execute(
                "UPDATE runs SET status='RUNNING',detail='',due=0,updated=? WHERE id=? AND account=? "
                "AND (status IN ('READY','RUNNING') OR (status='PAUSED' AND due>0 AND due<=?)) "
                "AND EXISTS (SELECT 1 FROM katyusha_runs k WHERE k.run_id=runs.id AND k.owner=runs.account "
                "AND k.controller='katyusha' AND k.schema_version=1 AND k.config_digest=runs.digest)",
                (self.clock(), run_id, account, self.clock())).rowcount == 1

    def defer(self, run_id, reason, due=0):
        status = {"SESSION_REQUIRED":"WAITING_AUTH", "BUDGET_EXHAUSTED":"BUDGET_EXHAUSTED"}.get(reason, "PAUSED")
        with self.db(write=True) as db:
            db.execute("UPDATE runs SET status=?,detail=?,due=?,updated=? WHERE id=? AND status IN ('READY','RUNNING')",
                       (status, reason, due or 0, self.clock(), run_id))

    def binding(self, run_id):
        with self.db() as db:
            return db.execute("SELECT * FROM katyusha_runs WHERE run_id=?", (run_id,)).fetchone()

    def enqueue_followup(self, predecessor_id, *, rounds):
        from .notebook_app import Settings

        previous = self.get(predecessor_id)
        if previous is None or previous["status"] != "COMPLETED":
            return None
        manifest = json.loads(previous["manifest"])
        if fingerprint(previous["manifest"]) != previous["digest"] or previous["completed"] != manifest["settings"]["rounds"]:
            raise ValueError("Predecessor is missing a verified completion checkpoint.")
        settings = {**manifest["settings"], "rounds": rounds}
        Settings.from_saved(settings).validate()
        followup_id = fingerprint(f"followup:{predecessor_id}:{rounds}")[:32]
        return self.enqueue(previous["account"], settings, manifest["datasets"], run_id=followup_id)

    def current(self, account):
        if not self.path.is_file():
            return None
        with self.db() as db:
            return db.execute("SELECT * FROM runs WHERE account=? AND status IN (?,?,?,?)",
                              (account, *ACTIVE)).fetchone()

    def get(self, run_id):
        with self.db() as db:
            return db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()

    def status(self, run_id, status, *, detail="", due=0):
        with self.db(write=True) as db:
            db.execute("UPDATE runs SET status=?, detail=?, due=?, updated=? WHERE id=? AND status!='CANCELLED'",
                       (status, detail, due, self.clock(), run_id))

    @staticmethod
    def _stop_target(db, row):
        current = row["completed"] + 1
        opened = db.execute(
            "SELECT 1 FROM rounds WHERE run_id=? AND ordinal=? AND dataset IS NOT NULL AND complete=0",
            (row["id"], current),
        ).fetchone()
        return current if opened else row["completed"]

    @staticmethod
    def _finish_stop(db, run_id, now):
        db.execute("UPDATE run_stops SET effective_at=? WHERE run_id=? AND effective_at IS NULL", (now, run_id))
        db.execute("UPDATE runs SET status='CANCELLED',detail='',due=0,updated=? WHERE id=?", (now, run_id))
        db.execute("UPDATE auth SET status='cancelled',link_digest=NULL,revision=revision+1 "
                   "WHERE run_id=? AND status NOT IN ('verified','cancelled')", (run_id,))

    def cancel(self, db, run_id):
        row = db.execute("SELECT id,status,completed FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None or row["status"] not in ACTIVE:
            return
        now = self.clock()
        db.execute(
            "INSERT INTO run_stops(run_id,kind,target_ordinal,requested_at) VALUES(?,'now',?,?) "
            "ON CONFLICT(run_id) DO UPDATE SET kind='now',target_ordinal=excluded.target_ordinal,"
            "requested_at=excluded.requested_at",
            (run_id, self._stop_target(db, row), now),
        )
        self._finish_stop(db, run_id, now)

    def request_stop(self, account, run_id, *, after_round=False, continuous_only=False, kind=None):
        if kind is not None:
            after_round = normalize_stop_kind_to_db(kind) == "after_round"
        with self.db(write=True) as db:
            row = db.execute("SELECT * FROM runs WHERE id=? AND account=?", (run_id, account)).fetchone()
            if db.execute("SELECT 1 FROM katyusha_runs WHERE run_id=?", (run_id,)).fetchone():
                raise ValueError("Ca này thuộc Katyusha. Hãy dùng lệnh điều khiển của Katyusha.")
            if row is None or (continuous_only and json.loads(row["manifest"]).get("mode") != CONTINUOUS):
                raise ValueError("Ca đã đổi. Tải lại trang để xem ca hiện tại.")
            stop = db.execute("SELECT * FROM run_stops WHERE run_id=?", (run_id,)).fetchone()
            if stop is not None and (after_round or row["status"] not in ACTIVE):
                return dict(stop)
            if row["status"] not in ACTIVE:
                raise ValueError("Ca này đã kết thúc.")
            if after_round:
                now = self.clock()
                target = self._stop_target(db, row)
                db.execute("INSERT INTO run_stops(run_id,kind,target_ordinal,requested_at) VALUES(?,'after_round',?,?)",
                           (run_id, target, now))
                if target == row["completed"]:
                    self._finish_stop(db, run_id, now)
                else:
                    db.execute("UPDATE runs SET updated=? WHERE id=?", (now, run_id))
            else:
                self.cancel(db, run_id)
            return dict(db.execute("SELECT * FROM run_stops WHERE run_id=?", (run_id,)).fetchone())

    def coverage_skips(self, run_id):
        with self.db() as db:
            return dict(db.execute("SELECT dataset,checked_at FROM run_coverage_skips WHERE run_id=?", (run_id,)))

    def record_coverage(self, run_id, dataset, *, eligible):
        with self.db(write=True) as db:
            if eligible:
                db.execute("DELETE FROM run_coverage_skips WHERE run_id=? AND dataset=?", (run_id, dataset))
            else:
                db.execute("INSERT INTO run_coverage_skips VALUES(?,?,?) ON CONFLICT(run_id,dataset) "
                           "DO UPDATE SET checked_at=excluded.checked_at", (run_id, dataset, self.clock()))

    def round_record(self, run_id, ordinal):
        with self.db() as db:
            return db.execute("SELECT * FROM rounds WHERE run_id=? AND ordinal=?", (run_id, ordinal)).fetchone()

    def round_id(self, run_id, ordinal, dataset, *, require_running=False):
        with self.db(write=True) as db:
            if require_running:
                self._require_running(db, run_id, ordinal)
            db.execute("INSERT OR IGNORE INTO rounds(run_id,ordinal,worker_id,dataset) VALUES(?,?,?,?)",
                       (run_id, ordinal, uuid4().hex, dataset))
            db.execute("UPDATE rounds SET dataset=? WHERE run_id=? AND ordinal=? AND dataset IS NULL",
                       (dataset, run_id, ordinal))
            return db.execute("SELECT worker_id FROM rounds WHERE run_id=? AND ordinal=?",
                              (run_id, ordinal)).fetchone()["worker_id"]

    def phase(self, run_id, ordinal, phase, dataset=None):
        with self.db(write=True) as db:
            changed = db.execute(
                "UPDATE rounds SET phase=?,dataset=coalesce(?,dataset) WHERE run_id=? AND ordinal=? "
                "AND (phase IS NOT ? OR (? IS NOT NULL AND dataset IS NOT ?))",
                (phase, dataset, run_id, ordinal, phase, dataset, dataset),
            ).rowcount
            if changed:
                db.execute("UPDATE runs SET updated=? WHERE id=?", (self.clock(), run_id))

    def progress(self, run_id, ordinal, state=None, *, batch=None):
        with self.db(write=True) as db:
            row = db.execute("SELECT progress FROM rounds WHERE run_id=? AND ordinal=?",
                             (run_id, ordinal)).fetchone()
            snapshot = json.loads(row["progress"] or "{}") if row is not None else {}
            if state is not None:
                snapshot.update({name: state[name] for name in ("accepted", "completed", "active", "quota")})
                snapshot.update({name: state[name] for name in ("queued", "slots", "retry_at") if name in state})
                snapshot.update({name: state[name] for name in (
                    "verified", "native_failed", "timed_out", "late", "replay_blocked",
                    "pnl_pending", "pnl_timed_out", "waiting_slots",
                ) if name in state})
                if "reconcile" in state:
                    snapshot["reconcile"] = len(state["reconcile"])
            if batch is not None:
                name, completed, total = batch
                batches = snapshot.setdefault("batches", {})
                previous = batches.get(name)
                if previous and previous[1] == total:
                    completed = max(completed, previous[0])
                batches[name] = [completed, total]
            encoded = json.dumps(snapshot)
            changed = db.execute("UPDATE rounds SET progress=? WHERE run_id=? AND ordinal=? AND progress IS NOT ?",
                                 (encoded, run_id, ordinal, encoded)).rowcount
            if changed:
                db.execute("UPDATE runs SET updated=? WHERE id=?", (self.clock(), run_id))

    def round_ids(self, run_id, *, since=1):
        with self.db() as db:
            return {row["worker_id"] for row in db.execute(
                "SELECT worker_id FROM rounds WHERE run_id=? AND ordinal>=?", (run_id, since),
            )}

    def complete_round(self, run_id, ordinal, outcome=None):
        with self.db(write=True) as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None or row["completed"] + 1 != ordinal:
                raise RuntimeError("Run cursor did not match the completed round.")
            manifest = json.loads(row["manifest"])
            mode = campaign_mode(manifest.get("mode", FINITE))
            settings = manifest["settings"]
            total = settings.get("rounds", settings.get("planned_cycles", 1))
            if mode == FINITE and ordinal > total:
                raise RuntimeError("Finite run has no remaining rounds.")
            status = "COMPLETED" if mode == FINITE and ordinal == total else "READY"
            db.execute("UPDATE rounds SET complete=1 WHERE run_id=? AND ordinal=?", (run_id, ordinal))
            if outcome is not None:
                db.execute("INSERT INTO round_outcomes VALUES(?,?,?)", (run_id, ordinal, outcome))
            now = self.clock()
            if row["status"] == "CANCELLED":
                status = "CANCELLED"
            elif db.execute("SELECT 1 FROM run_stops WHERE run_id=? AND effective_at IS NULL AND target_ordinal<=?",
                            (run_id, ordinal)).fetchone():
                # Commit the cursor before publishing the stop. Both events share
                # this transaction, so observers see the same final ordinal.
                db.execute("UPDATE runs SET completed=?, updated=? WHERE id=?", (ordinal, now, run_id))
                self._finish_stop(db, run_id, now)
                return
            elif status == "READY" and row["status"] in ("WAITING_AUTH", "PAUSED"):
                status = row["status"]
            db.execute("UPDATE runs SET completed=?, status=?, updated=? WHERE id=?",
                       (ordinal, status, now, run_id))

    @staticmethod
    def _require_running(db, run_id, ordinal):
        row = db.execute("SELECT status,completed FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None or row["status"] != "RUNNING" or (ordinal is not None and ordinal != row["completed"] + 1):
            raise SimulationPaused("Run no longer grants new POST intents or rounds.", reason="STOPPED")

    @contextmanager
    def send_permission(self, run_id, ordinal=None):
        # Hold the run write transaction until the queue commits its intent.
        with self.db(write=True) as db:
            self._require_running(db, run_id, ordinal)
            yield

    def due_stopped_groups(self, account, *, linked=False, include_future=False):
        with self.db() as db:
            if not db.execute("SELECT 1 FROM run_stops JOIN runs ON runs.id=run_stops.run_id "
                              "WHERE account=? AND status='CANCELLED' AND effective_at IS NOT NULL LIMIT 1",
                              (account,)).fetchone():
                return ()
        due = due_receipt_rounds(self.path.parent, account, self.clock(), include_future=include_future)
        if not due:
            return ()
        worker_ids = set(due.values())
        marks = ",".join("?" for _ in worker_ids)
        with self.db() as db:
            stopped = {row[0] for row in db.execute(
                "SELECT rounds.worker_id FROM rounds JOIN runs ON runs.id=rounds.run_id "
                "JOIN run_stops ON run_stops.run_id=runs.id "
                f"WHERE runs.account=? AND runs.status='CANCELLED' AND rounds.worker_id IN ({marks}) "
                "AND run_stops.effective_at IS NOT NULL "
                "AND EXISTS(SELECT 1 FROM katyusha_runs WHERE run_id=runs.id)=?",
                (account, *worker_ids, int(linked)),
            )}
        return tuple(group for group, worker_id in due.items() if worker_id in stopped)

    def wait_auth(self, run_id):
        auth_id = uuid4().hex
        with self.db(write=True) as db:
            changed = db.execute(
                "UPDATE runs SET status='WAITING_AUTH',updated=? WHERE id=? AND status IN ('READY','RUNNING')",
                (self.clock(), run_id)).rowcount
            if changed:
                db.execute("INSERT OR IGNORE INTO auth(id,run_id,status) VALUES(?,?,'opening')", (auth_id, run_id))

    def auth(self, run_id):
        with self.db() as db:
            return db.execute(
                "SELECT * FROM auth WHERE run_id=? AND status NOT IN ('verified','cancelled')", (run_id,)
            ).fetchone()

    def command(self, auth):
        with self.db() as db:
            row = db.execute(
                "SELECT * FROM commands WHERE auth_id=? AND revision=? AND processed=0 ORDER BY rowid LIMIT 1",
                (auth["id"], auth["revision"])).fetchone()
            return row["kind"] if row else None

    def reserve_auth_attempt(self, auth, *, opening):
        # Persist retry and attempt before calling BRAIN, including if the process stops mid-request.
        column = "opens" if opening else "verifies"
        with self.db(write=True) as db:
            return bool(db.execute(
                f"UPDATE auth SET {column}={column}+1,due=? WHERE id=? AND revision=? "
                "AND status NOT IN ('verified','cancelled')",
                (self.clock() + COOLDOWN, auth["id"], auth["revision"]),
            ).rowcount)

    def defer_auth(self, auth, delay):
        with self.db(write=True) as db:
            db.execute(
                "UPDATE auth SET due=max(due,?) WHERE id=? AND revision=? "
                "AND status NOT IN ('verified','cancelled')",
                (self.clock() + delay, auth["id"], auth["revision"]),
            )

    def auth_result(self, auth, status, *, link, delay=0, opened=False):
        link_digest = fingerprint(link) if link else None
        with self.db(write=True) as db:
            changed = db.execute(
                "UPDATE auth SET status=?, due=?, link_digest=?, revision=revision+1, "
                "generation=generation+? "
                "WHERE id=? AND revision=? AND status NOT IN ('verified','cancelled')",
                (status, self.clock() + delay, link_digest, int(opened and link is not None),
                 auth["id"], auth["revision"]),
            ).rowcount
            if changed:
                db.execute("UPDATE commands SET processed=1 WHERE auth_id=? AND revision=?",
                           (auth["id"], auth["revision"]))
                if status == "verified":
                    db.execute("UPDATE runs SET status='READY',updated=? WHERE id=? AND status='WAITING_AUTH'",
                               (self.clock(), auth["run_id"]))


def telegram_pending(root, account):
    path = root / "telegram_runs.sqlite"
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT 1 FROM runs WHERE account=? AND status IN (?,?,?,?)",
                          (account, *ACTIVE)).fetchone() is not None




def telegram_progress_snapshot(root, account, run_id=None, *, active_only=False):
    """Read the saved run and its current round without starting a runner."""
    path = root / "telegram_runs.sqlite"
    if not path.is_file() or not account:
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if run_id:
            run = db.execute("SELECT * FROM runs WHERE account=? AND id=?", (account, run_id)).fetchone()
        else:
            run = db.execute("SELECT * FROM runs WHERE account=? "
                             "ORDER BY (status IN (?,?,?,?)) DESC, created DESC LIMIT 1",
                             (account, *ACTIVE)).fetchone()
        if run is None or (active_only and run["status"] not in ACTIVE):
            return None
        manifest = json.loads(run["manifest"])
        mode = campaign_mode(manifest.get("mode", FINITE))
        settings = manifest["settings"]
        total = settings.get("rounds", settings.get("planned_cycles", 1))
        terminal = run["status"] not in ACTIVE
        stop = None
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "run_stops" in tables:
            stop = db.execute("SELECT * FROM run_stops WHERE run_id=?", (run["id"],)).fetchone()
        outcomes = dict(db.execute("SELECT ordinal,outcome FROM round_outcomes WHERE run_id=?", (run["id"],))) \
            if "round_outcomes" in tables else {}
        round_evidence = [{**r, "outcome": outcomes.get(r["ordinal"])} for r in db.execute(
            "SELECT ordinal,worker_id,dataset,complete FROM rounds WHERE run_id=? AND dataset IS NOT NULL ORDER BY ordinal",
            (run["id"],),
        )]
        coverage_skips = [dict(r) for r in db.execute(
            "SELECT dataset,checked_at FROM run_coverage_skips WHERE run_id=? ORDER BY dataset", (run["id"],),
        )] if "run_coverage_skips" in tables else []
        ordinal = run["completed"] + 1 if mode == CONTINUOUS else min(run["completed"] + 1, total)
        if stop is not None and stop["effective_at"] is not None and stop["target_ordinal"]:
            ordinal = stop["target_ordinal"]
        detail = db.execute("SELECT worker_id,dataset,phase,progress FROM rounds WHERE run_id=? AND ordinal=?",
                            (run["id"], ordinal)).fetchone()
        if mode == CONTINUOUS and terminal and detail is None and run["completed"]:
            ordinal = run["completed"]
            detail = db.execute("SELECT worker_id,dataset,phase,progress FROM rounds WHERE run_id=? AND ordinal=?",
                                (run["id"], ordinal)).fetchone()
        cycle, cycle_ordinal = cycle_position(ordinal, total) if mode == CONTINUOUS else (1, ordinal)
        auth = db.execute("SELECT status,due FROM auth WHERE run_id=? AND status NOT IN ('verified','cancelled')",
                          (run["id"],)).fetchone() if run["status"] == "WAITING_AUTH" else None
    progress = json.loads(detail["progress"]) if detail and detail["progress"] else {}
    batches = progress.pop("batches", {})
    simulations, queue = round_simulation_progress(root, account, detail["worker_id"]) if detail else ({}, {})
    if queue:
        queue["slots"] = settings.get("concurrency", SLOTS)
        queue["waiting_slots"] = bool(queue["queued"] and queue["active"] >= queue["slots"])
    else:
        queue = progress
    return {
        "run_id": run["id"], "run_kind": manifest_run_kind(manifest), "status": run["status"], "reason": run["detail"],
        "terminal": terminal, "ordinal": ordinal, "rounds": total, "completed": run["completed"],
        "mode": mode, "cycle": cycle, "cycle_ordinal": cycle_ordinal,
        "stop": dict(stop) if stop is not None else None,
        "round_evidence": round_evidence, "coverage_skips": coverage_skips,
        "manifest_settings": settings, "manifest_datasets": manifest["datasets"],
        "cycle_completed": run["completed"] - (cycle - 1) * total,
        "runner_present": run["status"] in ACTIVE and runner_is_present(root, account),
        "auth_status": auth["status"] if auth else None,
        "auth_retry_at": auth["due"] if auth else 0,
        "dataset": detail["dataset"] if detail else None,
        "phase": detail["phase"] if detail else None,
        "queue": queue, "batches": batches, "simulations": simulations,
        "mutation_budget": settings.get("probe_batch_size", 2) if settings.get("mutations_enabled") else 0,
        "pruning_budget": PRUNING_LIMIT if settings.get("pruning_enabled") else 0,
        "created": run["created"], "updated": run["updated"], "retry_at": run["due"],
    }


class RoundProgress:
    def __init__(self, state, run_id, ordinal):
        self.state, self.run_id, self.ordinal = state, run_id, ordinal
        self._batches = {}
        self._lock = Lock()

    def phase(self, phase, *, dataset=None):
        self.state.phase(self.run_id, self.ordinal, phase, dataset)

    def begin_batch(self, batch, total):
        self.phase({"terms": "Đang phân tích term", "candidates": "Đang kiểm tra ứng viên",
                    "mutations": "Đang kiểm tra mutation", PRUNING: "Đang kiểm tra bản rút term"}[batch])
        with self._lock:
            self._batches[batch] = (0, total)
            self.state.progress(self.run_id, self.ordinal, batch=(batch, 0, total))

    def advance(self, batch):
        with self._lock:
            completed, total = self._batches[batch]
            completed += 1
            self._batches[batch] = (completed, total)
            self.state.progress(self.run_id, self.ordinal, batch=(batch, completed, total))

    def queue_state(self, state):
        self.state.progress(self.run_id, self.ordinal, state)


def _eligible_dataset(state, run_id, instance):
    checked = state.coverage_skips(run_id)
    ordered = instance.niche["datasets"]
    start = instance.niche["idx"]
    for dataset in ordered[start:] + ordered[:start]:
        if checked.get(dataset, -math.inf) + COVERAGE_RECHECK > state.clock():
            continue
        try:
            fields = instance._fields(dataset, refresh=True)
        except (SessionGone, BrainUnavailable):
            raise
        except (RuntimeError, ValueError) as error:
            raise SimulationPaused("Chưa xác minh được catalog field.", reason="WAITING_CATALOG",
                                   retry_at=state.clock() + COOLDOWN) from error
        state.record_coverage(run_id, dataset, eligible=bool(fields))
        if fields:
            return dataset, fields
        checked[dataset] = state.clock()
    raise SimulationPaused("Chưa có dataset có field đạt coverage.", reason="WAITING_COVERAGE",
                           retry_at=min(checked.values()) + COVERAGE_RECHECK)


def worker_step(state, row, client, *, sleep=time.sleep):
    from . import memetic, notebook_app, worker
    from .benchmark_native import native_pending

    if fingerprint(row["manifest"]) != row["digest"] or client.account != row["account"]:
        raise RuntimeError("Runner manifest or BRAIN account mismatch.")
    manifest = json.loads(row["manifest"])
    binding = state.binding(row["id"])
    if (manifest.get("run_kind", "regular") != "regular" or
            (binding and (binding["owner"] != client.account or binding["controller"] != "katyusha" or
                          binding["config_digest"] != row["digest"] or binding["schema_version"] != 1 or getattr(client, "run_id", None) != row["id"])) or
            (not binding and getattr(client, "katyusha_regular", False))):
        raise PermissionError("Unauthorized Regular controller")
    config = notebook_app.Settings.from_saved(manifest["settings"])
    config.validate()
    ordinal = row["completed"] + 1
    mode = campaign_mode(manifest.get("mode", FINITE))
    cycle, _ = cycle_position(ordinal, config.rounds)
    first_budget_round = (cycle - 1) * config.rounds + 1 if mode == CONTINUOUS else 1
    progress = RoundProgress(state, row["id"], ordinal)
    try:
        with account_lock(worker.RUNS, client.account):
            if native_pending(client.account):
                raise SimulationPaused("Benchmark còn nhóm đang xử lý.", reason="ACCOUNT_BUSY")
            instance = notebook_app.make_worker(client, config, manifest["datasets"], progress=progress,
                                                operator_names=client.regular_operators())
            if binding:
                with state.db(write=True) as db:
                    db.execute("INSERT OR IGNORE INTO katyusha_profiles VALUES (?,?)", (row["id"], instance.name))
            with FileLock(str(instance.dir / "notebook.lock"), timeout=0):
                pinned = state.round_record(row["id"], ordinal)
                completed = instance.state.get("completed_run")
                if pinned and pinned["worker_id"] == completed:
                    # The worker committed its files before the runner committed the SQL cursor.
                    state.complete_round(row["id"], ordinal, instance.state.get("completed_run_outcome"))
                    return
                checkpoint = instance._read("round_pending.json", None)
                dataset = pinned["dataset"] if pinned else None
                if checkpoint and checkpoint["id"] != completed:
                    if pinned is None or checkpoint["id"] != pinned["worker_id"]:
                        raise SimulationPaused("Profil còn checkpoint của ca khác. Tiếp tục ca cũ trước.")
                    if dataset is not None and dataset != checkpoint["dataset"]:
                        raise SimulationPaused("Dataset của checkpoint không khớp ca đã lưu.")
                    dataset = checkpoint["dataset"]
                catalog = None
                if dataset is None:
                    dataset, catalog = _eligible_dataset(state, row["id"], instance)
                if dataset not in instance.niche["datasets"]:
                    raise SimulationPaused("Dataset đã lưu không thuộc profil của ca.")
                instance.niche["idx"] = instance.state["dataset_idx"] = instance.niche["datasets"].index(dataset)
                round_id = state.round_id(row["id"], ordinal, dataset, require_running=True)
                memetic.SR_PICK, memetic.FIT_PICK = notebook_app.DEFAULT_SR, notebook_app.DEFAULT_FIT
                instance.queue = SimulationQueue(
                    worker.RUNS, client, instance.name, slots=config.concurrency, reuse=True,
                    clock=state.clock, sleep=sleep,
                    permit=lambda: state.send_permission(row["id"], ordinal),
                    run_rounds=state.round_ids(row["id"], since=first_budget_round),
                    alpha_limit=row["limit_alpha"],
                    phase_limits=phase_alpha_limits(config.seeds, config.mutation_size, config.control_size,
                                                    pruning_size=config.pruning_size,
                                                    candidate_limit=config.candidate_limit),
                )
                instance.batch_size = config.probe_batch_size
                try:
                    if pinned is not None:
                        instance.queue.record_resumed_receipts(round_id)
                    outcome = instance.round(round_id=round_id, catalog=catalog)
                    state.complete_round(row["id"], ordinal, outcome)
                finally:
                    instance.queue.close()
    except Timeout:
        raise SimulationPaused("Tài khoản hoặc profil đang được dùng.", reason="ACCOUNT_BUSY",
                               retry_at=state.clock() + 5) from None


class Runner:
    def __init__(self, state, brain, *, account, step):
        self.state, self.brain, self.account, self.step = state, brain, account, step
        self._stopped_retry_at = 0

    def _poll_stopped(self):
        if self._stopped_retry_at > self.state.clock():
            return
        groups = self.state.due_stopped_groups(self.account)
        if not groups:
            return
        root = self.state.path.parent
        try:
            with account_lock(root, self.account):
                if self.state.current(self.account) is not None:
                    return
                refresh = getattr(self.brain, "refresh_saved", None)
                if self.brain.client is None and refresh is not None:
                    outcome = refresh()
                    if outcome and outcome[0] == "rate":
                        self._stopped_retry_at = self.state.clock() + max(outcome[1], COOLDOWN)
                        return
                client = self.brain.client
                if client is not None and client.account == self.account:
                    with closing(SimulationQueue(root, client, "", clock=self.state.clock)) as queue:
                        queue.read_stopped_receipts(groups)
        except Timeout:
            return
        except SessionGone:
            self.brain.clear()
            self._stopped_retry_at = self.state.clock() + COOLDOWN

    def tick(self):
        row = self.state.current(self.account)
        if row is not None and self.state.binding(row["id"]):
            return  # A linked Katyusha job never invokes the standalone login flow.
        if row is None:
            if self.brain.link:
                self.brain.clear()
            self._poll_stopped()
            return
        if row["status"] == "WAITING_AUTH":
            self._auth_tick(row)
            return
        if row["status"] == "PAUSED" and (not row["due"] or row["due"] > self.state.clock()):
            return
        client = self.brain.client
        if client is None:
            self.state.status(row["id"], "READY")
            self.state.wait_auth(row["id"])
            self._auth_tick(row)
            return
        if client.account != self.account:
            self.state.status(row["id"], "PAUSED", detail="ACCESS_BLOCKED")
            return
        self.state.status(row["id"], "RUNNING")
        try:
            self.step(row, client)
        except SessionGone as error:
            self.brain.clear()
            if error.status == 403:
                self.state.status(row["id"], "PAUSED", detail="ACCESS_BLOCKED")
                return
            self.state.wait_auth(row["id"])
            self._auth_tick(row)
        except BrainUnavailable:
            self.state.status(row["id"], "PAUSED", detail="WAITING_NETWORK", due=self.state.clock() + COOLDOWN)
        except sqlite3.OperationalError as error:
            code = sqlite_lock_code(error)
            if code is None:
                raise
            log.warning("Local SQLite contention: %s; run=%s; resume saved round after %ss",
                        code, row["id"][:12], LOCAL_SQLITE_RETRY_SECONDS)
            self.state.status(row["id"], "PAUSED", detail="LOCAL_SQLITE_BUSY",
                              due=self.state.clock() + LOCAL_SQLITE_RETRY_SECONDS)
        except SimulationPaused as error:
            status = "BUDGET_EXHAUSTED" if error.reason == "BUDGET_EXHAUSTED" else "PAUSED"
            self.state.status(row["id"], status, detail=error.reason, due=error.retry_at)

    def _auth_tick(self, row):
        auth = self.state.auth(row["id"])
        if auth is None:
            return
        if self.state.clock() < auth["due"]:
            return
        action = self.state.command(auth)
        opened = auth["status"] == "opening" or action == "resend"
        if opened:
            if auth["opens"] < 3:
                if not self.state.reserve_auth_attempt(auth, opening=True):
                    return
                outcome, delay = self.brain.open()
                if action == "resend" and outcome in {"pending", "rate"} and (self.brain.link or outcome == "rate"):
                    delay = max(delay, COOLDOWN)
            else:
                outcome, delay = "local", 0
        elif action == "verify" and auth["verifies"] < 5:
            if not self.state.reserve_auth_attempt(auth, opening=False):
                return
            outcome, delay = self.brain.confirm()
            delay = max(delay, COOLDOWN) if outcome in {"pending", "expired", "rate"} else delay
        elif action == "verify":
            outcome, delay = "local", 0
        else:
            if auth["status"] == "cancel_prompt":
                return
            refresh = getattr(self.brain, "refresh_saved", None)
            resolved = refresh() if refresh else None
            if resolved and resolved[0] == "rate":
                self.state.defer_auth(auth, max(resolved[1], COOLDOWN))
                return
            if getattr(self.brain.client, "account", None) == self.account:
                outcome, delay = "verified", 0
            elif (auth["status"] == "pending" and auth["link_digest"] and not self.brain.link):
                outcome, delay = "expired", 0
            else:
                return
        if outcome == "verified" and getattr(self.brain.client, "account", None) != self.account:
            self.brain.clear()
            outcome = "denied"
        if outcome in {"denied", "local", "expired"}:
            self.brain.clear()
        link = self.brain.link if outcome not in {"verified", "denied", "local", "expired"} else None
        self.state.auth_result(auth, outcome, link=link, delay=delay, opened=opened)


class _TelegramTestAuth:
    """In-memory identity for the test card, with no BRAIN transport."""
    link = None
    client = None

    def __init__(self, account):
        self.account = account

    def open(self):
        return "pending", 0

    def confirm(self):
        self.client = SimpleNamespace(account=self.account)
        return "verified", 0

    def clear(self):
        self.client = None


def make_telegram_test_runner(state, config):
    account = telegram_test_account(config)
    brain = _TelegramTestAuth(account)

    def complete_test_round(row, _client):
        state.complete_round(row["id"], row["completed"] + 1)
        # Simulate a second expiry so the operator can verify, then cancel.
        brain.clear()

    return Runner(state, brain, account=account, step=complete_test_round)
