"""Local contention regressions; no account calls or production database writes."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from app.db import base
from app.db.models import OptimizerRun
from app.forge import checkpoints


@pytest.fixture
def database(tmp_path, monkeypatch):
    assert isinstance(base.engine.pool, NullPool)
    engine = create_engine(f"sqlite:///{tmp_path / 'concurrency.db'}",
                          poolclass=type(base.engine.pool), connect_args={"check_same_thread": False})
    event.listen(engine, "connect", base._sqlite_pragmas)
    OptimizerRun.__table__.create(engine)
    monkeypatch.setattr(checkpoints, "SessionLocal", sessionmaker(engine, expire_on_commit=False))
    yield engine
    engine.dispose()


def test_wal_reader_is_not_starved_by_four_occupied_connections(database):
    with ExitStack() as stack:
        connections = [stack.enter_context(database.connect()) for _ in range(4)]
        for connection in connections:
            connection.execute(text("SELECT count(*) FROM optimizer_runs"))
        connections[0].execute(text("UPDATE optimizer_runs SET spent=spent"))
        # A writer remains open, while a fifth independent reader must still respond.
        with ThreadPoolExecutor(max_workers=1) as workers:
            assert workers.submit(checkpoints.recent).result(timeout=3) == []


def test_checkpoint_json_work_does_not_hold_connections(database, monkeypatch):
    active = set()
    event.listen(database, "checkout", lambda conn, record, proxy: active.add(id(conn)))
    event.listen(database, "checkin", lambda conn, record: active.discard(id(conn)))
    dumps, loads = json.dumps, json.loads
    def encode(*args, **kwargs):
        assert not active, "JSON serialization held a database connection"
        return dumps(*args, **kwargs)
    def decode(*args, **kwargs):
        assert not active, "JSON parsing held a database connection"
        return loads(*args, **kwargs)
    monkeypatch.setattr(checkpoints.json, "dumps", encode)
    monkeypatch.setattr(checkpoints.json, "loads", decode)
    state = {"request": {"seed": 12}, "scope": "USA", "status": "done",
             "rows": [{"expr": "rank(x)", "stage": "baseline", "passed": True}],
             "sources": {"rank(x)": "typed"}, "result": {"complete": True}}
    checkpoints.save("ap_test", state)
    assert checkpoints.load("ap_test") == state
    assert checkpoints.recent()[0]["request"] == {"seed": 12}
    assert checkpoints.result_snapshot("ap_test") == {"status": "done", "result": {"complete": True}}
    assert checkpoints.priors(["typed"], "USA")["typed"]["pulls"] == 1
    with pytest.raises(ValueError):
        checkpoints.result_snapshot("absent")
