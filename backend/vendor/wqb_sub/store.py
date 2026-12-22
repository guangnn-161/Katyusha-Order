"""Durable local queue and catalog cache, with conservative POST recovery."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Callable


ACTIVE_STATES = frozenset({"QUEUED", "SUBMITTING", "POLLING", "FETCHING_RESULT"})
TERMINAL_STATES = frozenset({"COMPLETED", "FAILED", "CANCELLED"})
STATES = ACTIVE_STATES | TERMINAL_STATES | {"AUTH_REQUIRED", "PAUSED", "AMBIGUOUS"}
ERROR_HISTORY_LIMIT = 100


def canonical_json(value: Any) -> str:
    """Hash every submitted field; dict ordering never changes identity."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


class Store:
    def __init__(self, db_path: Path | str, *, clock: Callable[[], float] = time.time):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL,
                    next_poll_at REAL NOT NULL,
                    created_at REAL NOT NULL,
                    lease_owner TEXT,
                    lease_expires_at REAL,
                    document TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS jobs_ready
                    ON jobs(status, next_poll_at, created_at);
                CREATE TABLE IF NOT EXISTS catalog_cache (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    cached_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
            """)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @contextmanager
    def _transaction(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _read(conn: sqlite3.Connection, job_id: str) -> dict:
        row = conn.execute("SELECT document FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        return json.loads(row["document"])

    @staticmethod
    def _write(conn: sqlite3.Connection, job: dict) -> None:
        job["errors"] = job.get("errors", [])[-ERROR_HISTORY_LIMIT:]
        conn.execute("""UPDATE jobs SET status=?, next_poll_at=?, lease_owner=?,
                        lease_expires_at=?, document=? WHERE id=?""",
                     (job["status"], job.get("next_poll_at", 0), job.get("lease_owner"),
                      job.get("lease_expires_at"), canonical_json(job), job["id"]))

    def enqueue(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("Simulation payload must be a JSON object")
        encoded = canonical_json(payload)
        frozen = json.loads(encoded)
        fingerprint = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        now = self.clock()
        with self._transaction() as conn:
            existing = conn.execute("SELECT document FROM jobs WHERE fingerprint=?",
                                    (fingerprint,)).fetchone()
            if existing:
                result = json.loads(existing["document"])
                result["deduplicated"] = True
                return result
            job = {
                "id": str(uuid.uuid4()), "fingerprint": fingerprint,
                "status": "QUEUED", "payload": frozen,
                "settings": frozen.get("settings", {}), "type": frozen.get("type"),
                "expression": frozen.get("regular"), "simulation_url": None,
                "alpha_id": None, "result": None, "metrics": None,
                "metrics_by_period": None, "remote_settings": None,
                "settings_match": None, "settings_differences": [],
                "simulation_response": None, "error": None, "errors": [],
                "attempts": {"submit": 0, "poll": 0, "result": 0},
                "consecutive_transient_failures": 0,
                "resume_status": None, "created_at": now, "updated_at": now,
                "completed_at": None, "next_poll_at": now,
                "lease_owner": None, "lease_expires_at": None,
            }
            conn.execute("""INSERT INTO jobs
                (id,fingerprint,status,next_poll_at,created_at,document)
                VALUES (?,?,?,?,?,?)""",
                         (job["id"], fingerprint, job["status"], now, now, canonical_json(job)))
            job["deduplicated"] = False
            return job

    def get_job(self, job_id: str) -> dict:
        with closing(self._connect()) as conn:
            return self._read(conn, job_id)

    def list_jobs(self, status: str | None = None, limit: int = 50, offset: int = 0) -> dict:
        if isinstance(limit, bool) or not 1 <= limit <= 1000 or offset < 0:
            raise ValueError("limit must be 1..1000 and offset must be nonnegative")
        if status is not None and status not in STATES:
            raise ValueError(f"Unknown job status: {status}")
        where = " WHERE status=?" if status else ""
        params = [status] if status else []
        with closing(self._connect()) as conn:
            total = conn.execute("SELECT COUNT(*) FROM jobs" + where, params).fetchone()[0]
            rows = conn.execute("SELECT document FROM jobs" + where +
                " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?", [*params, limit, offset])
            items = [json.loads(row["document"]) for row in rows]
        return {"items": items, "total": total, "limit": limit, "offset": offset,
                "next_offset": offset + len(items) if offset + len(items) < total else None}

    def update_job(self, job_id: str, **fields) -> dict:
        protected = {"id", "fingerprint", "payload", "settings", "created_at"}
        if protected.intersection(fields):
            raise ValueError("Original simulation payload, settings and identity are immutable")
        if "status" in fields and fields["status"] not in STATES:
            raise ValueError(f"Unknown job status: {fields['status']}")
        with self._transaction() as conn:
            job = self._read(conn, job_id)
            job.update(fields)
            job["updated_at"] = self.clock()
            self._write(conn, job)
            return job

    def cancel_job(self, job_id: str) -> dict:
        """Stop local work. This does not cancel a remote simulation already sent."""
        with self._transaction() as conn:
            job = self._read(conn, job_id)
            if job["status"] in TERMINAL_STATES:
                return job
            job.update(status="CANCELLED", resume_status=None,
                       updated_at=self.clock(), completed_at=self.clock())
            # An in-flight POST may still return a useful receipt. Keep ownership
            # until record_submission records it without reactivating this job.
            if job.get("lease_owner") is None or job.get("simulation_url"):
                job.update(lease_owner=None, lease_expires_at=None)
            self._write(conn, job)
            return job

    def resume_job(self, job_id: str) -> dict:
        with self._transaction() as conn:
            job = self._read(conn, job_id)
            if job["status"] == "AMBIGUOUS":
                raise ValueError("Submission outcome is unknown; attach a verified simulation receipt")
            if job["status"] not in {"AUTH_REQUIRED", "PAUSED"}:
                raise ValueError("Only AUTH_REQUIRED or PAUSED jobs can be resumed")
            status = job.get("resume_status")
            if job.get("alpha_id"):
                status = "FETCHING_RESULT"
            elif job.get("simulation_url"):
                status = "POLLING"
            elif status == "SUBMITTING":
                raise ValueError("An uncertain POST cannot be automatically resubmitted")
            if status not in {"QUEUED", "POLLING", "FETCHING_RESULT"}:
                raise ValueError("Job has no safe resume state")
            job.update(status=status, resume_status=None, error=None,
                       next_poll_at=self.clock(), updated_at=self.clock(),
                       consecutive_transient_failures=0,
                       lease_owner=None, lease_expires_at=None)
            self._write(conn, job)
            return job

    def attach_receipt(self, job_id: str, simulation_url: str) -> dict:
        # Defense in depth: the adapter also revalidates every authenticated URL.
        from urllib.parse import urlsplit
        try:
            parsed = urlsplit(simulation_url)
            valid = (parsed.scheme == "https" and parsed.hostname == "api.worldquantbrain.com"
                     and parsed.port in (None, 443) and parsed.username is None
                     and parsed.password is None and parsed.path.startswith("/simulations/")
                     and len(parsed.path) > len("/simulations/")
                     and not parsed.query and not parsed.fragment
                     and "\\" not in simulation_url
                     and not any(ord(c) < 33 or ord(c) == 127 for c in simulation_url))
        except (TypeError, ValueError):
            valid = False
        if not valid:
            raise ValueError("Receipt must be a same-origin HTTPS BRAIN simulation URL without query or fragment")
        with self._transaction() as conn:
            job = self._read(conn, job_id)
            if job["status"] != "AMBIGUOUS":
                raise ValueError("A receipt can only be attached to an AMBIGUOUS job")
            job.update(status="POLLING", simulation_url=simulation_url, error=None,
                       resume_status=None, next_poll_at=self.clock(), updated_at=self.clock(),
                       consecutive_transient_failures=0,
                       lease_owner=None, lease_expires_at=None)
            self._write(conn, job)
            return job

    def claim_ready(self, *, limit: int = 10, worker_id: str,
                    lease_seconds: float = 300, exclude_ids: tuple[str, ...] = ()) -> list[dict]:
        """Claim atomically across processes; expired POSTs never enter the queue."""
        if not 1 <= limit <= 1000 or not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("A positive lease and limit 1..1000 are required")
        now = self.clock()
        with self._transaction() as conn:
            expired = conn.execute("""SELECT document FROM jobs WHERE status='SUBMITTING'
                AND (lease_expires_at IS NULL OR lease_expires_at<=?)""", (now,)).fetchall()
            for row in expired:
                job = json.loads(row["document"])
                err = {"code": "SUBMISSION_UNCERTAIN", "message":
                       "Worker stopped before persisting the POST outcome; attach a verified receipt.",
                       "at": now}
                job.update(status="AMBIGUOUS", error=err, resume_status=None,
                           lease_owner=None, lease_expires_at=None, updated_at=now)
                job["errors"].append(err)
                self._write(conn, job)
            exclusions = "" if not exclude_ids else " AND id NOT IN (" + ",".join("?" for _ in exclude_ids) + ")"
            rows = conn.execute("""SELECT document FROM jobs
                WHERE status IN ('QUEUED','POLLING','FETCHING_RESULT')
                  AND next_poll_at<=? AND (lease_owner IS NULL OR lease_expires_at<=?)
                """ + exclusions + " ORDER BY next_poll_at, created_at, id LIMIT ?",
                (now, now, *exclude_ids, limit)).fetchall()
            claimed = []
            for row in rows:
                job = json.loads(row["document"])
                if job["status"] == "QUEUED":
                    # Receipts always take precedence over a stale queue marker.
                    job["status"] = "POLLING" if job.get("simulation_url") else "SUBMITTING"
                job.update(lease_owner=worker_id, lease_expires_at=now + lease_seconds,
                           updated_at=now)
                stage = {"SUBMITTING": "submit", "POLLING": "poll",
                         "FETCHING_RESULT": "result"}[job["status"]]
                job["attempts"][stage] += 1
                self._write(conn, job)
                claimed.append(job)
            return claimed

    def finish_claim(self, job_id: str, worker_id: str, **fields) -> dict:
        """A stale worker cannot overwrite a newer polling claim or cancellation."""
        with self._transaction() as conn:
            job = self._read(conn, job_id)
            if job.get("lease_owner") != worker_id or job["status"] == "CANCELLED":
                return job
            job.update(fields)
            job.update(lease_owner=None, lease_expires_at=None, updated_at=self.clock())
            self._write(conn, job)
            return job

    def record_submission(self, job_id: str, worker_id: str, simulation_url: str) -> dict:
        """Persist the receipt before any further remote request."""
        with self._transaction() as conn:
            job = self._read(conn, job_id)
            owns_claim = job.get("lease_owner") == worker_id
            expired_unknown = job["status"] == "AMBIGUOUS" and not job.get("simulation_url")
            if not owns_claim and not expired_unknown:
                return job
            if job["status"] != "CANCELLED":
                job["status"] = "POLLING"
                job["error"] = None
            job.update(simulation_url=simulation_url, next_poll_at=self.clock(),
                       consecutive_transient_failures=0,
                       lease_owner=None, lease_expires_at=None, updated_at=self.clock())
            self._write(conn, job)
            return job

    def cache_get(self, key: str) -> dict | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM catalog_cache WHERE key=?", (key,)).fetchone()
            if row is None or row["expires_at"] <= self.clock():
                return None
            return {"value": json.loads(row["value"]), "cached_at": row["cached_at"],
                    "expires_at": row["expires_at"]}

    def cache_put(self, key: str, value: Any, ttl: float = 3600) -> dict:
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("Cache ttl must be positive and finite")
        now = self.clock()
        with self._transaction() as conn:
            conn.execute("""INSERT INTO catalog_cache(key,value,cached_at,expires_at)
                VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                cached_at=excluded.cached_at, expires_at=excluded.expires_at""",
                         (key, canonical_json(value), now, now + ttl))
        return {"value": value, "cached_at": now, "expires_at": now + ttl}
