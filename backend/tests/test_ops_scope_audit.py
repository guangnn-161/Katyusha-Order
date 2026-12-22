"""Offline regression cases for the browser's regional reads and verified campaign grants."""
import json
import threading
import time
from types import SimpleNamespace

import pytest

from app.brain import engine
from app.db import models as M
from app.ops_center import OpsCenterService
from app.regular_campaigns.scope import local_identity
from test_ops_center_027 import A, B, ACTOR, migrated_db, offline, osm_snapshot, scenario
from test_ops_center_history_027 import append_event


@pytest.fixture
def verified(monkeypatch, tmp_path):
    state = SimpleNamespace(account=A, generation="first", region="TWN", calls=[])
    monkeypatch.setattr(engine, "get_session_generation", lambda: state.generation)
    monkeypatch.setattr(engine, "cached_user_profile", lambda: {"user_id": state.account})
    monkeypatch.setattr(engine, "_ui_session_cache", {
        "ok": True, "state": "valid", "_cached_at": time.time(), "remaining": 600,
        "_generation": state.generation,
    })
    monkeypatch.setattr(engine, "_OPTIONS_FILE", tmp_path / "options.json")
    monkeypatch.setattr(engine, "_cache", {"options": None})
    monkeypatch.setattr(engine, "_options_sync", {"done": False, "lock": threading.Lock(), "result": None})
    monkeypatch.setattr(engine, "_campaign_catalog_scope", None)
    monkeypatch.setattr(engine, "require_session", lambda: object())

    def fake_options(kind, fn, session):
        state.calls.append(kind)
        return SimpleNamespace(iterrows=lambda: [(0, dict(
            InstrumentType="EQUITY", Region=state.region, Delay=1, Universe=["TOP500"],
            Neutralization=["INDUSTRY"],
        ))])

    monkeypatch.setattr(engine, "brain_call", fake_options)
    return state


def test_twn_history_and_osmosis_use_only_verified_account_evidence(scenario, verified, monkeypatch):
    s = scenario
    M.SimResult.__table__.create(s.engine, checkfirst=True)
    with s.sessions.begin() as db:
        db.add_all([M.SimResult(alpha_id=owner + region, alpha_owner=owner, region=region)
                    for owner, region in [(A, "TWN"), (A, "HKG"), (B, "TWN"), (B, "KOR")]])
        osm_snapshot(db.connection().connection.driver_connection, B, "TWN")
    append_event(s, "USA")
    s.state.region = "TWN"
    keep = append_event(s, "allowed")
    s.state.account = B
    append_event(s, "other account")
    s.state.account = A
    monkeypatch.setattr(s.service, "_identity", lambda: (A, ACTOR))
    assert [item["id"] for item in s.get("/history")["items"]] == [keep]
    assert not s.get("/history", params={"region": "TWN", "event_type": "MCP_CALL"})["items"]
    assert not s.get("/osmosis-safety/spc-previews")["items"]
    for path in ["/history", "/osmosis-safety/spc-previews"]:
        s.get(path, params={"region": "KOR"}, status=403, code="SCOPE_UNAVAILABLE")
    scope = {"region": "TWN", "scope_key": "TWN/D1"}
    lock, previews = "/osmosis-safety/lock-status", "/osmosis-safety/order-previews"
    for path in [lock, previews]:
        s.get(path, params=scope, status=404, code="NOT_FOUND")
    with s.engine.begin() as connection:
        osm_snapshot(connection.connection.driver_connection, A, "TWN")
    assert s.get(lock, params=scope)["scope_key"] == "TWN/D1"
    assert not s.get(previews, params=scope)["items"]
    for channel in ["WORKER", "HTTP_MCP", "STDIO_MCP", "SERVICE"]:
        monkeypatch.setattr(s.service, "_channel", channel)
        s.get("/history", status=401, code="AUTH_REQUIRED")
    monkeypatch.setattr(s.service, "_channel", "UI")
    monkeypatch.setattr(s.service, "_identity", lambda: (A, ACTOR, "HKG"))
    s.get("/history", status=401, code="AUTH_REQUIRED")
    from app.memetic import identity
    monkeypatch.setattr(identity, "windows_sid", lambda: ACTOR)
    monkeypatch.setattr(s.service, "_identity", OpsCenterService()._identity)
    assert s.get("/history")["items"][0]["id"] == keep
    engine._ui_session_cache["remaining"] = 0
    s.get("/history", status=401, code="AUTH_REQUIRED")
    assert verified.calls == []


def test_warm_cache_does_not_grant_campaign_scope_until_synced(scenario, verified):
    engine._OPTIONS_FILE.write_text(json.dumps({"records": [dict(
        instrument="EQUITY", region="TWN", delay=1, universes=["TOP500"], neutralizations=["INDUSTRY"],
    )]}))
    assert engine.get_options()["records"]
    assert local_identity() is None
    def missing(reason):
        for path in ["/campaigns/scope", "/campaigns/bootstrap"]:
            result = scenario.get(path, params={"region": "TWN"}, status=401, code="AUTH_REQUIRED")
            assert result["error"]["details"]["reason"] == reason
    missing("SNAPSHOT_MISSING")
    assert verified.calls == []
    assert engine.sync_options_once()["changed"] is False
    assert engine.sync_options_once()["cached"]
    assert scenario.get("/campaigns/scope", params={})["regions"] == ["TWN"]
    assert scenario.get("/campaigns/bootstrap", params={"region": "TWN"})["live_available"] is False
    verified.account = B
    missing("ACCOUNT_CHANGED")
    verified.generation = "second"
    missing("SESSION_CHANGED")
    engine._ui_session_cache["_generation"] = verified.generation
    verified.region = "HKG"
    engine.sync_options_once()
    assert scenario.get("/campaigns/scope", params={})["regions"] == ["HKG"]
    scenario.get("/campaigns/bootstrap", params={"region": "TWN"}, status=403, code="POLICY_DENIED")
    engine._ui_session_cache["remaining"] = 0
    missing("SESSION_EXPIRED")
    assert verified.calls == ["options", "options"]


def test_grants_never_follow_an_account_switch_during_sync(verified, monkeypatch):
    fake = engine.brain_call
    def switched(*args):
        verified.account = B
        return fake(*args)
    monkeypatch.setattr(engine, "brain_call", switched)
    with pytest.raises(engine.SessionExpired):
        engine.sync_options_once()
    assert local_identity() is None
    assert not engine._OPTIONS_FILE.exists()
