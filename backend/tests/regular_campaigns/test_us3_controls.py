
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from app.regular_campaigns.errors import CampaignError


def test_changed_catalog_blocks_posting(durable_case):
    case = durable_case(auto=True)
    case.worker.advance("TWN", case.id)
    case.approve("DISPATCH")
    case.sources.profiles["twn-d1"]["label"] += " · changed"
    case.tick()
    assert case.job()["reason"] == "BASIS_CHANGED"
    assert case.count("POST") == 0


def test_competing_tabs_and_replay(durable_case):
    case = durable_case()
    case.plan()
    revision, key = case.view()["revision"], str(uuid4())
    first = case.control("PAUSE", revision=revision, key=key)
    assert case.control("PAUSE", revision=revision, key=key) == first
    with pytest.raises(CampaignError, match="Revision changed"):
        case.control("STOP_NOW", revision=revision)
    case.control("STOP_NOW")
    assert case.view()["state"] == "STOPPED"
    assert case.children() == (0, 1, 0)
    with pytest.raises(CampaignError):
        case.control("RESUME")


def test_expired_and_rotated_permissions(durable_case):
    case = durable_case()
    case.plan()
    case.approve("DISPATCH", minutes=1)
    case.restart(seconds=62)
    case.tick()
    assert case.count("POST") == 0
    case.approve("DISPATCH")
    case.generation = "g2"
    case.tick()
    assert case.count("POST") == 0
    case.approve("DISPATCH")
    case.tick()
    case.approve("TRACK_RECEIPT")
    case.generation = None
    case.tick()
    assert case.count("GET") == 0
    case.generation = "g3"
    case.tick()
    assert case.count("GET") == 0
    case.approve("TRACK_RECEIPT")
    case.tick()
    assert case.children() == (1, 0, 0)


def test_now_keeps_acquired_and_after_round_finishes(durable_case):
    for command in ("STOP_NOW", "STOP_AFTER_ROUND"):
        case = durable_case()
        case.plan()
        case.approve("DISPATCH")
        case.tick()
        assert case.children() == (0, 0, 1)
        case.control(command)
        assert case.children() == (0, 0, 1)
        case.approve("TRACK_RECEIPT")
        case.tick()
        assert case.children() == (1, 0, 0)
        case.finish_round()
        assert case.view()["state"] == "STOPPED"
        assert case.count("POST") == 1


def test_campaign_api_scope_proof_and_027_bypass(durable_case):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.modules.ops_center import get_ops_center_service
    from app.modules.ops_center.campaign_routes import get_campaign_service
    from app.ops_center.service import OpsCenterService

    case = durable_case()
    case.plan()
    item = case.job()
    legacy = OpsCenterService(case.repo.sessions, identity_provider=lambda: (case.owner, case.owner, "TWN"))
    app.dependency_overrides[get_campaign_service] = lambda: case.service
    app.dependency_overrides[get_ops_center_service] = lambda: legacy
    try:
        with TestClient(app, base_url="http://127.0.0.1:8766", client=("127.0.0.1", 34121)) as client:
            root = "/api/ops-center"
            path = f"{root}/campaigns/{case.id}"
            assert client.get(path + "/jobs?region=TWN").json()["jobs"][0]["digest"] == item["digest"]
            assert client.get(path + f"/jobs/{item['id']}?region=USA").status_code == 403
            payload = dict(region="TWN", expected_revision=case.view()["revision"], request_id=str(uuid4()),
                           job_id=item["id"], job_revision=item["revision"], operation="DISPATCH",
                           manifest_digest=item["digest"])
            for key in ("receipt", "accepted", "worker_token"):
                rejected = client.post(path + "/approvals", json={**payload, key: "forged"})
                assert rejected.status_code in {400, 422}, rejected.text
            valid = client.post(path + "/approvals", json=payload)
            assert valid.status_code == 200, valid.text
            legacy_payload = dict(region="TWN", expected_revision=case.job()["revision"], request_id=str(uuid4()),
                                  reason="Attempt made through the legacy path")
            denied = client.post(f"{root}/jobs/{item['id']}/cancel", json=legacy_payload)
            assert denied.status_code == 403, denied.text
            assert case.job()["status"] == "QUEUED"
            assert case.count("POST") == 0
    finally:
        app.dependency_overrides.pop(get_campaign_service, None)
        app.dependency_overrides.pop(get_ops_center_service, None)


def test_failed_hold_transaction_and_durable_restart(durable_case):
    from .us3_fixture import SimulatedCrash

    case = durable_case(auto=True, cut="before_hold")
    with pytest.raises(SimulatedCrash):
        case.worker.advance("TWN", case.id)
    assert not case.jobs()
    case.cut = "after_hold"
    with pytest.raises(SimulatedCrash):
        case.worker.advance("TWN", case.id)
    before = case.jobs()
    case.restart()
    case.worker.advance("TWN", case.id)
    assert case.jobs() == before
    assert case.count("POST") == 0


def test_completed_twn_round_uses_durable_worker(durable_case):
    case = durable_case(auto=True)
    for _ in range(25):
        case.worker.sweep()
        if case.view()["state"] == "COMPLETED":
            break
        for job in case.jobs():
            if job["status"] == "QUEUED":
                case.approve("DISPATCH", job=job)
            if job["status"] in {"RECEIPT_KNOWN", "POLLING"}:
                if job["stage"] == "brain_check":
                    assert job["sends"] == 0
                    assert case.count("CHECK") < 2
                case.approve("TRACK_RECEIPT", job=job)
    result = case.view()
    assert result["state"] == "COMPLETED", case.jobs()
    assert result["result"]["budget"] == {
        "received": 12, "held": 0, "reused": 1, "steps": {"pilot": 3, "rescue": 1, "robustness": 8},
    }
    assert case.count("POST") == 3
    assert case.count("CHECK") == 2
    assert len(result["result"]["shortlist"]) == 2
    assert len(result["result"]["probe_drafts"]) == 2
    if directory := os.getenv("CAMPAIGN029_EVIDENCE"):
        evidence = {"result": result, "groups": case.jobs(),
                    "transport": {action: case.count(action) for action in ("POST", "GET", "CHECK", "SUBMIT")}}
        (Path(directory) / "durable-twn.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    with pytest.raises(CampaignError):
        case.control("RESUME")
