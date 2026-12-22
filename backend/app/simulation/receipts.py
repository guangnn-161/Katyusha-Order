"""Durable, account-bound intents and receipts for Regular simulation.

Commit the intent *before* the only allowed POST. A timeout is not permission
to resend. Transactions end before network I/O, including child lookups.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import re
import sqlite3
import time
from urllib.parse import urlsplit
import uuid

import requests

from app.core.config import get_settings


class Conflict(RuntimeError):
    pass


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


@dataclass(frozen=True)
class Run:
    owner: str
    job: str
    local_only: bool = False
    item_id: str = ""


current: ContextVar[Run | None] = ContextVar("simulation_run", default=None)


@contextmanager
def transaction():
    path = get_settings().data_dir / "simulation_receipts.sqlite"
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS requests(
            owner TEXT, key TEXT, fingerprint TEXT, job TEXT, created REAL,
            PRIMARY KEY(owner,key))""")
        db.execute("""CREATE TABLE IF NOT EXISTS batches(
            id TEXT PRIMARY KEY, owner TEXT, job TEXT, status TEXT, parent TEXT,
            detail TEXT, created REAL, updated REAL, manifest TEXT, item TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS children(
            owner TEXT, job TEXT, fingerprint TEXT, batch TEXT, ordinal INTEGER,
            simulation TEXT, alpha TEXT, status TEXT, detail TEXT, unresolved INTEGER,
            PRIMARY KEY(owner,job,fingerprint), UNIQUE(batch,ordinal))""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS in_flight
                      ON children(owner,fingerprint) WHERE unresolved=1""")
        db.execute("""CREATE TABLE IF NOT EXISTS observed(
            batch TEXT, simulation TEXT, PRIMARY KEY(batch,simulation))""")
        db.execute("CREATE INDEX IF NOT EXISTS by_job ON batches(owner,job)")
        yield db


def claim(owner, key, payload, item_ids=()):
    """Replay the original job on a lost response. Never silently reuse a changed key."""
    if not owner:
        raise Conflict("Không xác minh được tài khoản cho ca mô phỏng.")
    fingerprint = digest(payload)
    keys = ["request:" + (key or fingerprint)] + ["item:" + i for i in item_ids]
    if len(set(keys)) != len(keys):
        raise Conflict("Trùng mã mục trong hàng đợi.")
    with transaction() as db:
        found = [db.execute("SELECT fingerprint, job FROM requests WHERE owner=? AND key=?",
                            (owner, k)).fetchone() for k in keys]
        if any(found):
            old = next(row for row in found if row)
            if old["fingerprint"] != fingerprint or any(
                    not row or row["job"] != old["job"] for row in found[1:]):
                raise Conflict(f"Mục đã giao cho ca {old['job']}. Đối soát ca đó trước.")
            return old["job"], False
        job = uuid.uuid4().hex[:12]
        db.executemany("INSERT INTO requests VALUES(?,?,?,?,?)",
                       [(owner, k, fingerprint, job, time.time()) for k in keys])
        return job, True


def _identifier(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,160}", value) else None


def _brief(message):
    text = str(message or "").splitlines()[0] if message else ""
    if re.search(r"(?i)bearer|authorization|token|password|cookie|https?://|api.?key", text):
        return "Remote error (sensitive details omitted)"
    return text[:300]


def identity(payload):
    return digest([payload["type"], payload["settings"],
                   re.sub(r"\s+", "", payload["regular"]).lower()])


def tracked_markers(owner, pending):
    """Only an exact batch with a complete, owner-bound ledger can narrow an account lock."""
    found = {}
    path = get_settings().data_dir / "simulation_receipts.sqlite"
    if not pending or not path.is_file():
        return found
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        for marker in pending:
            if marker.is_symlink() or marker.stat().st_size != 32:
                continue
            batch_id = marker.read_bytes()
            if not re.fullmatch(b"[0-9a-f]{32}", batch_id):
                continue
            batch_id = batch_id.decode("ascii")
            row = db.execute("SELECT job,manifest FROM batches WHERE owner=? AND id=?",
                             (owner, batch_id)).fetchone()
            if not row:
                continue
            job, manifest = row
            payload = json.loads(manifest)
            if not payload or digest(payload) != marker.stem:
                continue
            expected = [identity(p) for p in payload]
            rows = db.execute("SELECT ordinal,fingerprint,unresolved FROM children "
                              "WHERE batch=? AND owner=? AND job=? ORDER BY ordinal",
                              (batch_id, owner, job)).fetchall()
            if ([(i, fp) for i, fp, _ in rows] == list(enumerate(expected))
                    and all(flag in (0, 1) for _, _, flag in rows)):
                found[marker] = {fp for _, fp, flag in rows if flag}
    return found


def history(owner, job):
    with transaction() as db:
        result = []
        for row in db.execute("""SELECT id,status,parent,detail,created,updated,manifest,item FROM batches
                                 WHERE owner=? AND job=? ORDER BY created""", (owner, job)):
            cells = db.execute("""SELECT ordinal,fingerprint,simulation,alpha,status,detail,unresolved
                                  FROM children WHERE batch=? ORDER BY ordinal""", (row["id"],))
            observed = db.execute("SELECT simulation FROM observed WHERE batch=?", (row["id"],))
            record = dict(row)
            manifest = json.loads(record.pop("manifest"))
            result.append({**record, "children": [{**dict(cell), "request": manifest[cell["ordinal"]]} for cell in cells],
                           "observed": [entry[0] for entry in observed]})
        return result


TERMINAL_ERROR = {"ERROR", "FAILED", "FAILURE", "CANCELLED", "CANCELED", "REJECTED"}


def summary(owner, job):
    rows = history(owner, job)
    cells = [c for row in rows for c in row["children"]]
    return {
        "batches": len(rows), "parent_errors": sum(row["status"] in TERMINAL_ERROR for row in rows),
        "parents": sum(bool(row["parent"]) for row in rows),
        "children": sum(bool(c["simulation"]) for c in cells),
        "confirmed": sum(bool(c["alpha"]) for c in cells),
        "rejected": sum(c["status"] == "CHILD_REJECTED" for c in cells),
        "unresolved": sum(c["unresolved"] for c in cells),
    }


def reconcile(owner, job, session):
    """One observation per pending receipt. Never reconstruct or resubmit a request."""
    import ace_lib as ace

    def observe(sim):
        if not _identifier(sim):
            return {}
        try:
            response = session.get(ace.brain_api_url + "/simulations/" + sim,
                                   timeout=(10, 25), allow_redirects=False)
            if response.status_code == 200:
                data = response.json()
                if isinstance(data, dict) and data.get("id", sim) == sim:
                    return data
        except (requests.RequestException, ValueError):
            pass
        return {}

    for row in history(owner, job):
        cells = row["children"]
        if not row["parent"] or not any(c["unresolved"] for c in cells):
            continue
        dispatch = Dispatch(Run(owner, job))
        dispatch.id = row["id"]
        if len(cells) > 1 and not any(c["simulation"] for c in cells):
            data = observe(row["parent"])
            status = str(data.get("status") or "").upper()
            raw = data.get("children") or []
            if not isinstance(raw, list):
                continue
            dispatch.observe(raw)
            ids = [_identifier(c.get("id") if isinstance(c, dict) else c) for c in raw]
            if (status not in TERMINAL_ERROR | {"COMPLETE", "COMPLETED", "DONE", "SUCCESS", "FINISHED", ""}
                    or len(ids) != len(cells) or not all(ids) or len(set(ids)) != len(ids)):
                if status in TERMINAL_ERROR:
                    dispatch.parent(status, detail=data.get("message") or row["detail"])
                continue
            dispatch.parent(status or "COMPLETE", detail=data.get("message") or row["detail"], children=ids)
            for cell, sim in zip(cells, ids):
                cell["simulation"] = sim
        for cell in cells:
            if not cell["unresolved"]:
                continue
            sim = cell["simulation"] or (row["parent"] if len(cells) == 1 else None)
            data = observe(sim)
            if not data or (isinstance(data.get("regular"), str) and
                            data["regular"].strip() != cell["request"]["regular"].strip()):
                continue
            aid = _identifier(data.get("alpha"))
            rejected = str(data.get("status", "")).upper() in TERMINAL_ERROR
            if not aid and not rejected:
                continue
            state = "COMPLETE" if aid else "CHILD_REJECTED"
            if len(cells) == 1:
                dispatch.parent(state, children=[sim], detail=data.get("message"))
            dispatch.child(cell["ordinal"], state, alpha=aid, detail=data.get("message"), unresolved=False)
    return history(owner, job)


def _post_once(s, url, payload):
    # Borrow only the prepared authentication. The vendor adapter retries POST.
    prepared = s.prepare_request(requests.Request("POST", url, json=payload))
    options = s.merge_environment_settings(url, {}, False, None, None)
    with requests.Session() as transport:
        return transport.send(prepared, timeout=(15, 90), allow_redirects=False, **options)


class Dispatch:
    def __init__(self, run: Run):
        self.run = run
        self.id = uuid.uuid4().hex
        self.sent = False

    def _reserve(self, batch):
        if self.run.local_only or not self.run.owner:
            raise Conflict("Không được gửi BRAIN khi chỉ đọc cache hoặc chưa xác minh tài khoản.")
        now = time.time()
        try:
            with transaction() as db:
                db.execute("INSERT INTO batches VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (self.id, self.run.owner, self.run.job, "SENDING", None, "", now, now,
                            json.dumps(batch, ensure_ascii=False, allow_nan=False), self.run.item_id))
                db.executemany("INSERT INTO children VALUES(?,?,?,?,?,NULL,NULL,'SENDING','',1)",
                               [(self.run.owner, self.run.job, identity(p), self.id, i)
                                for i, p in enumerate(batch)])
        except sqlite3.IntegrityError as exc:
            raise Conflict("Cấu hình đã gửi trong ca này hoặc đang chờ đối soát.") from exc

    def parent(self, status, *, remote=None, detail="", children=()):
        with transaction() as db:
            db.execute("""UPDATE batches SET status=?,parent=coalesce(?,parent),detail=?,updated=?
                          WHERE id=?""", (status, remote, _brief(detail), time.time(), self.id))
            for i, child in enumerate(children):
                db.execute("UPDATE children SET simulation=?,status='PENDING' WHERE batch=? AND ordinal=? AND unresolved=1",
                           (child, self.id, i))

    def observe(self, children):
        # Keep even partial lists for reconciliation, without guessing the missing indices.
        ids = [_identifier(c.get("id") if isinstance(c, dict) else c) for c in children]
        if ids == getattr(self, "_last_seen", None):
            return
        with transaction() as db:
            db.executemany("INSERT OR IGNORE INTO observed VALUES(?,?)",
                           [(self.id, sim) for sim in ids if sim])
        self._last_seen = ids

    def child(self, i, status, *, alpha=None, detail="", unresolved=True):
        with transaction() as db:
            db.execute("""UPDATE children SET status=?, alpha=coalesce(?,alpha),detail=?,unresolved=?
                          WHERE batch=? AND ordinal=?""",
                       (status, alpha, _brief(detail), int(unresolved), self.id, i))

    def submit(self, s, batch, *, max_wait_seconds, should_cancel, progress):
        import ace_lib as ace

        def failure(kind, message):
            return [{"alpha_id": None, "simulate_data": p, "error_kind": kind,
                     "error": message} for p in batch]

        try:
            self._reserve(batch)
        except Conflict as exc:
            return failure("duplicate_blocked", str(exc))
        try:
            multi = len(batch) > 1
            if should_cancel and should_cancel():
                self.parent("CANCELLED_BEFORE_POST")
                for i in range(len(batch)):
                    self.child(i, "NOT_SENT", unresolved=False)
                return failure("cancelled", "Stopped before dispatch")
            self.sent = True
            response = _post_once(s, ace.brain_api_url + "/simulations", batch if multi else batch[0])
            if response.status_code // 100 != 2:
                reason = f"BRAIN HTTP {response.status_code}"
                try:
                    message = _brief(response.json().get("message"))
                    if message:
                        reason += " · " + message
                except (ValueError, AttributeError):
                    pass
                self.parent("HTTP_ERROR", detail=reason)
                return failure("reconcile_required", reason)
            location = urlsplit(response.headers.get("Location") or "").path.rstrip("/")
            remote = _identifier(location.rsplit("/", 1)[-1]) if "/simulations/" in location else None
            if not remote:
                raise ValueError("missing receipt")
            self.parent("RECEIVED", remote=remote)
            parent_error = ""
            if multi:
                # Poll only the known BRAIN origin. Never persist/replay a signed URL.
                response.headers["Location"] = ace.brain_api_url + "/simulations/" + remote
                outcome = ace.multisimulation_progress(
                    s, response, max_wait_seconds=max_wait_seconds, should_cancel=should_cancel,
                    progress=progress, parent_only=True, observe_children=self.observe)
                if "parent" not in outcome:
                    raise ValueError("unconfirmed parent")
                raw = outcome["parent"]
                status = str(raw.get("status") or "COMPLETE").upper()
                if not _identifier(status):
                    status = "UNKNOWN"
                parent_error = _brief(raw.get("message")) or (status if outcome["failed"] else "")
                ids = [_identifier(v.get("id") if isinstance(v, dict) else v)
                       for v in (raw.get("children") or [])]
                valid = len(ids) == len(batch) and all(ids) and len(set(ids)) == len(ids)
                self.parent(status, detail=parent_error, children=ids if valid else ())
                if not valid:
                    kind = "brain_batch_rejected" if outcome["failed"] and not ids else "reconcile_required"
                    # An incomplete mapping is never attributed to individual expressions.
                    for i in range(len(batch)):
                        self.child(i, kind.upper(), detail=parent_error)
                    return failure(kind, parent_error or "Incomplete BRAIN child receipts")
            else:
                ids = [remote]
                self.parent("RECEIVED", children=ids)
            rows = []
            for i, sim_id in enumerate(ids):
                try:
                    data, error = ace._poll_child_simulation(
                        s, sim_id, max_wait_seconds=max_wait_seconds if not multi else min(600, max_wait_seconds),
                        should_cancel=should_cancel, progress=progress, child_index=i)
                except Exception as exc:
                    data, error = {}, {"kind": "reconcile_required", "message": type(exc).__name__}
                if data.get("id") and data["id"] != sim_id:
                    data, error = {}, {"kind": "reconcile_required", "message": "Child ID mismatch"}
                if data.get("regular") and isinstance(data["regular"], str) and (
                        re.sub(r"\s+", "", data["regular"]) != re.sub(r"\s+", "", batch[i]["regular"])):
                    data, error = {}, {"kind": "reconcile_required", "message": "Child expression mismatch"}
                aid = _identifier(data.get("alpha"))
                reason = _brief((error or {}).get("message"))
                kind = (error or {}).get("kind") or ("complete" if aid else "reconcile_required")
                status = "COMPLETE" if aid else kind.upper()
                self.child(i, status, alpha=aid, detail=reason,
                           unresolved=not aid and kind != "child_rejected")
                rows.append(dict(alpha_id=aid, simulate_data=batch[i], simulation_id=sim_id,
                                 error_kind=kind, error=reason or ("" if aid else status)))
            if not multi:
                self.parent(status, detail=reason)
            return rows
        except Exception as exc:
            self.parent("RECONCILE_REQUIRED", detail=type(exc).__name__)
            return failure("reconcile_required", "Không rõ kết quả BRAIN. Đã khóa gửi lại để đối soát.")
