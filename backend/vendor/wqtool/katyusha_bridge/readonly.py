"""No worker, notebook packages, DB constructors or login on read-only paths."""
from contextlib import closing
import hashlib
import json
import re
import time
from ..qualification import assess, finite
import sqlite3

ACTIVE = ("READY", "RUNNING", "WAITING_AUTH", "PAUSED")


def qualified(item, settings):
    checks = item.get("checks")
    if item.get("verdict") != "pass" or not item.get("alpha_id") or not isinstance(checks, dict):
        return False
    recent = ("IS_LADDER_SHARPE" if "LOW_2Y_SHARPE" not in checks and
              item.get("role") == "pruning" else "LOW_2Y_SHARPE")
    try:
        return assess(item, checks, has_pnl=finite(item.get("sr_train")) and finite(item.get("sr_test")),
                      region=settings["region"], delay=settings["delay"],
                      require_pyramid=settings.get("require_pyramid_check", False), recent_gate=recent)[0] == "pass"
    except (ValueError, TypeError, KeyError, IndexError):
        return False


def history(root, account, *, cursor=0, limit=20, state=None):
    path = root / "telegram_runs.sqlite"
    if not path.is_file():
        return {"runs": [], "next_cursor": None}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        rows = db.execute("SELECT rowid,id FROM runs WHERE account=? AND (?=0 OR rowid<?) "
                          "AND (? IS NULL OR status=?) AND coalesce(json_extract(manifest,'$.run_kind'),'regular')='regular' "
                          "ORDER BY rowid DESC LIMIT ?", (account, cursor, cursor, state, state, limit+1)).fetchall()
    items = [katyusha_snapshot(root, account, rid, summary=True) for _, rid in rows[:limit]]
    return {"runs": [r for r in items if r], "next_cursor": rows[limit-1][0] if len(rows)>limit else None}


def katyusha_snapshot(root, account, run_id=None, *, summary=False):
    """Project only verified Regular rows. No RunStore or schema writes on reads."""
    path = root / "telegram_runs.sqlite"
    if not account or not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if run_id is None:
            row = db.execute("SELECT * FROM runs WHERE account=? AND coalesce(json_extract(manifest,'$.run_kind'),'regular')='regular' ORDER BY (status IN (?,?,?,?)) DESC, "
                             "created DESC, rowid DESC LIMIT 1", (account, *ACTIVE)).fetchone()
        else:
            row = db.execute("SELECT * FROM runs WHERE account=? AND id=?", (account, run_id)).fetchone()
        if not row or row["digest"] != hashlib.sha256(row["manifest"].encode()).hexdigest():
            return None
        manifest = json.loads(row["manifest"])
        if manifest.get("run_kind", "regular") != "regular":
            return None
        binding = None
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='katyusha_runs'").fetchone():
            binding = db.execute("SELECT * FROM katyusha_runs WHERE run_id=?", (row["id"],)).fetchone()
            if binding and (binding["owner"] != account or binding["config_digest"] != row["digest"]
                            or binding["schema_version"] != 1):
                return None
        current = db.execute("SELECT * FROM rounds WHERE run_id=? AND dataset IS NOT NULL ORDER BY ordinal DESC LIMIT 1",
                             (row["id"],)).fetchone()
        stop = None
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='run_stops'").fetchone():
            stop = db.execute("SELECT * FROM run_stops WHERE run_id=?", (row["id"],)).fetchone()
        profile = None
        if binding and db.execute("SELECT 1 FROM sqlite_master WHERE name='katyusha_profiles'").fetchone():
            match = db.execute("SELECT profile FROM katyusha_profiles WHERE run_id=?", (row["id"],)).fetchone()
            if match:
                profile = match[0]
    rounds = manifest["settings"]["rounds"]
    ordinal = max(1, row["completed"] + int(row["status"] in ACTIVE))
    if stop and stop["effective_at"] and stop["target_ordinal"]:
        ordinal = stop["target_ordinal"]
    view = dict(owner=hashlib.sha256(account.encode()).hexdigest()[:8], state=row["status"], due=row["due"],
                observed_at=time.time(), mode=manifest.get("mode", "finite"), ordinal=ordinal, rounds=rounds,
                cycle=(ordinal-1)//rounds+1, cycle_ordinal=(ordinal-1)%rounds+1, stop=dict(stop) if stop else None,
                controller=binding["controller"] if binding else "grand_order",
                control_revision=binding["control_revision"] if binding else 0, owner_health="unknown",
                run_id=row["id"], status=row["status"], reason=row["detail"], completed=row["completed"],
                origin=binding["origin"] if binding else "grand_order", updated=row["updated"],
                phase=current["phase"] if current else None, dataset=current["dataset"] if current else None,
                results=[])
    if current and current["ordinal"] != ordinal:
        view.update(phase=None, dataset=None)
        return view
    if summary or not current:
        return view
    if not profile or not re.fullmatch(r"[A-Za-z0-9_]+", profile):
        return view
    source = root / profile / "sims.jsonl"
    if source.is_file() and source.resolve().is_relative_to(root.resolve()):
        with source.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue  # A writer may still be appending the last row.
                if (not isinstance(item, dict) or item.get("run_id") != current["worker_id"]
                        or not item.get("expr") or item.get("type", "REGULAR") != "REGULAR"):
                    continue
                view["results"].append(dict(
                    alpha_id=item.get("alpha_id"), expression=item["expr"], decay=item.get("decay"),
                    phase=item.get("role", "candidate"), status=item.get("verdict"),
                    passed=qualified(item, manifest["settings"]),
                ))
    for item in view["results"]:
        if item["status"] == "pass" and not item["passed"]:
            item["status"] = "unverified"
    if row["status"] == "COMPLETED":
        count = sum(r["phase"] in ("candidate", "base", "candidates") for r in view["results"])
        if count < manifest["settings"].get("candidate_limit", 20):
            view["notes"] = ["Chỉ có " + str(count) + " ứng viên chính sau lọc. Các suất còn lại để trống."]
    return view

def rollback_blocker(root):
    """Read-only readiness check after disabling admissions and draining the runners.

    An unavailable or unrecognised queue never authorizes replacement of the worker.
    This check does not stop processes, migrate data or release slots.
    """
    try:
        path = root / "telegram_runs.sqlite"
        if path.exists():
            with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
                if db.execute("SELECT 1 FROM runs WHERE status IN (?,?,?,?) LIMIT 1", ACTIVE).fetchone():
                    return "active"
        if any(root.glob("katyusha_native_*/*.pending")):
            return "pending"
        for queue in root.glob("simulation_*.sqlite"):
            with closing(sqlite3.connect(queue.resolve().as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
                if db.execute("SELECT 1 FROM groups WHERE status IN ('sending','polling','reconcile') LIMIT 1").fetchone():
                    return "pending"
        return None
    except (sqlite3.Error, OSError):
        return "unverified"
