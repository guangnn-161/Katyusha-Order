"""Read-only release preflight. Stop admissions and drain issuers before using it."""

from contextlib import closing
from pathlib import Path
import sqlite3

from .runtime import grand_order


def rollback_blocker(orders_root: Path, katyusha_db: Path) -> str | None:
    """Return a blocker from either application, never reconcile or release a receipt.

    Call only against an identified pair of stores. An empty or incomplete native
    schema does not establish that all work has finished.
    """
    if not orders_root.is_dir() or not katyusha_db.is_file():
        return "unverified"
    try:
        reason = grand_order().rollback_blocker(orders_root)
        if reason:
            return reason
        uri = katyusha_db.resolve(strict=True).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.execute("BEGIN")
            if db.execute("""
                SELECT 1 FROM job_runs
                WHERE kind IN ('super', 'super-adaptive', 'evolution-study', 'simulate', 'robustness-plan')
                  AND status IN ('queued','running','cancelling') LIMIT 1
            """).fetchone():
                return "active"
            if db.execute("""
                SELECT 1 FROM search_trials WHERE status IN
                ('reserved','sending','pending','accepted','unknown') LIMIT 1
            """).fetchone():
                return "pending"
            if db.execute("""
                SELECT 1 FROM search_runs WHERE status IN
                ('running','paused','reconcile','interrupted','cancelling','queued') LIMIT 1
            """).fetchone():
                return "active"
            if (
                db.execute("""
                SELECT 1 FROM search_runs WHERE status IS NULL OR status NOT IN
                ('preview','done','cancelled','error','blocked') LIMIT 1
            """).fetchone()
                or db.execute("""
                SELECT 1 FROM search_trials WHERE status IS NULL OR status NOT IN
                ('done','error','missing','rejected','cancelled') LIMIT 1
            """).fetchone()
            ):
                return "unverified"
    except (sqlite3.Error, OSError, ImportError, RuntimeError):
        return "unverified"
    return None
