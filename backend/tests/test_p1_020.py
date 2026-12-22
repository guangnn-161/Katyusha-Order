"""Release checks for Regular. Use only temporary synthetic data."""

from pathlib import Path
import sys

import pytest
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "vendor")]
from fixtures_020 import FakeBrain, offline
from app.memetic.runtime import Runtime


def test_p1_public_contract_and_guard(tmp_path, monkeypatch):
    from app.main import app
    from app.memetic.protocol import CALLBACKS

    prefix = "/api/memetic/"
    paths = {
        p[len(prefix) :]: path for p, path in app.openapi()["paths"].items() if p.startswith(prefix)
    }
    assert {k for k, v in paths.items() if "get" in v} == {
        "jobs",
        "capabilities",
        "catalog",
        "runs",
        "runs/{run_id}",
        "drafts/{draft_id}",
        "results",
        "library",
        "results/{key}",
        "rechecks/{plan_id}",
        "telegram/status",
    }
    assert {k for k, v in paths.items() if "post" in v} == {
        "drafts",
        "previews",
        "runs",
        "runs/{run_id}/commands",
        "runner/grand-order",
        "rechecks/preview",
        "rechecks",
        "rechecks/{plan_id}/commands",
        "telegram/link",
        "telegram/test",
        "telegram/unlink",
    }
    assert {k for k, v in paths.items() if "patch" in v} == {"telegram/notifications"}
    assert sum(map(len, paths.values())) == 23
    assert all(not {"super", "submit"} & set(name.lower().split(".")) for name in CALLBACKS)
    for path in paths.values():
        for method, op in path.items():
            responses = op["responses"]
            assert "$ref" in responses["200"]["content"]["application/json"]["schema"]
            assert {"401", "403", "404", "409", "422", "429", "503"} <= responses.keys()
            if method != "get":
                assert "$ref" in op["requestBody"]["content"]["application/json"]["schema"]
    from fastapi import FastAPI
    from app.modules.memetic import router

    lab = FastAPI()
    lab.include_router(router, prefix=prefix.rstrip("/"))
    rt = lab.state.memetic_runtime = Runtime.fixture(tmp_path, FakeBrain())
    origin = "http://127.0.0.1"
    with (
        TestClient(lab, base_url=origin, headers={"Origin": origin, "X-Memetic-Request": "1"}) as web,
        offline(tmp_path),
    ):
        try:
            assert web.get(prefix + "capabilities").status_code == 200
            assert (
                web.get(prefix + "catalog", headers={"origin": "https://bad.invalid"}).status_code == 403
            )
            assert web.get(prefix + "runs/missing").status_code == 404
            test_input = {"catalog_revision": "fixture", "probes": 100, "run_kind": "superalpha"}
            assert web.post(prefix + "previews", json=test_input).status_code == 422
            for failure, code in (
                ("forbidden", 403),
                ("session_required", 401),
                ("rate_limited", 429),
                ("changed", 409),
                ("bot_unavailable", 503),
            ):
                monkeypatch.setattr(rt, "call", lambda *args, failure=failure: {"failure": failure})
                assert web.get(prefix + "catalog").status_code == code
            rt.revoked.set()
            assert web.get(prefix + "capabilities").status_code == 401
            assert not rt.client.posts and rt.peer is None
        finally:
            rt.close()


@pytest.mark.parametrize("code", [401, 403, 429])
def test_p1_remote_read_failure_keeps_status(tmp_path, code):
    from app.memetic.gateway import Gateway
    from wqtool.client import SessionGone
    from wqtool.katyusha_bridge.client import RemoteClient
    from wqtool.katyusha_bridge.planning import catalog
    from types import SimpleNamespace

    def refuse():
        if code == 429:
            from wqtool.client import BrainRateLimited

            raise BrainRateLimited("private context")
        raise SessionGone("private context", status=code)

    with offline(tmp_path):
        client = FakeBrain()
        client.settings_catalog = refuse
        gateway = Gateway(client, client.account, 7, authorize=lambda *_: False)
        peer = SimpleNamespace(call=lambda op, body, **opts: gateway(op, body))
        proxy = RemoteClient(peer, client.account, 7)
        with pytest.raises(RuntimeError) as exc:
            catalog(proxy)
        assert getattr(exc.value, "status", None) == code and "private context" not in str(exc.value)
        assert not client.posts


def test_p1_rollback_retains_old_history_and_pending_receipts(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "tools"))
    from p1_acceptance import compatibility

    report = compatibility(tmp_path)
    assert report["legacy_unchanged"] and report["stale_handoff_rejected"]
    assert report["blocked"] == ["active", "pending"]
    assert report["accepted"] == 1 and report["safe_after_reconcile"]


def test_p1_matrix_refuses_missing_evidence(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "tools"))
    from p1_acceptance import validate_matrix

    for partial in ({}, {"on": {}}, {"on": {}, "off": {}, "lost": {}}):
        with pytest.raises((AssertionError, KeyError)):
            validate_matrix(partial)


def test_p1_stop_follows_last_round_with_same_ordinal(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "tools"))
    from telegram_020_lab import Lab
    from fixtures_020 import ACCOUNT

    with offline(tmp_path) as clock:
        lab = Lab(tmp_path, clock)
        store, rid = lab.store, lab.rid
        store.complete_round(rid, 1)
        assert store.activate(rid, ACCOUNT)
        store.round_id(rid, 2, "fixture_b")
        store.apply_control(ACCOUNT, rid, "end", 1, "stop_after_round")
        store.complete_round(rid, 2)
        with store.db() as db:
            events = db.execute(
                "SELECT event_type,ordinal FROM kt_events ORDER BY transition_seq"
            ).fetchall()
        assert list(map(tuple, events)) == [("start", 1), ("round", 1), ("round", 2), ("stop", 2)]


@pytest.mark.parametrize("stage", ["empty", "phases"])
def test_p1_start_message_while_queue_is_opening(tmp_path, monkeypatch, stage):
    import sqlite3
    from contextlib import closing
    from fixtures_020 import ACCOUNT
    from wqtool.simulation_queue import account_path
    from wqtool.campaign_progress import regular_view

    monkeypatch.syspath_prepend(str(REPO / "tools"))
    from telegram_020_lab import Lab

    with offline(tmp_path) as clock:
        lab = Lab(tmp_path, clock)
        path = account_path(tmp_path, ACCOUNT)
        with closing(sqlite3.connect(path)) as db:
            if stage == "phases":
                db.executescript(
                    "CREATE TABLE groups(id TEXT,status TEXT); CREATE TABLE phases(phase TEXT);"
                )
        snapshot = path.read_bytes()
        assert regular_view(tmp_path, ACCOUNT, lab.rid)["progress"]["total"]["accepted"] == 0
        lab.status()
        assert len(lab.mail.sent) == 2 and "Nhận mới 0" in lab.mail.sent[-1]["text"]
        assert snapshot == path.read_bytes() and not lab.client.posts
