"""Spec 027 T041 migration, loopback transport, and policy acceptance."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import requests
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

from app.brain import engine as brain
from app.core.config import get_settings
from app.db.base import _sqlite_pragmas
from app.modules import ops_center as routes
from app.ops_center import OpsCenterService
from app.ops_center.jobs import BoundaryState, JobCenter, Scope, Settlement

API = "/api/ops-center"
A, B, ACTOR = "offline-a", "offline-b", "offline-operator"
USA, EUR = "USA", "EUR"
NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
STAMP = "2026-12-17 12:00:00.000000"
R026, R027 = "026_rescue_combo_tuner", "027_jobcenter_overfit_mcp"
ROOT = Path(__file__).resolve().parents[2]
MUTABLE = {"ops_center_policies", "ops_durable_jobs", "ops_correlation_queue"}
IMMUTABLE = {"ops_overfit_reports", "ops_playbook_snapshots", "ops_spc_previews", "ops_center_audit_events"}
TABLES = MUTABLE | IMMUTABLE
TRIGGERS = (
    {f"tr_{table}_no_delete" for table in TABLES}
    | {f"tr_{table}_no_update" for table in IMMUTABLE}
    | {f"tr_{table}_update_guard" for table in MUTABLE}
    | {f"tr_{table}_initial" for table in {"ops_durable_jobs", "ops_correlation_queue"}}
)


def iso(when):
    return when.isoformat(timespec="microseconds").replace("+00:00", "Z")


def cmd(revision=0, **fields):
    return dict(request_id=str(uuid4()), expected_revision=revision, **fields)


def ref(kind, identifier):
    return dict(kind=kind, id=identifier)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    calls = []

    def forbidden(*args, **kwargs):
        calls.append("live BRAIN transport or session check")
        pytest.fail(calls[-1])

    monkeypatch.setattr(requests.Session, "request", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(brain, "ui_session_status", forbidden)
    yield
    assert calls == []


def migration_config():
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("path_separator", "os")
    return config


def sqlite_engine(path):
    engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)
    event.listen(engine, "connect", _sqlite_pragmas)
    return engine


@pytest.fixture(scope="module")
def migrated_db(tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ACE_DATA_DIR", str(tmp_path_factory.mktemp("ops-027-template")))
        get_settings.cache_clear()
        try:
            command.upgrade(migration_config(), R027)
            return get_settings().db_path
        finally:
            get_settings.cache_clear()


class Scenario:
    def __init__(self, engine, app):
        self.engine, self.app = engine, app
        self.sessions = sessionmaker(engine, autoflush=False, expire_on_commit=False)
        self.state = SimpleNamespace(account=A, region=USA, now=NOW, generation="offline-session",
                                     policy_editor=True, gates_passed=True, boundary_overrides={})
        self.sources = {}
        self.center = JobCenter(self.sessions, clock=lambda: self.state.now)
        self.service = OpsCenterService(
            self.sessions, clock=lambda: self.state.now, identity_provider=self.identity,
            permission_provider=self.permitted, source_resolver=self.resolve, boundary_verifier=self.boundary,
            cursor_key=b"offline-ops-027",
        )

    def identity(self):
        return (self.state.account, ACTOR, self.state.region) if self.state.account else None

    def permitted(self, _db, _scope, action):
        return action != "policy.patch" or self.state.policy_editor

    def boundary(self, _db, job):
        # An account-wide scheduler can verify a saved job independently of the
        # region currently selected in the UI.
        facts = dict(account_id=self.state.account, region=job.region, scope_key=job.scope_key,
                     session_generation=self.state.generation, plan_revision=job.plan_revision,
                     plan_hash=job.plan_hash, gates_passed=self.state.gates_passed,
                     source_send_cap=json.loads(job.manifest_json).get("source_send_cap"))
        return BoundaryState(**(facts | self.state.boundary_overrides))

    def resolve(self, _db, account, region, source):
        return self.sources.get((account, region, source["kind"], source["id"]))

    def save(self, kind, identifier, **facts):
        account, region = self.state.account, self.state.region
        self.sources[account, region, kind, identifier] = dict(
            account_id=account, region=region, verified=True, **facts,
        )
        return ref(kind, identifier)

    def scope(self):
        return Scope(self.state.account, self.state.region, ACTOR)

    @property
    def base_url(self):
        return f"http://127.0.0.1:{get_settings().port}"

    def http(self, peer="127.0.0.1"):
        return closing(TestClient(self.app, base_url=self.base_url, client=(peer, 29027),
                                  follow_redirects=False, raise_server_exceptions=False))

    def request(self, method, path, *, status=200, code=None, client=None, **kwargs):
        response = (client or self.client).request(method, API + path, **kwargs)
        assert response.headers["Cache-Control"] == "no-store"
        assert response.status_code == status, response.text
        if code:
            assert set(response.json()) == {"error"}
            error = response.json()["error"]
            assert set(error) == {"code", "message", "details"}
            assert error["code"] == code and error["message"]
            assert isinstance(error["details"], dict)
        return response

    def get(self, path, *, params=None, **kwargs):
        return self.request("GET", path, params={"region": self.state.region} if params is None else params,
                            **kwargs).json()

    def post(self, path, body, *, status=201, **kwargs):
        return self.request("POST", path, status=status, json=body, **kwargs).json()


@pytest.fixture
def scenario(tmp_path, migrated_db, monkeypatch):
    monkeypatch.setenv("ACE_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    path = tmp_path / migrated_db.name
    copyfile(migrated_db, path)
    engine = sqlite_engine(path)
    try:
        from app.main import app

        s = Scenario(engine, app)
        monkeypatch.setitem(app.dependency_overrides, routes.get_ops_center_service, lambda: s.service)
        # TestClient without a lifespan avoids starting the app's background workers.
        with s.http() as s.client:
            yield s
    finally:
        engine.dispose()
        get_settings.cache_clear()


def osm_snapshot(db, account=A, region=USA):
    key = f"{region}/D1"
    identifier = f"snap-{account}-{region}"
    db.execute(
        """INSERT INTO osmosis_snapshots
        (id,account_id,scope_key,source,status,as_of,created_at,snapshot_hash,scope_state_json,
         eligibility_json,rules_json,coverage_json,pnl_json,correlation_json,official_metrics_json)
        VALUES (?,?,?,'IMPORT','COMPLETE',?,?,?,'{}','{}','{}','{}','{}','{}','{}')""",
        (identifier, account, key, STAMP, STAMP, "a" * 64),
    )
    return identifier


def seed_legacy(db):
    db.execute(
        "INSERT INTO rescue_tuner_policies (id,account_id,region,created_at,updated_at) VALUES (?,?,?,?,?)",
        ("policy-026", A, USA, STAMP, STAMP),
    )
    db.execute(
        """INSERT INTO rescue_tuner_audit_events
        (id,account_id,region,occurred_at,actor_id,source,event_type,status,reason,evidence_json)
        VALUES (?,?,?,?,?,'SERVICE','POLICY_CHANGED','OK','Canary policy','{}')""",
        ("audit-026", A, USA, STAMP, ACTOR),
    )
    snapshot = osm_snapshot(db)
    hashes = ("a" * 64, "b" * 64, "c" * 64)
    db.execute(
        """INSERT INTO osmosis_plans
        (id,account_id,scope_key,snapshot_id,action,method,status,feasibility,
         snapshot_hash,config_hash,plan_hash,config_json,allocation_json,target_state_json,
         rollback_plan_json,created_at,sealed_at)
        VALUES ('plan-023',?, 'USA/D1',?,'APPLY','equal_weight','SEALED','FEASIBLE',?,?,?,
                '{}','{}','{}','{}',?,?)""",
        (A, snapshot, *hashes, STAMP, STAMP),
    )
    db.execute(
        """INSERT INTO osmosis_apply_jobs
        (id,account_id,scope_key,plan_id,action,status,holds_scope_lock,confirmation_id,
         snapshot_hash,config_hash,plan_hash,before_state_json,target_state_json,rollback_plan_json,
         created_at,confirmed_at,updated_at)
        VALUES ('job-023',?,'USA/D1','plan-023','APPLY','NEEDS_RECONCILE',1,'approved-023',
                ?,?,?,'{}','{}','{}',?,?,?)""",
        (A, *hashes, STAMP, STAMP, STAMP),
    )
    db.execute(
        """INSERT INTO osmosis_write_receipts
        (id,account_id,scope_key,job_id,alpha_id,status,before_points,target_points,sent_points,
         error_code,created_at,updated_at,sent_at)
        VALUES ('receipt-023',?,'USA/D1','job-023','alpha-023','AMBIGUOUS',100,50,50,'TIMEOUT',?,?,?)""",
        (A, STAMP, STAMP, STAMP),
    )


def legacy_snapshot(db):
    schema = db.execute(
        """SELECT type,name,sql FROM sqlite_master WHERE tbl_name GLOB 'rescue_*'
        OR tbl_name GLOB 'osmosis_*' ORDER BY type,name"""
    ).fetchall()
    return schema, {name: db.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall()
                    for kind, name, _ in schema if kind == "table"}


def check_schema(db, revision, legacy):
    assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(revision,)]
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert legacy_snapshot(db) == legacy
    objects = db.execute("SELECT type,name FROM sqlite_master WHERE tbl_name GLOB 'ops_*'").fetchall()
    if revision == R026:
        assert objects == []
    else:
        assert {name for kind, name in objects if kind == "table"} == TABLES
        assert {name for kind, name in objects if kind == "trigger"} == TRIGGERS
        assert len(TRIGGERS) == 16


def job_attempt(identifier, *, branch="MEMETIC", action="SIMULATE", target="shared-alpha",
                scope_key=None, source_send_cap=2):
    return dict(source_branch=branch, source_ref=identifier, source_attempt_key=f"{identifier}-attempt-1",
                action=action, target_ref=target, plan_revision=3, plan_hash="d" * 64, scope_key=scope_key,
                manifest=dict(budget_key=identifier, source_send_cap=source_send_cap,
                              payload={"target": target, "version": 3}))


def test_alembic_round_trip_preserves_026_and_023(tmp_path, monkeypatch):
    monkeypatch.setenv("ACE_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    config = migration_config()
    try:
        command.upgrade(config, R026)
        path = get_settings().db_path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            seed_legacy(db)
            legacy = legacy_snapshot(db)
            check_schema(db, R026, legacy)

        for revision, migrate in ((R027, command.upgrade), (R026, command.downgrade), (R027, command.upgrade)):
            migrate(config, revision)
            with closing(sqlite3.connect(path)) as db:
                check_schema(db, revision, legacy)
    finally:
        get_settings.cache_clear()


def test_downgrade_refuses_active_dispatch_and_independently_held_slot(scenario):
    s = scenario
    config, scope = migration_config(), s.scope()
    attempt = job_attempt("downgrade-canary")
    item = s.center.enqueue(scope, alpha_id="shared-alpha", check_kind="SELF", subject={},
                            requester=attempt, attempt=attempt)["item"]
    row = s.center.get_job(scope, item["job_id"])
    from datetime import timedelta

    approval = s.center.confirm_job(
        scope, row["id"], row["revision"],
        state=BoundaryState(A, USA, s.state.generation, 3, "d" * 64, True, source_send_cap=2),
        expires_at=NOW + timedelta(minutes=5), allowed_operations=["DISPATCH"], approved_send_cap=2,
    )["approval"]["confirmation_id"]
    claim = s.center.claim_next(scope, item["id"], item["revision"], approval, s.boundary)
    owner = claim["owner_token"]
    posting = s.center.start_post(scope, row["id"], owner, approval, attempt["manifest"]["payload"],
                                  s.boundary, source_branch="MEMETIC")
    with pytest.raises(RuntimeError, match="downgrade blocked"):
        command.downgrade(config, R026)

    proof = Settlement(row["id"], "NOT_ACQUIRED", {"source": "scripted native rejection"})
    failed = s.center.record_response(scope, row["id"], owner, posting, proof=proof)
    assert failed["status"] == "FAILED"
    held = s.center.get_queue_item(scope, item["id"])
    assert held["holds_slot"] is True
    with pytest.raises(RuntimeError, match="downgrade blocked"):
        command.downgrade(config, R026)
    with s.engine.connect() as db:
        assert db.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == R027
        assert db.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        assert db.exec_driver_sql("PRAGMA foreign_key_check").all() == []

    released = s.center.settle_queue(scope, item["id"], held["revision"], "NOT_ACQUIRED", proof=proof,
                                     reason="Verified slot was never acquired")
    assert released["holds_slot"] is False
    command.downgrade(config, R026)
    with s.engine.connect() as db:
        assert db.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == R026
        assert db.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        assert db.exec_driver_sql("PRAGMA foreign_key_check").all() == []


def test_sqlite_guards_reject_cas_scope_edges_and_replacement(scenario):
    s = scenario
    s.request("PATCH", "/policy", json=cmd(reason="Seed policy", changes={"dsr_threshold": 0.9}))
    attempt = job_attempt("trigger-canary")
    item = s.center.enqueue(s.scope(), alpha_id="shared-alpha", check_kind="PP", subject={},
                            requester=attempt, attempt=attempt)["item"]
    with s.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as db:
        assert db.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one() == "wal"
        assert db.exec_driver_sql("PRAGMA recursive_triggers").scalar_one() == 1
        raw = db.connection.driver_connection
        raw.execute(
            """INSERT INTO ops_overfit_reports
            (id,account_id,region,created_at,campaign_ref,as_of,period_from,period_to,policy_revision,
             method_version,input_hash,status,input_json,results_json)
            VALUES ('frozen',?,'USA',?,'campaign',?,'2026-12-16 00:00:00.000000',?,1,
                    '027-oracle',?,'COMPLETE','{}','{}')""", (A, STAMP, STAMP, STAMP, "a" * 64),
        )
        statements = [
            ("ops_center_policies: update_guard", "UPDATE ops_center_policies SET dsr_threshold=0.8"),
            ("ops_center_policies: update_guard",
             "UPDATE ops_center_policies SET account_id='forged',revision=revision+1"),
            ("ops_center_policies: no_delete",
             "INSERT OR REPLACE INTO ops_center_policies (id,account_id,created_at,updated_at) "
             "SELECT 'replacement',account_id,created_at,updated_at FROM ops_center_policies"),
            ("ops_durable_jobs: update_guard",
             "UPDATE ops_durable_jobs SET status='COMPLETED',revision=revision+1"),
            ("ops_durable_jobs: update_guard", "UPDATE ops_durable_jobs SET plan_hash=printf('%064d',0)"),
            ("ops_correlation_queue: update_guard",
             "UPDATE ops_correlation_queue SET priority=2,revision=revision+1"),
            ("ops_correlation_queue: update_guard", "UPDATE ops_correlation_queue SET updated_at=updated_at"),
            ("ops_overfit_reports: no_update", "UPDATE ops_overfit_reports SET results_json='{\"changed\":true}'"),
            ("ops_overfit_reports: no_delete", "DELETE FROM ops_overfit_reports"),
            ("ops_overfit_reports: no_delete",
             "INSERT OR REPLACE INTO ops_overfit_reports SELECT * FROM ops_overfit_reports"),
            ("ops_center_audit_events: no_update", "UPDATE ops_center_audit_events SET reason='changed'"),
            ("ops_center_audit_events: no_delete", "DELETE FROM ops_center_audit_events"),
        ]
        for message, sql in statements:
            with pytest.raises(sqlite3.IntegrityError, match=message):
                raw.execute(sql)

        assert raw.execute("SELECT revision,dsr_threshold FROM ops_center_policies").fetchone() == (1, 0.9)
        assert raw.execute("SELECT status,sends_used FROM ops_durable_jobs").fetchone() == ("QUEUED", 0)
        assert raw.execute("SELECT priority,revision FROM ops_correlation_queue").fetchone() == (1, item["revision"])
        assert raw.execute("SELECT results_json FROM ops_overfit_reports").fetchone() == ("{}",)
        assert raw.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("headers", [
    {"Host": "external.example"},
    {"Host": "127.0.0.1:1"},
    {"Origin": "https://external.example"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Mode": "navigate"},
])
def test_transport_rejects_host_origin_and_fetch_metadata(scenario, headers):
    scenario.request("GET", "/policy", headers=headers, status=403, code="LOCAL_ACCESS_DENIED")


def test_transport_peer_headers_preflight_and_routes(scenario):
    from app.modules.meta import NAV

    s = scenario
    with s.http(peer="192.0.2.10") as remote:
        s.request("GET", "/policy", client=remote, headers={"X-Forwarded-For": "127.0.0.1"},
                  status=403, code="LOCAL_ACCESS_DENIED")
    host = s.base_url.split("://")[1]
    for headers in ([("Host", host), ("Host", host)], [("Origin", s.base_url), ("Origin", s.base_url)]):
        s.request("GET", "/policy", headers=headers, status=403, code="LOCAL_ACCESS_DENIED")

    s.state.account = None
    s.request("GET", "/policy", status=401, code="AUTH_REQUIRED")
    preflight = {"Origin": get_settings().frontend_dev_origin, "Access-Control-Request-Method": "PATCH",
                 "Access-Control-Request-Headers": "Content-Type, X-Trace-ID"}
    allowed = s.request("OPTIONS", "/policy", headers=preflight, status=204)
    assert allowed.content == b"" and allowed.headers["Access-Control-Allow-Origin"] == preflight["Origin"]
    assert set(allowed.headers["Access-Control-Allow-Methods"].split(", ")) == {"GET", "PATCH"}
    s.request("OPTIONS", "/policy", headers=preflight | {"Access-Control-Request-Method": "DELETE"},
              status=400, code="INVALID_INPUT")
    s.request("OPTIONS", "/policy", headers=preflight | {"Access-Control-Request-Headers": "X-Account-ID"},
              status=400, code="INVALID_INPUT")
    s.request("OPTIONS", "/policy", headers=preflight | {"Origin": "https://external.example"},
              status=403, code="LOCAL_ACCESS_DENIED")
    for suffix in ("", "/", "/missing/subroute", "/api/ops-center/policy"):
        s.request("GET", suffix, status=404, code="NOT_FOUND")
    response = s.request("DELETE", "/policy", status=405, code="METHOD_NOT_ALLOWED")
    assert set(response.headers["Allow"].split(", ")) == {"GET", "PATCH", "OPTIONS"}
    rpc = s.request("GET", "/mcp/rpc", status=405, code="METHOD_NOT_ALLOWED")
    assert set(rpc.headers["Allow"].split(", ")) == {"POST", "OPTIONS"}

    paths = s.app.openapi()["paths"]
    assert API + "/policy" in paths
    assert not any(path.count(API) > 1 or path.startswith("/api/api/ops-center") for path in paths)
    entry, = [item for group in NAV for item in group["items"] if item["path"] == "/ops-center"]
    assert entry["ready"] is True


@pytest.mark.parametrize("body", [
    b'{"changes":{"dsr_threshold":0.9,"dsr_threshold":0.99}}',
    b'{"changes":{"dsr_threshold":NaN}}',
    b'{"changes":{"dsr_threshold":Infinity}}',
    b'{"changes":{"dsr_threshold":1e999}}',
    b'{"reason":"\xff"}',
    b'{"changes":{"nested":{"x-Caller_ID":"forged"}}}',
    b'{"account_id":"forged"}',
    b'[]',
])
def test_transport_rejects_bad_json_and_nested_selectors(scenario, body):
    scenario.request("PATCH", "/policy", content=body, headers={"Content-Type": "application/json"},
                     status=400, code="INVALID_INPUT")


def test_transport_rejects_query_and_header_selectors(scenario):
    s = scenario
    for query in ("/jobs?region=USA&region=USA", "/jobs?region=USA&limit=1&limit=2",
                  "/jobs?region=USA&X-Actor_Id=forged", "/jobs?region=USA&unknown=1"):
        s.request("GET", query, status=400, code="INVALID_INPUT")
    s.request("GET", "/policy", headers={"X-Account_ID": "forged"}, status=400, code="INVALID_INPUT")
    s.request("PATCH", "/policy", content="{}", headers={"Content-Type": "text/plain"},
              status=400, code="INVALID_INPUT")


def test_policy_cas_replay_and_audit(scenario):
    s = scenario
    initial = s.get("/policy", params={})
    assert (initial["revision"], initial["updated_at"], initial["brain_calls"]) == (0, None, 0)
    assert (initial["dsr_threshold"], initial["pbo_threshold"]) == (0.95, 0.30)
    with s.engine.connect() as db:
        for table in ("ops_center_policies", "ops_center_audit_events"):
            assert db.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar_one() == 0

    body = cmd(reason="Tighten DSR for the offline study", changes={"dsr_threshold": 0.97})
    s.state.policy_editor = False
    s.request("PATCH", "/policy", json=body, status=403, code="POLICY_DENIED")
    assert s.get("/policy", params={}) == initial
    s.state.policy_editor = True
    changed = s.request("PATCH", "/policy", json=body).json()
    assert changed == initial | {"revision": 1, "dsr_threshold": 0.97, "updated_at": iso(NOW)}
    s.request("PATCH", "/policy", json=cmd(1, reason="No change", changes=body["changes"]),
              status=400, code="INVALID_INPUT")
    stale = s.request("PATCH", "/policy", json=cmd(reason="Stale", changes={"dsr_threshold": 0.98}),
                      status=409, code="REVISION_CONFLICT")
    assert stale.json()["error"]["details"]["current_revision"] == 1
    s.request("PATCH", "/policy", json=body | {"reason": "Changed intent"}, status=409, code="HASH_MISMATCH")
    assert s.request("PATCH", "/policy", json=body).json() == changed
    s.state.policy_editor = False
    s.request("PATCH", "/policy", json=body, status=403, code="POLICY_DENIED")
    s.state.policy_editor = True

    events = s.get("/history", params={"view": "account"})["items"]
    mutation, = [e for e in events if e["event_type"] == "POLICY_CHANGED"]
    assert (mutation["actor_id"], mutation["reason"], mutation["status"]) == (ACTOR, body["reason"], "OK")
    assert mutation["evidence"] == {"before": initial, "after": changed}
    assert {(e["status"], e["reason"]) for e in events if e["event_type"] == "COMMAND_CALL"} >= {
        ("REPLAY", "policy.patch"), ("CONFLICT", "HASH_MISMATCH"), ("CONFLICT", "REVISION_CONFLICT"),
    }
    with s.engine.connect() as db:
        persisted, = db.exec_driver_sql(
            "SELECT request_hash FROM ops_center_audit_events WHERE request_id=?", (body["request_id"],)
        ).scalars()
        assert len(persisted) == 64 and int(persisted, 16) > 0
    s.state.account = B
    assert s.get("/policy", params={}) == initial


def test_policy_audit_failure_is_atomic_and_does_not_claim_request_id(scenario):
    s = scenario
    initial = s.get("/policy", params={})
    body = cmd(reason="Audit must commit", changes={"pbo_threshold": 0.25})
    with s.engine.begin() as db:
        db.exec_driver_sql(
            """CREATE TRIGGER inject_policy_audit_failure BEFORE INSERT ON ops_center_audit_events
            WHEN NEW.event_type='POLICY_CHANGED' BEGIN SELECT RAISE(ABORT,'injected audit failure'); END"""
        )
    s.request("PATCH", "/policy", json=body, status=500, code="AUDIT_UNAVAILABLE")
    assert s.get("/policy", params={}) == initial
    with s.engine.begin() as db:
        assert db.exec_driver_sql("SELECT count(*) FROM ops_center_audit_events WHERE request_id=?",
                                  (body["request_id"],)).scalar_one() == 0
        db.exec_driver_sql("DROP TRIGGER inject_policy_audit_failure")
    assert s.request("PATCH", "/policy", json=body).json() == initial | {
        "revision": 1, "pbo_threshold": 0.25, "updated_at": iso(NOW),
    }
