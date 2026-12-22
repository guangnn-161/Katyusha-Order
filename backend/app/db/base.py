"""SQLite persistence layer (SQLAlchemy 2.x).

ACE is a local, single-host application.  The database is therefore deliberately tuned for
short read/write transactions rather than large in-process caches:

* WAL permits readers to continue while a bounded writer commits.
* short-lived connections prevent background writers from exhausting a shared reader pool.
* each connection receives a deliberately small page cache.
* PRAGMA optimize is run after migrations/schema changes so SQLite has current planner stats.
* a tiny critical-schema repair step protects long-lived user databases that were stamped by an
  older migration chain but missed a legacy column.

The durable SQLite database is the source of truth; memory caches are only bounded accelerators.
"""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager

from sqlalchemy import create_engine, event, inspect
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.pool import NullPool

from app.core.config import get_settings

_settings = get_settings()

# Do not reserve a tiny shared pool: workers waiting for SQLite's writer lock would
# otherwise occupy every slot and prevent even WAL readers from checking job status.
# NullPool closes each connection when its transaction/session finishes. Worker
# concurrency remains bounded by the job and HTTP executors, and idle caches disappear.
_CACHE_KIB = max(1024, min(32768, int(os.environ.get("ACE_SQLITE_CACHE_KIB", "2048") or 2048)))
_BUSY_MS = max(1000, min(30000, int(os.environ.get("ACE_SQLITE_BUSY_MS", "30000") or 30000)))

engine = create_engine(
    f"sqlite:///{_settings.db_path}",
    connect_args={"check_same_thread": False, "timeout": _BUSY_MS / 1000.0},
    poolclass=NullPool,
    future=True,
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


@event.listens_for(engine, "connect")
def _sqlite_pragmas(dbapi_connection, _connection_record):
    """Apply bounded, concurrency-friendly SQLite settings to every connection."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute(f"PRAGMA busy_timeout={_BUSY_MS}")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA recursive_triggers=ON")
        # Negative cache_size is KiB.  This bounds page-cache RAM per pooled connection.
        cursor.execute(f"PRAGMA cache_size=-{_CACHE_KIB}")
        # Keep WAL growth bounded without forcing blocking FULL checkpoints on active readers.
        cursor.execute("PRAGMA wal_autocheckpoint=1000")
        cursor.execute("PRAGMA journal_size_limit=67108864")
    finally:
        cursor.close()




_PERFORMANCE_INDEXES = [
    ("ix_sim_results_alpha_created", "sim_results", ["alpha_id", "created_at"]),
    ("ix_sim_results_region_delay_created", "sim_results", ["region", "delay", "created_at"]),
    ("ix_sim_results_passed_fitness_created", "sim_results", ["passed_gate", "fitness", "created_at"]),
    ("ix_account_alpha_scope_status", "account_alpha_snapshots", ["region", "delay", "status", "created_at"]),
    ("ix_account_alpha_fetched", "account_alpha_snapshots", ["fetched_at"]),
    ("ix_trials_candidate_status_updated", "trials", ["candidate_fingerprint", "status", "updated_at"]),
    ("ix_trials_status_updated", "trials", ["status", "updated_at"]),
    ("ix_trials_alpha_status_updated", "trials", ["alpha_id", "status", "updated_at"]),
    ("ix_fields_dataset_scope", "fields", ["dataset_id", "region", "delay"]),
    ("ix_dataset_availability_scope", "catalog_dataset_availability", ["instrument", "region", "delay", "universe", "available", "dataset_id"]),
    ("ix_field_availability_scope", "catalog_field_availability", ["instrument", "region", "delay", "universe", "available", "field_id"]),
    ("ix_catalog_sync_task_context_kind_status", "catalog_sync_tasks", ["context_key", "kind", "status", "updated_at"]),
    ("ix_catalog_sync_task_context_updated", "catalog_sync_tasks", ["context_key", "updated_at"]),
    ("ix_catalog_sync_task_run_status_kind", "catalog_sync_tasks", ["run_id", "status", "kind"]),
    ("ix_job_runs_status_kind_updated", "job_runs", ["status", "kind", "updated_at"]),
    ("ix_job_events_job_seq", "job_events", ["job_id", "seq"]),
]


class Base(DeclarativeBase):
    pass


def _repair_critical_schema() -> None:
    """Repair only columns that older ACE databases are known to have missed.

    Alembic remains the schema authority.  This is a last-resort compatibility guard for databases
    whose revision stamp advanced even though the old compatibility migration did not actually add
    every legacy ``sim_results`` column.  It is idempotent and never drops/retypes user data.
    """
    required = {
        "margin": "FLOAT",
        "drawdown": "FLOAT",
        "test_period": "VARCHAR DEFAULT 'P0Y0M0D' NOT NULL",
        "inversion_candidate": "BOOLEAN DEFAULT 0 NOT NULL",
        "evidence_json": "TEXT DEFAULT '{}' NOT NULL",
        "metrics_json": "TEXT DEFAULT '{}' NOT NULL",
        "transfer_study_id": "INTEGER DEFAULT 0 NOT NULL",
    }
    try:
        with engine.begin() as conn:
            insp = inspect(conn)
            if "sim_results" not in set(insp.get_table_names()):
                return
            have = {str(c["name"]) for c in insp.get_columns("sim_results")}
            for name, ddl in required.items():
                if name not in have:
                    conn.exec_driver_sql(f'ALTER TABLE sim_results ADD COLUMN "{name}" {ddl}')
    except Exception as exc:
        print(f"[db] critical schema repair warning: {exc}")




def _ensure_performance_indexes() -> None:
    """Create hot-path indexes after ``create_all`` as well as through Alembic.

    Fresh databases do not have every core table yet while Alembic runs, because legacy ACE core
    tables historically came from SQLAlchemy metadata.  Running this idempotent post-create pass
    gives fresh and upgraded databases the same query plan without making migrations brittle.
    """
    try:
        with engine.begin() as conn:
            insp=inspect(conn)
            tables=set(insp.get_table_names())
            for name,table,columns in _PERFORMANCE_INDEXES:
                if table not in tables:
                    continue
                have={str(c.get("name") or "") for c in insp.get_columns(table)}
                if not set(columns).issubset(have):
                    continue
                existing={str(x.get("name") or "") for x in insp.get_indexes(table)}
                if name in existing:
                    continue
                quoted_cols=", ".join('"'+c.replace('"','""')+'"' for c in columns)
                quoted_name='"'+name.replace('"','""')+'"'
                quoted_table='"'+table.replace('"','""')+'"'
                conn.exec_driver_sql(f"CREATE INDEX IF NOT EXISTS {quoted_name} ON {quoted_table} ({quoted_cols})")
    except Exception as exc:
        print(f"[db] performance index warning: {exc}")


def _optimize_database() -> None:
    """Refresh planner statistics cheaply after schema/migration work."""
    try:
        with engine.connect() as conn:
            # 0x10002 asks SQLite to consider all tables and ANALYZE only where useful.
            conn.exec_driver_sql("PRAGMA optimize=0x10002")
            conn.exec_driver_sql("PRAGMA wal_checkpoint(PASSIVE)")
    except Exception as exc:
        print(f"[db] optimize warning: {exc}")


_init_lock = threading.Lock()
_initialized_engine = None


def init_db(*, force: bool = False) -> None:
    """Initialize once per process/engine; serialize concurrent startup callers.

    Explicit restore/schema-maintenance tools can request ``force=True``. Failed
    migrations are not memoized, so a later call can recover.
    """
    global _initialized_engine
    with _init_lock:
        if not force and _initialized_engine is engine:
            return
        from app.db import models  # noqa: F401 (register all mappers first)
        from app.regular_campaigns import models as campaign_models  # noqa: F401
        if engine.dialect.name == "sqlite":
            with engine.connect() as conn:
                conn.execution_options(isolation_level="AUTOCOMMIT").exec_driver_sql("PRAGMA journal_mode=WAL")
        migrated = _run_migrations()
        Base.metadata.create_all(engine)
        _repair_critical_schema()
        _ensure_performance_indexes()
        _optimize_database()
        if migrated:
            _initialized_engine = engine


def _run_migrations() -> bool:
    """Upgrade the local DB through Alembic.

    ``create_all`` below can create missing tables for a fresh source checkout, but migrations are
    still the only normal path for adding/changing columns on an existing database.
    """
    try:
        from alembic import command
        from alembic.config import Config
        cfg_path = _settings.repo_root / "alembic.ini"
        if not cfg_path.exists():
            return True
        cfg = Config(str(cfg_path))
        cfg.set_main_option("script_location", str(_settings.repo_root / "migrations"))
        cfg.set_main_option("sqlalchemy.url", f"sqlite:///{_settings.db_path}")
        command.upgrade(cfg, "head")
        return True
    except Exception as exc:
        # Startup must remain usable for source-only tooling.  The critical compatibility repair
        # still runs afterwards, and diagnostics retain the migration warning.
        print(f"[db] alembic migration warning: {exc}")
        return False


@contextmanager
def db_session():
    """Small explicit session helper used by hot paths to keep transactions short."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_db():
    """FastAPI dependency: a request-scoped session that always closes."""
    with db_session() as db:
        yield db
