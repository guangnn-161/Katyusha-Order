import sqlite3
import uuid
from fastapi.testclient import TestClient
from app.main import app
from app.db.base import init_db,SessionLocal
from app.db import models as M
from app.experiment_core import graph
from app.experiment_core import regime_providers


def test_consistent_database_backup_can_be_restored(tmp_path, monkeypatch):
    from app.brain import engine
    monkeypatch.setattr(engine, 'ui_session_status', lambda: {'ok': True, 'state': 'valid'})
    init_db()
    sentinel=f'snapshot-{uuid.uuid4().hex}'
    with SessionLocal() as db:
        db.add(M.Usage(kind='backup-smoke',key=sentinel,region='',count=1))
        db.commit()
    r=TestClient(app).get('/api/settings/storage/backup')
    assert r.status_code==200 and len(r.content)>100
    restored=tmp_path/'restored.db';restored.write_bytes(r.content)
    con=sqlite3.connect(restored)
    assert con.execute('pragma integrity_check').fetchone()[0]=='ok'
    tables={x[0] for x in con.execute("select name from sqlite_master where type='table'")}
    assert 'trials' in tables and 'candidates' in tables
    assert con.execute("select count(*) from usage where kind='backup-smoke' and key=?",(sentinel,)).fetchone()[0]>=1
    con.close()


def test_research_graph_search_is_bounded_for_large_candidate_library():
    init_db()
    with SessionLocal() as db:
        for i in range(1200):
            fp=f'large-{i:05d}'
            if not db.query(M.Candidate).filter_by(fingerprint=fp).first():
                db.add(M.Candidate(fingerprint=fp,grammar='regular-v1',canonical_expression=f'rank(f{i})',expression=f'rank(f{i})'))
        db.commit()
    out=graph.search_graph('',limit=50)
    assert len(out['candidates'])<=50


def test_fred_provider_has_fixed_destination_and_does_not_accept_user_url():
    assert regime_providers.FRED_OBSERVATIONS_URL.startswith('https://api.stlouisfed.org/')
    import inspect
    src=inspect.getsource(regime_providers._fred_observations)
    assert 'FRED_OBSERVATIONS_URL' in src
    assert 'url' not in inspect.signature(regime_providers._fred_observations).parameters


def test_api_is_locked_without_brain_session(monkeypatch):
    from app.brain import engine
    monkeypatch.setattr(engine, 'ui_session_status', lambda: {'ok': False, 'state': 'none'})
    client=TestClient(app)
    locked=client.get('/api/meta/nav')
    assert locked.status_code==401
    assert locked.json().get('code')=='SESSION_REQUIRED'
    allowed=client.get('/api/session/status')
    assert allowed.status_code==200
    login_status=client.get('/api/settings/login/status')
    assert login_status.status_code==200


def test_runtime_health_is_public_and_does_not_consult_brain_session(monkeypatch):
    """First-run startup must succeed with no session.pkl and must not trigger auth."""
    from app.brain import engine
    def forbidden_status():
        raise AssertionError("runtime health must not inspect or validate BRAIN session state")
    monkeypatch.setattr(engine, 'ui_session_status', forbidden_status)
    client=TestClient(app)
    health=client.get('/api/healthz')
    assert health.status_code==200
    assert health.json().get('ok') is True
    # The research API remains locked; liveness is the only public runtime surface.
    monkeypatch.setattr(engine, 'ui_session_status', lambda: {'ok': False, 'state': 'none'})
    locked=client.get('/api/meta/nav')
    assert locked.status_code==401


def test_hard_logout_deletes_persisted_session_file(tmp_path, monkeypatch):
    """Explicit sign-out must destroy the canonical persisted BRAIN session."""
    from app.brain import engine
    sm = engine.sm
    session_file = tmp_path / "session.pkl"
    session_file.write_bytes(b"persisted-session-placeholder")
    ui_file = tmp_path / "session-status.json"
    ui_file.write_text('{"ok": true}', encoding="utf-8")
    profile_file = tmp_path / "brain-profile.json"
    profile_file.write_text('{"user_id": "test"}', encoding="utf-8")

    monkeypatch.setattr(sm, "SESSION_FILE", str(session_file))
    monkeypatch.setattr(engine, "_SESSION", session_file)
    monkeypatch.setattr(engine, "_UI_SESSION_FILE", ui_file)
    monkeypatch.setattr(engine, "_PROFILE_FILE", profile_file)
    monkeypatch.setattr(engine, "_ui_session_cache", {"ok": True, "state": "valid"})
    monkeypatch.setattr(engine, "_cache", {"operators": object(), "fields": {"x": 1}, "options": object()})

    result = engine.session_logout()
    assert result["ok"] is True
    assert result["state"] == "signed_out"
    assert not session_file.exists()
    assert not ui_file.exists()
    assert not profile_file.exists()
    assert sm._state.get("session") is None
    assert sm._pending.get("session") is None
    assert sm._pending.get("location") is None


def test_session_logout_endpoint_requires_relogin_and_removes_pkl(tmp_path, monkeypatch):
    """The header's logout endpoint deletes session.pkl and leaves the workspace locked."""
    from app.brain import engine
    sm = engine.sm
    session_file = tmp_path / "session.pkl"
    session_file.write_bytes(b"persisted-session-placeholder")
    monkeypatch.setattr(sm, "SESSION_FILE", str(session_file))
    monkeypatch.setattr(engine, "_SESSION", session_file)
    monkeypatch.setattr(engine, "_UI_SESSION_FILE", tmp_path / "session-status.json")
    monkeypatch.setattr(engine, "_PROFILE_FILE", tmp_path / "brain-profile.json")
    monkeypatch.setattr(engine, "ui_session_status", lambda: {"ok": True, "state": "valid"})

    client = TestClient(app)
    response = client.post("/api/session/logout")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["state"] == "signed_out"
    assert "fresh BRAIN login" in body["message"]
    assert not session_file.exists()


def test_hard_logout_signed_out_guard_blocks_stale_background_session(tmp_path, monkeypatch):
    """A late status worker must not resurrect an in-memory session after sign out."""
    from app.brain import engine
    sm = engine.sm
    session_file = tmp_path / "session.pkl"
    session_file.write_bytes(b"persisted-session-placeholder")
    monkeypatch.setattr(sm, "SESSION_FILE", str(session_file))
    result = sm.hard_logout()
    assert result["ok"] is True
    assert sm._state.get("signed_out") is True

    # Simulate a stale validator thread writing its old session object after logout.
    sm._state["session"] = object()
    assert sm.ui_session() == {"ok": False, "state": "none", "remaining": 0}
    assert sm.remaining_seconds() == 0

def test_missing_session_file_is_normal_signed_out_state(tmp_path, monkeypatch):
    """A first run with no session.pkl must return state=none, never FileNotFoundError."""
    from app.brain import engine
    sm = engine.sm
    session_file = tmp_path / "session.pkl"
    assert not session_file.exists()
    monkeypatch.setattr(engine, "_SESSION", session_file)
    monkeypatch.setattr(sm, "SESSION_FILE", str(session_file))
    monkeypatch.setattr(engine, "_ui_session_cache", {"ok": True, "state": "valid"})
    sm._state.clear(); sm._state.update(session=None, signed_out=False)

    state = engine.ui_session_status()
    assert state["ok"] is False
    assert state["state"] == "none"
    assert state["remaining"] == 0
    assert engine._ui_session_cache == {}


def test_session_status_tolerates_file_disappearing_between_checks(monkeypatch):
    """Regression: exists()->stat() TOCTOU during logout must not crash /session/status."""
    from app.brain import engine

    class VanishingSessionPath:
        def stat(self):
            raise FileNotFoundError("session removed while status was polling")

    monkeypatch.setattr(engine, "_SESSION", VanishingSessionPath())
    monkeypatch.setattr(engine, "_ui_session_cache", {"ok": True, "state": "valid"})
    state = engine.ui_session_status()
    assert state == {
        "ok": False,
        "state": "none",
        "remaining": 0,
        "remaining_human": "",
        "status": "Session: none (login required)",
    }


def test_get_session_never_auto_authenticates_even_when_login_true(tmp_path, monkeypatch):
    """Only begin_login/complete_login may authenticate; recovery paths cannot opt into login."""
    from app.brain import engine
    sm = engine.sm
    session_file = tmp_path / "session.pkl"
    monkeypatch.setattr(sm, "SESSION_FILE", str(session_file))
    sm._state.clear(); sm._state.update(session=None, signed_out=False)

    called = {"start_session": 0}
    def forbidden_auto_login(*args, **kwargs):
        called["start_session"] += 1
        raise AssertionError("automatic login must never be called")
    monkeypatch.setattr(sm.ace, "start_session", forbidden_auto_login)

    import pytest
    with pytest.raises(sm.SessionExpired):
        sm.get_session(login=True)
    assert called["start_session"] == 0


def test_legacy_session_is_not_implicitly_migrated_into_canonical_location():
    """Engine source must not resurrect repo/cwd session.pkl during import/startup."""
    import inspect
    from app.brain import engine
    source = inspect.getsource(engine)
    assert "copy2(_legacy, _SESSION)" not in source
    assert "does NOT migrate a legacy session.pkl" in source


def test_hard_logout_treats_missing_session_file_as_success(tmp_path, monkeypatch):
    """Already-missing session.pkl is a successful signed-out state, not an error."""
    from app.brain import engine
    sm = engine.sm
    session_file = tmp_path / "session.pkl"
    monkeypatch.setattr(sm, "SESSION_FILE", str(session_file))
    sm._state.clear(); sm._state.update(session=None, signed_out=False)

    result = sm.hard_logout()
    assert result["ok"] is True
    assert result["state"] == "signed_out"
    assert result["deleted_session_file"] is False
    assert not session_file.exists()
