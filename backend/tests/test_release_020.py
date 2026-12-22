"""020 release checks on disposable databases. No account, credential store or real worker."""

from contextlib import closing
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import HTTPException


def test_switching_memetic_off_retires_the_existing_peer(monkeypatch, tmp_path):
    from app.brain import engine
    from app.memetic import runtime
    from app.core import config

    flags = SimpleNamespace(memetic_enabled=True)
    scope = SimpleNamespace(
        account="fixture-owner-a", session_epoch=7, windows_user="test"
    )
    monkeypatch.setattr(runtime, "_runtime", None)
    monkeypatch.setattr(runtime, "verified_session", lambda engine: (scope, object()))
    monkeypatch.setattr(runtime, "epoch", lambda engine: 7)
    monkeypatch.setattr(runtime, "borrowed_client", lambda *args: object())
    monkeypatch.setattr(runtime, "grand_root", lambda: tmp_path)
    monkeypatch.setattr(engine, "ui_session_status", lambda: {"remaining": 3600})
    monkeypatch.setattr(config, "get_settings", lambda: flags)
    first = runtime.current_runtime()
    assert first.enabled
    assert first is runtime.current_runtime()
    flags.memetic_enabled = False
    readonly = runtime.recheck_runtime()
    assert not readonly.enabled and readonly.client is None
    assert first.revoked.is_set() and first.monitor_stop.is_set()
    with pytest.raises(ConnectionError):
        readonly.call("start", {})
    assert not list(tmp_path.iterdir())
    flags.memetic_enabled = True
    assert runtime.current_runtime().enabled and readonly.revoked.is_set()
    runtime.suspend_regular()


@pytest.mark.parametrize(
    "off", ["memetic_enabled", "evolution_live_enabled", "adaptive_search_enabled"]
)
def test_independent_feature_switches(monkeypatch, tmp_path, off):
    from app.core import config
    from app.memetic import runtime
    from app.modules import evolve, super as native
    from app.brain import engine

    flags = config.Settings(
        _env_file=None,
        data_dir=tmp_path,
        **{
            k: k != off
            for k in (
                "memetic_enabled",
                "evolution_live_enabled",
                "adaptive_search_enabled",
            )
        },
    )
    for module in (config, evolve, native):
        monkeypatch.setattr(module, "get_settings", lambda: flags)
    scope = SimpleNamespace(
        account="fixture-owner-a", session_epoch=7, windows_user="test"
    )
    monkeypatch.setattr(runtime, "_runtime", None)
    monkeypatch.setattr(runtime, "verified_session", lambda e: (scope, object()))
    monkeypatch.setattr(runtime, "grand_root", lambda: tmp_path)
    monkeypatch.setattr(runtime, "borrowed_client", lambda *args: object())
    monkeypatch.setattr(engine, "ui_session_status", lambda: dict(remaining=3600))
    monkeypatch.setattr(native, "verified_session", lambda: (scope, object()))
    monkeypatch.setattr(evolve, "verified_session", lambda: (scope, object()))
    from app.db import base, models
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    db = create_engine(f"sqlite:///{tmp_path / 'switches.db'}")
    models.SearchRun.__table__.create(db)
    local = sessionmaker(bind=db)
    monkeypatch.setattr(base, "SessionLocal", local)
    monkeypatch.setattr(evolve.study, "SessionLocal", local)
    try:
        assert runtime.current_runtime().enabled == (off != "memetic_enabled")
        assert native.adaptive_runs()["enabled"] == (off != "adaptive_search_enabled")
        assert evolve.runs(30)["live_enabled"] == (off != "evolution_live_enabled")
        for name, launch, seal in (
            ("adaptive_search_enabled", native.adaptive_search, native.AdaptiveSeal),
            ("evolution_live_enabled", evolve.create, evolve.Seal),
        ):
            with pytest.raises(HTTPException) as err:
                launch(seal(preview_id="missing", digest="invalid"))
            # The enabled route must still require a sealed preview.
            assert err.value.status_code == (403 if name == off else 409)
        with local() as session:
            assert session.query(models.SearchRun).count() == 0
    finally:
        runtime.suspend_regular()
        db.dispose()


def test_joint_rollback_check_is_read_only(tmp_path):
    from app.memetic.rollback import rollback_blocker

    orders = tmp_path / "fixture"
    orders.mkdir()
    dbfile = tmp_path / "native.db"
    assert rollback_blocker(orders, dbfile) == "unverified"
    assert not dbfile.exists()
    with closing(sqlite3.connect(dbfile)) as db, db:
        db.executescript("""
            CREATE TABLE job_runs(kind TEXT, status TEXT);
            CREATE TABLE search_runs(kind TEXT, status TEXT);
            CREATE TABLE search_trials(status TEXT, receipt TEXT);
            INSERT INTO search_runs VALUES ('evolution','done'), ('super-adaptive','preview');
            INSERT INTO search_trials VALUES ('done','fixture-1');
        """)

    def check(expected):
        before = dbfile.read_bytes()
        assert rollback_blocker(orders, dbfile) == expected
        assert dbfile.read_bytes() == before

    check(None)
    for table, row, reason in (
        ("search_runs", ("evolution", "paused"), "active"),
        ("job_runs", ("super-adaptive", "running"), "active"),
        ("search_runs", ("super-adaptive", "running"), "active"),
        ("search_trials", ("unknown", ""), "pending"),
        ("search_trials", ("accepted", "fixture-2"), "pending"),
        ("search_trials", ("pending", "fixture-3"), "pending"),
        ("search_trials", ("sending", ""), "pending"),
    ):
        with closing(sqlite3.connect(dbfile)) as db, db:
            rowid = db.execute(f"INSERT INTO {table} VALUES (?,?)", row).lastrowid
        check(reason)
        with closing(sqlite3.connect(dbfile)) as db, db:
            db.execute(f"DELETE FROM {table} WHERE rowid=?", (rowid,))
        check(None)
    marker = orders / "katyusha_native_fixture"
    marker.mkdir()
    (marker / "receipt.pending").touch()
    check("pending")
    assert (marker / "receipt.pending").exists()
    assert rollback_blocker(tmp_path / "missing", dbfile) == "unverified"
    incomplete = tmp_path / "incomplete"
    incomplete.mkdir()
    with closing(sqlite3.connect(dbfile)) as db:
        db.execute("ALTER TABLE search_trials RENAME TO legacy_trials")
    assert rollback_blocker(incomplete, dbfile) == "unverified"
