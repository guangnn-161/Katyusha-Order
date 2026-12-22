"""Release checks on synthetic SQLite copies and the actual loopback boundaries."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.db.models import OpsDurableJob
from app.ops_center.jobs import JobCenter, JobCenterError, Scope
from app.regular_campaigns.approvals import manifest_of
from app.regular_campaigns.errors import CampaignError
from app.regular_campaigns.models import Dispatch, GroupWork
from app.regular_campaigns.schema import require_schema, schema_ready
from .test_migration import config
from .us3_fixture import Case

LEGACY = "027_jobcenter_overfit_mcp"
PREVIOUS = "029_campaign_audit"
HEAD = "029_campaign_release"
DRAFT = {"profile_ref": "twn-d1", "pool_ref": "twn-sample", "mode": "SINGLE",
         "budget": 20, "pilot": 10, "rescue": 2, "robustness": 8}


@pytest.fixture
def database(tmp_path, monkeypatch):
    def use(name, *, copy=None):
        folder = tmp_path / name
        folder.mkdir()
        monkeypatch.setenv("ACE_DATA_DIR", str(folder))
        get_settings.cache_clear()
        path = get_settings().db_path
        if copy is not None:
            with closing(sqlite3.connect(copy)) as source, closing(sqlite3.connect(path)) as target:
                source.backup(target)
        return path

    yield use
    get_settings.cache_clear()


def _inspect(path):
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        return tuple(db.execute("SELECT version_num FROM alembic_version").fetchall()) + (
            tuple(db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()),
            tuple(db.execute("SELECT * FROM ops_durable_jobs ORDER BY id").fetchall()),
        )


def _evidence(name, data):
    if folder := os.getenv("CAMPAIGN029_EVIDENCE"):
        (Path(folder) / name).write_text(json.dumps(data, indent=2), encoding="utf-8")


def test_clone_upgrade_and_restore_pending_receipt_without_another_post(database, tmp_path, clock, monkeypatch):
    source = database("previous")
    cfg = config()
    command.upgrade(cfg, PREVIOUS)
    engine = create_engine(f"sqlite:///{source}")
    source_sessions = sessionmaker(engine, expire_on_commit=False)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    case = Case(source_sessions, tmp_path, clock, size=2, cut="after_post")
    case.plan()
    job = case.job()
    case.approve("DISPATCH")
    case.interrupt("after_post")
    assert case.children() == (0, 0, 2)
    assert case.count("POST") == 1
    with source_sessions() as db:
        assert schema_ready(db.connection(), revision=PREVIOUS)
        old_job = db.get(OpsDurableJob, job["id"])
        token, confirmation = old_job.owner_token, old_job.confirmation_id
        payload = manifest_of(old_job)["payload"]
    before = _inspect(source)
    migrated = database("upgraded", copy=source)
    command.upgrade(cfg, "head")
    upgraded = _inspect(migrated)
    assert upgraded[0] == (HEAD,) and upgraded[-1] == before[-1]
    with pytest.raises(RuntimeError, match="preserve"):
        command.downgrade(cfg, LEGACY)
    assert _inspect(migrated) == upgraded
    assert _inspect(source) == before

    recovered = database("restored", copy=migrated)
    restored_engine = create_engine(f"sqlite:///{recovered}")
    try:
        case.repo.sessions = sessionmaker(restored_engine, expire_on_commit=False)
        def previous_runner_check(db):
            if not schema_ready(db.connection(), revision=PREVIOUS):
                raise CampaignError("SCHEMA_NOT_READY", "The previous runner cannot handle this revision.", status=503)
        case.repo.verify_schema = previous_runner_check
        with pytest.raises(CampaignError, match="previous runner"):
            case.worker.sweep()
        assert case.count("POST") == 1
        case.repo.verify_schema = require_schema
        monkeypatch.setenv("ACE_CAMPAIGN_ADMISSION_ENABLED", "false")
        get_settings.cache_clear()
        case.restart()
        case.tick()
        assert case.job()["status"] == "RECONCILE_REQUIRED"
        assert case.children() == (0, 0, 2)
        who = case.repo.identity()
        scope = Scope(who.account, "TWN", who.account, "WORKER")
        with pytest.raises(JobCenterError):
            case.worker.center.start_post(scope, job["id"], token, confirmation, payload,
                lambda *_: pytest.fail("Stale lease entered the dispatch verifier"), source_branch="STAGED_SIMULATION")
        settlements = []
        case.approve("RECONCILE_READ")
        case.request_reconcile()
        case.reply = case.read_children(received=1, rejected=0)
        case.tick()
        settlements.append(case.children())
        if case.job()["status"] == "RECONCILE_REQUIRED":
            case.request_reconcile()
        else:
            case.approve("TRACK_RECEIPT")
        case.reply = case.read_children(received=2, rejected=0)
        case.tick()
        settlements.append(case.children())
        case.tick()
        assert settlements == [(1, 0, 1), (2, 0, 0)]
        assert case.job()["status"] == "COMPLETED"
        assert case.count("POST") == 1
        assert _inspect(migrated) == upgraded
        _inspect(recovered)
        _evidence("release-recovery.json", {"from": PREVIOUS, "to": HEAD, "downgrade_blocked": True,
            "original_unchanged": True, "restored_copy_integrity": True,
            "received_released_held": [(0, 0, 2), *settlements], "posts_before_restore": 1,
            "posts_after_restore": 0, "stale_lease_denied": True, "previous_runner_schema_denied": True, "reads": case.count("GET")})
    finally:
        restored_engine.dispose()
        engine.dispose()


def test_rollback_on_legacy_only_copy_preserves_queued_job_and_closes_029(database, clock):
    original = database("legacy")
    cfg = config()
    command.upgrade(cfg, LEGACY)
    engine = create_engine(f"sqlite:///{original}")
    sessions = sessionmaker(engine, expire_on_commit=False)
    try:
        job = JobCenter(sessions, clock=clock).create_job(Scope("fixture-027", "TWN", "fixture-027"),
            source_branch="RESCUE_TUNER", source_ref="legacy-026", source_attempt_key="legacy-026",
            action="SIMULATE", target_ref="legacy-target", plan_revision=1, plan_hash="a" * 64,
            manifest={"budget_key": "legacy-budget", "source_send_cap": 1, "payload": {}})
        baseline = _inspect(original)
        clone = database("reversible", copy=original)
        command.upgrade(cfg, "head")
        assert _inspect(clone)[-1] == baseline[-1]
        command.downgrade(cfg, LEGACY)
        downgraded = _inspect(clone)
        assert downgraded[0] == (LEGACY,)
        assert downgraded[-1] == baseline[-1] and _inspect(original) == baseline
        downgraded_engine = create_engine(f"sqlite:///{clone}")
        try:
            with sessionmaker(downgraded_engine)() as db, pytest.raises(CampaignError, match="upgraded"):
                require_schema(db)
            command.upgrade(cfg, "head")
            with sessionmaker(downgraded_engine)() as db:
                require_schema(db)
                saved = db.get(OpsDurableJob, job["id"])
                assert (saved.status, saved.sends_used) == ("QUEUED", 0)
            _evidence("release-rollback.json", {"legacy": LEGACY, "head": HEAD, "reupgrade": True,
                "legacy_job_unchanged": True, "legacy_job_status": "QUEUED", "legacy_job_sends": 0,
                "downgraded_schema_rejects_029": True})
        finally:
            downgraded_engine.dispose()
    finally:
        engine.dispose()


def test_first_receipt_releases_send_owner_on_migrated_schema(database, tmp_path, clock):
    path = database("normal")
    command.upgrade(config(), "head")
    engine = create_engine(f"sqlite:///{path}")
    sessions = sessionmaker(engine, expire_on_commit=False)
    try:
        case = Case(sessions, tmp_path, clock)
        case.plan()
        job_id = case.job()["id"]
        case.approve("DISPATCH")
        case.tick()
        assert case.job()["status"] == "RECEIPT_KNOWN"
        with sessions() as db:
            job = db.get(OpsDurableJob, job_id)
            assert job.receipt_hash and not job.owner_token and not job.lease_expires_at
        case.approve("TRACK_RECEIPT")
        case.tick()
        assert case.job()["status"] == "COMPLETED"
        assert case.children() == (1, 0, 0) and case.count("POST") == 1
        _inspect(path)
    finally:
        engine.dispose()


def test_admission_off_denies_new_work_and_keeps_receipt_reads(durable_case, monkeypatch):
    case = durable_case()
    case.plan()
    case.approve("DISPATCH")
    case.tick()
    assert case.job()["status"] == "RECEIPT_KNOWN"
    draft = case.service.draft("TWN", str(uuid4()), 0, None, DRAFT)
    preview = case.service.preview("TWN", str(uuid4()), draft["revision"], draft["id"])
    monkeypatch.setenv("ACE_CAMPAIGN_ADMISSION_ENABLED", "false")
    get_settings.cache_clear()
    try:
        assert case.service.bootstrap("TWN")["admission_enabled"] is False
        with pytest.raises(CampaignError) as denied:
            case.service.draft("TWN", str(uuid4()), 0, None, DRAFT)
        assert denied.value.code == "CAMPAIGN_ADMISSION_CLOSED"
        with pytest.raises(CampaignError, match="paused"):
            case.service.start("TWN", str(uuid4()), preview["revision"], preview["id"],
                               seal=preview["preview"]["digest"], mode="DURABLE_OFFLINE")
        assert case.service.observe("TWN", case.id)["budget"]["held"] == 1
        case.approve("TRACK_RECEIPT")
        case.tick()
        assert case.children() == (1, 0, 0) and case.count("POST") == 1
    finally:
        get_settings.cache_clear()


def test_pause_before_post_intent_preserves_lease_evidence(durable_case, monkeypatch):
    case = durable_case()
    case.plan()
    case.approve("DISPATCH")

    def toggle(phase):
        if phase == "after_reserve":
            monkeypatch.setenv("ACE_CAMPAIGN_ADMISSION_ENABLED", "false")
            get_settings.cache_clear()

    case.worker.checkpoint = toggle
    try:
        case.tick()
        assert case.children() == (0, 0, 1)
        assert case.job()["status"] == "RESERVED"
        assert case.job()["reason"] == "CAMPAIGN_ADMISSION_CLOSED"
        assert case.count("POST") == 0
    finally:
        get_settings.cache_clear()


def test_http_isolates_scope_and_masks_job_and_preview_secrets(durable_case):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.modules.ops_center.campaign_routes import get_campaign_service
    from app.regular_campaigns.dossier import ensure
    from app.regular_campaigns.models import Campaign

    case = durable_case()
    secret = "fixture-private-value"
    with case.repo.write() as db:
        campaign = db.get(Campaign, case.id)
        campaign.preview = {**campaign.preview, "settings": {**campaign.preview["settings"], "api_key": secret}}
    case.sources.profiles["twn-d1"]["settings"]["api_key"] = secret
    case.plan()
    job = case.job()
    with case.repo.write() as db:
        dispatch = db.scalar(select(Dispatch).filter_by(job_id=job["id"]))
        db.get(GroupWork, dispatch.id).blocking = "Authorization: Bearer " + secret
        campaign = db.get(Campaign, case.id)
        candidate = ensure(db, campaign, {"candidate_id": "root-1", "expression": "rank(close)",
            "settings": case.sources.profiles["twn-d1"]["settings"]}, case.clock(), role="PRIMARY", source="FIXTURE")
        candidate_id = candidate.id
    app.dependency_overrides[get_campaign_service] = lambda: case.service
    path = "/api/ops-center/campaigns/" + case.id
    try:
        client = TestClient(app, base_url="http://127.0.0.1:8766", client=("127.0.0.1", 34121))
        with client:
            for suffix in ("/observer", "/jobs/" + job["id"], "/candidates/" + candidate_id, "/audit", ""):
                response = client.get(path + suffix, params={"region": "TWN"})
                assert response.status_code == 200, response.text
                assert secret not in response.text
                assert "no-store" in response.headers["cache-control"]
            assert client.get(path, params={"region": "USA"}).status_code == 403
            assert client.get(path, params={"region": "TWN", "account": "other"}).status_code == 400
            assert client.get(path, params={"region": "TWN"}, headers={"Origin": "https://example.invalid"}).status_code == 403
            case.owner = "other-fixture-owner"
            assert client.get(path + "/jobs/" + job["id"], params={"region": "TWN"}).status_code == 404
            case.generation = None
            assert client.get(path, params={"region": "TWN"}).status_code == 401
            _evidence("release-access.json", {"redacted_surfaces": ["observer", "job", "dossier", "audit", "campaign"],
                "cache_control": "no-store", "wrong_region": 403, "wrong_account": 404,
                "untrusted_origin": 403, "missing_session": 401, "untrusted_selector": 400})
    finally:
        app.dependency_overrides.pop(get_campaign_service, None)
