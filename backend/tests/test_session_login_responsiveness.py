from app.main import app  # noqa: F401 - initializes the vendored module path

import session_manager as sm
from app.brain import engine
from fastapi.testclient import TestClient


class _AuthResponse:
    status_code = 201


class _AuthSession:
    def __init__(self):
        self.timeout = None

    def post(self, _url, *, timeout, allow_redirects):
        assert allow_redirects is False
        self.timeout = timeout
        return _AuthResponse()


def test_ui_probe_is_single_bounded_request(monkeypatch):
    seen = {}

    def fake_probe(session, *, retries=None, timeout=None):
        seen.update(session=session, retries=retries, timeout=timeout)
        return sm.UNKNOWN, 0

    monkeypatch.setattr(sm, "_probe", fake_probe)
    monkeypatch.setattr(sm.time, "time", lambda: 1000.0)
    sm._state.clear()

    assert sm._cached_probe("saved-session") == (sm.UNKNOWN, 0)
    assert seen == {
        "session": "saved-session",
        "retries": 1,
        "timeout": sm.UI_PROBE_TIMEOUT,
    }


def test_transient_probe_keeps_previously_verified_session_until_expiry(monkeypatch):
    monkeypatch.setattr(sm, "_probe", lambda *_a, **_kw: (sm.UNKNOWN, 0))
    monkeypatch.setattr(sm.time, "time", lambda: 1000.0)
    sm._state.clear()
    sm._state.update(last_state=sm.VALID, expiry_epoch=4600.0, last_probe_ts=0.0)

    assert sm._cached_probe("saved-session") == (sm.VALID, 3600)
    monkeypatch.setattr(sm, "_load_pkl", lambda: "saved-session")
    assert sm.ui_session()["ok"] is True


def test_explicit_unauthorized_revokes_previously_verified_session(monkeypatch):
    monkeypatch.setattr(sm, "_probe", lambda *_a, **_kw: (sm.EXPIRED, 0))
    monkeypatch.setattr(sm.time, "time", lambda: 1000.0)
    sm._state.clear()
    sm._state.update(last_state=sm.VALID, expiry_epoch=4600.0, last_probe_ts=0.0)

    assert sm._cached_probe("saved-session") == (sm.EXPIRED, 0)
    assert sm._state["expiry_epoch"] is None


def test_sign_in_api_accepts_post_and_returns_biometrics_state(monkeypatch):
    from app.main import app
    from app.modules.settings import sm as settings_session

    monkeypatch.setattr(settings_session, "begin_login", lambda *_a, **_kw: {
        "state": "biometrics", "url": "https://api.worldquantbrain.com/authentication/test-only"
    })
    response = TestClient(app).post("/api/settings/login/begin", json={})
    assert response.status_code == 200
    assert response.json()["state"] == "biometrics"


def test_login_never_returns_an_untrusted_challenge(monkeypatch):
    from app.modules.settings import sm as settings_session
    monkeypatch.setattr(settings_session,"begin_login",lambda *_a,**_kw: {
        "state":"biometrics","url":"https://example.test/verify"})
    response=TestClient(app).post("/api/settings/login/begin",json={})
    assert response.json()["state"]=="error" and "example.test" not in response.text


def test_unknown_session_never_authorizes_workspace(monkeypatch):
    monkeypatch.setattr(sm, "_cached_probe", lambda _session: (sm.UNKNOWN, 0))
    monkeypatch.setattr(sm, "_load_pkl", lambda: "stale-session")
    sm._state.clear()

    assert sm.ui_session() == {"ok": False, "state": "unknown", "remaining": 0}


def test_previous_process_valid_cache_is_not_authorization(monkeypatch, tmp_path):
    cache = tmp_path / "session-status.json"
    cache.write_text('{"ok": true, "state": "valid", "remaining": 9999, "_cached_at": 1}')
    monkeypatch.setattr(engine, "_UI_SESSION_FILE", cache)

    assert engine._load_ui_session_cache() == {}


def test_completed_biometrics_adopts_session_when_expiry_probe_is_slow(monkeypatch, tmp_path):
    session = _AuthSession()
    monkeypatch.setattr(sm, "SESSION_FILE", str(tmp_path / "session.pkl"))
    monkeypatch.setattr(sm, "_probe", lambda *_a, **_kw: (sm.UNKNOWN, 0))
    monkeypatch.setattr(sm, "_pending", dict(session=session, location="https://api.worldquantbrain.com/authentication/test-only"))
    sm._state.clear()

    result = sm.complete_login()

    assert result == {"state": "done", "remaining": 3600}
    assert session.timeout == sm.LOGIN_REQUEST_TIMEOUT
    assert sm._state["session"] is session
    assert (tmp_path / "session.pkl").exists()

def test_expired_challenge_is_discarded_before_confirmation(monkeypatch):
    session = _AuthSession()
    monkeypatch.setattr(sm, "_pending", dict(session=session, expires_at=1,
                      location="https://api.worldquantbrain.com/authentication/test-only"))
    assert sm.complete_login()["state"]=="error"
    assert session.timeout is None and sm._pending["location"] is None and sm._pending["session"] is None

