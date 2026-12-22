from pathlib import Path
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest
from alembic import command
from alembic.config import Config

from app.core.config import get_settings
from app.regular_campaigns.schema import require_schema
from app.regular_campaigns.errors import CampaignError


def config():
    repo = Path(__file__).resolve().parents[3]
    cfg = Config(str(repo / "alembic.ini"))
    cfg.set_main_option("script_location", str(repo / "migrations"))
    return cfg


def test_migration_preserves_027_rows_and_trigger_inventory(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.ops_center.jobs import BoundaryState, JobCenter, Receipt, Scope, Settlement

    monkeypatch.setenv("ACE_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        dbpath = get_settings().db_path
        cfg = config()
        command.upgrade(cfg, "027_jobcenter_overfit_mcp")
        engine = create_engine(f"sqlite:///{dbpath}")
        from sqlalchemy.orm import sessionmaker
        now = datetime(2026, 12, 18, tzinfo=timezone.utc)
        center = JobCenter(sessionmaker(engine), clock=lambda: now)
        scope = Scope("fixture-account", "TWN", "fixture-account", "SERVICE")
        old = center.create_job(scope, source_branch="RESCUE_TUNER", source_ref="r26",
            source_attempt_key="old", action="SIMULATE", target_ref="alpha",
            plan_revision=1, plan_hash="a"*64, manifest={"budget_key":"b","source_send_cap":2,"payload":{} })
        state = BoundaryState("fixture-account", "TWN", "session-test", 1, "a"*64, True, source_send_cap=2)
        approval = dict(state=state, expires_at=now+timedelta(minutes=15), allowed_operations=["DISPATCH"],
                        approved_send_cap=2)

        def post_intent(row):
            seal = row["approval"]["confirmation_id"]
            verify = lambda db, job: state
            owner = center.reserve_job(scope, row["id"], row["revision"], confirmation_id=seal, verify=verify)
            rev = center.start_post(scope, row["id"], owner, seal, {}, verify, source_branch="RESCUE_TUNER")
            return owner, rev

        confirmed = center.confirm_job(scope, old["id"], old["revision"], **approval)
        owner, posting = post_intent(confirmed)
        rejected = center.record_response(scope, old["id"], owner, posting,
            proof=Settlement(old["id"], "REJECTED", {"fixture": "conclusive"}))
        retry = center.retry_job(scope, old["id"], rejected["revision"], source_attempt_key="retry",
                                 reason="Fixture verified prior rejection", approval=approval)
        owner, posting = post_intent(retry)
        received = center.record_response(scope, retry["id"], owner, posting,
            receipt=Receipt("https://api.worldquantbrain.com/simulations/fake-029"))
        attempt = dict(source_branch="HEURISTICS", source_ref="queue-027",
                       source_attempt_key="check-027", action="CORRELATION", target_ref="alpha-027",
                       plan_revision=1, plan_hash="b"*64,
                       manifest={"budget_key": "corr", "source_send_cap": 1, "payload": {}})
        queued = center.enqueue(scope, alpha_id="alpha-027", check_kind="SELF", subject={},
                                requester=attempt, attempt=attempt)["item"]
        with closing(sqlite3.connect(dbpath)) as raw:
            before = raw.execute("SELECT type,name,sql FROM sqlite_master WHERE tbl_name='ops_durable_jobs' AND type!='table' ORDER BY name").fetchall()
        command.upgrade(cfg, "head")
        command.upgrade(cfg, "head")
        with closing(sqlite3.connect(dbpath)) as raw:
            assert raw.execute("PRAGMA foreign_key_check").fetchall() == []
            assert {row[0] for row in raw.execute("SELECT id FROM ops_durable_jobs")} == {old["id"], retry["id"], queued["job_id"]}
            assert raw.execute("SELECT retry_of_job_id, receipt_hash FROM ops_durable_jobs WHERE id=?",
                               (retry["id"],)).fetchone() == (old["id"], received["receipt"]["id"])
            assert raw.execute("SELECT job_id FROM ops_correlation_queue").fetchone() == (queued["job_id"],)
            assert raw.execute("SELECT type,name,sql FROM sqlite_master WHERE tbl_name='ops_durable_jobs' AND type!='table' ORDER BY name").fetchall() == before
        with Session(engine) as db:
            require_schema(db)
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP TRIGGER trg_campaign_events_no_delete")
            conn.exec_driver_sql("""INSERT INTO regular_campaigns
                (id,owner,region,revision,state,stop_mode,draft)
                VALUES ('keep','fixture-account','TWN',1,'DRAFT','NONE','{}')""")
        with Session(engine) as db, pytest.raises(CampaignError):
            require_schema(db)
        with engine.begin() as conn:
            conn.exec_driver_sql("""INSERT INTO regular_allocation_rounds (campaign_id,arm,number,snapshot)
                                    VALUES ('keep','SINGLE',1,'{}')""")
        with engine.connect() as conn:
            from sqlalchemy.exc import IntegrityError

            for operation in ("UPDATE regular_allocation_rounds SET snapshot='changed'",
                              "DELETE FROM regular_allocation_rounds"):
                with pytest.raises(IntegrityError, match="allocations are immutable"):
                    conn.exec_driver_sql(operation)
                conn.rollback()
        with engine.begin() as conn:
            conn.exec_driver_sql("""INSERT INTO regular_campaign_audit (campaign_id,version,created_at,payload)
                                    VALUES ('keep',1,'2026-12-18T00:00:00Z','{}')""")
        with engine.connect() as conn:
            for operation in ("UPDATE regular_campaign_audit SET payload='changed'", "DELETE FROM regular_campaign_audit"):
                with pytest.raises(IntegrityError, match="audit snapshots are immutable"):
                    conn.exec_driver_sql(operation)
                conn.rollback()
        with pytest.raises(RuntimeError, match="preserve"):
            command.downgrade(cfg, "027_jobcenter_overfit_mcp")
        backup_path = tmp_path / "restored-029.db"
        with closing(sqlite3.connect(dbpath)) as raw, closing(sqlite3.connect(backup_path)) as restored:
            raw.backup(restored)
            assert restored.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert restored.execute("PRAGMA foreign_key_check").fetchall() == []
            assert restored.execute("SELECT state FROM regular_campaigns WHERE id='keep'").fetchone() == ("DRAFT",)
        engine.dispose()
    finally:
        get_settings.cache_clear()
