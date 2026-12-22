from concurrent.futures import ThreadPoolExecutor
import threading
import time

from app.db import base


def isolate(monkeypatch, migrate):
    monkeypatch.setattr(base, "_initialized_engine", None)
    monkeypatch.setattr(base, "_run_migrations", migrate)
    monkeypatch.setattr(base.Base.metadata, "create_all", lambda *_: None)
    for name in ("_repair_critical_schema", "_ensure_performance_indexes", "_optimize_database"):
        monkeypatch.setattr(base, name, lambda: None)


def test_concurrent_startup_initializes_only_once(monkeypatch):
    calls = []
    start = threading.Barrier(8)

    def migrate():
        calls.append(1)
        time.sleep(.01)
        return True

    isolate(monkeypatch, migrate)

    def initialize(_):
        start.wait()
        base.init_db()

    with ThreadPoolExecutor(max_workers=8) as workers:
        list(workers.map(initialize, range(8)))
    assert len(calls) == 1
    base.init_db(force=True)
    assert len(calls) == 2


def test_failed_migration_can_retry(monkeypatch):
    attempts = iter([False, True])
    isolate(monkeypatch, lambda: next(attempts))
    base.init_db()
    assert base._initialized_engine is None
    base.init_db()
    assert base._initialized_engine is base.engine
    base.init_db()  # must not consume a third migration attempt


def test_schema_creation_failure_can_retry(monkeypatch):
    isolate(monkeypatch, lambda: True)
    def fail(*_):
        raise RuntimeError("database locked")
    monkeypatch.setattr(base.Base.metadata, "create_all", fail)
    import pytest
    with pytest.raises(RuntimeError, match="database locked"):
        base.init_db()
    assert base._initialized_engine is None
    monkeypatch.setattr(base.Base.metadata, "create_all", lambda *_: None)
    base.init_db()
    assert base._initialized_engine is base.engine
