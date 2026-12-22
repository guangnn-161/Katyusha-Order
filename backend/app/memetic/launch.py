"""Allocate once in Katyusha, then reconcile against the Grand Order binding."""
from contextlib import closing
import hashlib
import json
import re
import sqlite3
import time
from uuid import uuid4

from sqlalchemy import update
from app.db.base import SessionLocal
from app.db.models import MemeticPreview


class Conflict(RuntimeError):
    pass


def _canonical(data):
    return json.dumps(data, sort_keys=True, allow_nan=False)


def _digest(data):
    return hashlib.sha256(_canonical(data).encode()).hexdigest()


def checked(result):
    failure = result.get("failure")
    if failure == "missing":
        raise LookupError
    if failure == "invalid_config":
        raise ValueError
    if failure:
        raise Conflict(failure)
    return result


class Launches:
    def __init__(self, runtime, sessions=SessionLocal, clock=time.time):
        self.rt = runtime
        self.sessions = sessions
        self.clock = clock

    def preview(self, draft):
        if not self.rt.capabilities()["can_run"]:
            raise Conflict("busy")
        plan = checked(self.rt.call("preview", draft))
        self.rt.verify()
        scope = self.rt.scope
        sealed = dict(plan=plan, draft=draft)
        preview_id = uuid4().hex
        digest = _digest(sealed)
        until = self.clock() + 300
        with self.sessions.begin() as db:
            db.add(MemeticPreview(
                preview_id=preview_id, owner=scope.account, session_epoch=scope.session_epoch,
                engine="regular", draft_revision=1, catalog_revision=plan["catalog_revision"],
                budget=_canonical(plan["budget"]), plan=_canonical(sealed), digest=digest,
                expires_at=until, state="PREVIEWED"))
        return dict(preview_id=preview_id, expires_at=until, digest=digest,
                    **{key: plan[key] for key in ("budget", "catalog_revision", "effective_settings",
                                                  "exclusions", "warnings")})

    def _recover(self, run_id, preview_id, plan):
        path = self.rt.root / "telegram_runs.sqlite"
        if not path.is_file():
            return None
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='katyusha_runs'").fetchone():
                return None
            row = db.execute(
                "SELECT r.status,r.account,r.manifest,r.digest,k.owner,k.config_digest,k.preview_id "
                "FROM runs r JOIN katyusha_runs k ON k.run_id=r.id WHERE r.id=?", (run_id,)).fetchone()
        if not row:
            return None
        if (row[1] != self.rt.scope.account or row[4] != row[1] or row[6] != preview_id
                or row[3] != row[5] or row[3] != plan["config_digest"]
                or row[2] != _canonical(plan["manifest"])):
            raise Conflict("changed")
        with self.sessions.begin() as db:
            db.execute(update(MemeticPreview).where(MemeticPreview.preview_id == preview_id,
                       MemeticPreview.reserved_run_id == run_id).values(state="CONFIRMED"))
        return {"run_id": run_id, "status": row[0], "duplicate": True}

    def confirm(self, body):
        if (set(body) != {"preview_id", "digest", "request_id"}
                or not all(isinstance(v, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", v)
                           for v in body.values())):
            raise ValueError
        self.rt.verify()
        scope = self.rt.scope
        key = body["preview_id"]
        with self.sessions() as db:
            row = db.get(MemeticPreview, key)
            if not row or row.owner != scope.account:
                raise LookupError
            sealed = json.loads(row.plan)
            if (row.session_epoch != scope.session_epoch or row.engine != "regular" or
                    row.digest != body["digest"] or row.digest != _digest(sealed)):
                raise Conflict("changed")
            plan = sealed["plan"]
            until, run_id = row.expires_at, row.reserved_run_id
        if run_id:
            result = self._recover(run_id, key, plan)
            if result:
                return result
        if until <= self.clock():
            raise Conflict("expired")
        if not self.rt.capabilities()["can_run"]:
            raise Conflict("busy")
        if not run_id:
            run_id = uuid4().hex
            with self.sessions.begin() as db:
                updated = db.execute(update(MemeticPreview).where(
                    MemeticPreview.preview_id == key, MemeticPreview.reserved_run_id.is_(None),
                    MemeticPreview.state == "PREVIEWED", MemeticPreview.expires_at > self.clock()
                ).values(state="CONFIRMING", reserved_run_id=run_id))
                if not updated.rowcount:
                    raise Conflict("confirming")
        try:
            accepted = checked(self.rt.call("start", dict(**sealed, run_id=run_id, preview_id=key, expires_at=until)))
        except (OSError, RuntimeError):
            result = self._recover(run_id, key, plan)
            if result:
                return result
            raise
        if accepted.get("run_id") != run_id:
            raise Conflict("changed")
        result = self._recover(run_id, key, plan)
        if result is None:
            raise Conflict("confirming")
        return dict(result, duplicate=False)
