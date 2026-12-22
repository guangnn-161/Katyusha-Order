"""Spec 027 T024 offline MCP, Osmosis and SPC acceptance."""

import io
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from uuid import uuid4
from zoneinfo import ZoneInfoNotFoundError

import pytest
from sqlalchemy import func, select

from app.db import models as M
from app.ops_center import MCPCaller, MCPServer, serve_stdio
from app.ops_center import osmosis_safety
from app.osmosis.service import OsmosisService, OsmosisServiceError
from app.quality_guards.service import _policy as radar_policy
from test_ops_center_027 import (
    A, API, B, EUR, NOW, ROOT, USA, cmd, iso, job_attempt, migrated_db, offline, osm_snapshot, scenario,
)
from test_ops_center_jobs_027 import create_job
from test_ops_center_knowledge_027 import PERIOD, alpha, attempt, save_ledger, save_playbook, usage
from test_osmosis_023 import HASHES, OWNER, FakeOsmosisGateway, policy, seed_pool
from test_quality_guards_025 import settings

VERSION = "2025-11-25"
ALICE, BOB = "offline-alice", "offline-bob"
TOKEN_A, TOKEN_B = "fixture-capability-one", "fixture-capability-two"
OSMOSIS_TOOL, QUEUE_TOOL = "katyusha_osmosis_preview", "katyusha_queue_enqueue"
ORDER_POLICY, QUEUE_POLICY = "mcp_osmosis_preview", "mcp_queue_enqueue"
READ_TOOLS = {
    "katyusha_catalog_search", "katyusha_alpha_dossier", "katyusha_staging_summary",
    "katyusha_preflight_check", "katyusha_radar_status", "katyusha_job_status",
    "katyusha_cost_roi_summary", "katyusha_playbook_query",
}
SCOPE = {"region": USA, "scope_key": f"{USA}/D1"}
LOCK = "/osmosis-safety/lock-status"
ORDER = "/osmosis-safety/order-preview"
SPC = "/osmosis-safety/spc-preview"


@pytest.fixture
def callers(monkeypatch):
    provisioned = {
        TOKEN_A: {"caller_id": ALICE, "capabilities": ["read", ORDER_POLICY, QUEUE_POLICY]},
        TOKEN_B: {"caller_id": BOB, "capabilities": ["read"]},
    }
    monkeypatch.setenv("KATYUSHA_MCP_CALLERS", json.dumps(provisioned))
    return provisioned


def envelope(method, params=None, *, request_id=1):
    message = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        message["params"] = params
    if request_id is not None:
        message["id"] = request_id
    return message


def initialize(version=VERSION, *, request_id=1):
    return envelope("initialize", {"protocolVersion": version, "capabilities": {},
                                  "clientInfo": {"name": "offline-tests", "version": "1"}}, request_id=request_id)


def invocation(name, args, *, request_id=1):
    return envelope("tools/call", {"name": name, "arguments": args}, request_id=request_id)


def mcp_headers(token=TOKEN_A):
    return {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}


def rpc(s, message, *, token=TOKEN_A, headers=None, status=200, **kwargs):
    response = s.request("POST", "/mcp/rpc", json=message, headers=mcp_headers(token) | (headers or {}),
                         status=status, **kwargs)
    assert response.headers["x-katyusha-brain-calls"] == "0"
    assert "mcp-session-id" not in response.headers
    if status == 202:
        assert response.content == b""
        return None
    assert response.headers["content-type"] == "application/json"
    return response.json()


def tool_data(reply, *, error=None):
    assert reply["jsonrpc"] == "2.0" and "result" in reply, reply
    result = reply["result"]
    data = result["structuredContent"]
    content, = result["content"]
    assert content["type"] == "text" and json.loads(content["text"]) == data
    assert result["isError"] is (error is not None)
    assert data["brain_calls"] == 0
    if error:
        assert data["code"] == error and data["message"] and data["reason"]
    return data


def assert_rpc_error(reply, code, request_id):
    assert reply["jsonrpc"] == "2.0" and reply["id"] == request_id
    assert reply["error"]["code"] == code and reply["error"]["message"]
    assert "result" not in reply


def framing(messages):
    return b"".join(json.dumps(message).encode("utf-8") + b"\n" for message in messages)


def replies(stdout):
    assert stdout.endswith(b"\n")
    assert b"\r" not in stdout
    return [json.loads(line) for line in stdout.splitlines()]


def audit_rows(s):
    with s.sessions() as db:
        audit = M.OpsCenterAuditEvent
        rows = list(db.scalars(select(audit).where(audit.event_type == "MCP_CALL").order_by(audit.ingest_seq)))
    assert all(type(row.latency_ms) is int and row.latency_ms >= 0 for row in rows)
    return [(row.account_id, row.region, row.actor_id, row.channel, row.tool_name, row.status, row.reason)
            for row in rows]


def assert_local_only(s, *, jobs=0, items=0, native_jobs=0):
    with s.sessions() as db:
        assert db.scalar(select(func.count()).select_from(M.OpsDurableJob)) == jobs
        assert db.scalar(select(func.count()).select_from(M.OpsCorrelationQueueItem)) == items
        assert db.scalar(select(func.count()).select_from(M.OsmosisApplyJob)) == native_jobs
        assert db.scalar(select(func.count()).select_from(M.OpsDurableJob).where(
            M.OpsDurableJob.confirmation_id.is_not(None),
        )) == 0
        assert not any(row.holds_slot for row in db.scalars(select(M.OpsCorrelationQueueItem)))


def test_mcp_http_stateless_protocol_and_quarantined_transport_denials(scenario, callers):
    s = scenario
    probe = s.request("GET", "/mcp/rpc", headers=mcp_headers(), status=405, code="METHOD_NOT_ALLOWED")
    assert probe.headers["allow"] == "POST, OPTIONS"
    # HTTP permits requests without prior initialization and negotiates no session ID.
    assert rpc(s, envelope("ping"), token=TOKEN_B, headers={"MCP-Protocol-Version": VERSION})["result"] == {}
    hello = rpc(s, initialize(request_id="hello"))
    assert hello["id"] == "hello" and hello["result"] == {
        "protocolVersion": VERSION, "serverInfo": {"name": "katyusha-ops-center", "version": "1.0.0"},
        "capabilities": {"tools": {"listChanged": False}},
    }
    assert rpc(s, envelope("notifications/initialized", request_id=None), status=202) is None
    assert_rpc_error(rpc(s, initialize("1900-01-01")), -32602, 1)
    assert_rpc_error(rpc(s, envelope("unsupported")), -32601, 1)
    assert_rpc_error(rpc(s, [envelope("ping")]), -32600, None)

    name, args = "katyusha_catalog_search", {"region": USA, "query": "missing"}
    call = invocation(name, args)
    with s.http(peer="192.0.2.27") as remote:
        rpc(s, call, client=remote, status=403, code="LOCAL_ACCESS_DENIED")
    rpc(s, call, token="invalid-local-credential", status=401, code="AUTH_REQUIRED")
    assert_rpc_error(rpc(s, call, headers={"MCP-Protocol-Version": "1900-01-01"}, status=400), -32600, None)
    assert_rpc_error(rpc(s, invocation(name, args | {"caller_id": BOB})), -32602, 1)
    malformed = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{},"params":{}}'
    bad = s.request("POST", "/mcp/rpc", headers=mcp_headers() | {"Content-Type": "application/json"},
                    content=malformed, status=400)
    assert_rpc_error(bad.json(), -32700, None)
    assert_rpc_error(rpc(s, invocation(name, args | {"limit": True})), -32602, 1)
    tool_data(rpc(s, invocation("private-unknown-name", args)), error="NOT_FOUND")
    tool_data(rpc(s, invocation(name, args | {"region": EUR}), token=TOKEN_B), error="AUTH_REQUIRED")
    missing = tool_data(rpc(s, call, token=TOKEN_B))
    assert (missing["items"], missing["status"], missing["reason"], missing["source"]) == (
        [], "INCOMPLETE", "CATALOG_EVIDENCE_UNAVAILABLE", "LOCAL_CATALOG",
    )

    unverified = (None, None, "@UNVERIFIED", "HTTP_MCP")
    alice = (A, USA, ALICE, "HTTP_MCP")
    assert audit_rows(s) == [
        (*unverified, "@REJECTED", "DENIED", "LOCAL_ACCESS_DENIED"),
        (*unverified, "@REJECTED", "DENIED", "AUTH_REQUIRED"),
        (*unverified, "@REJECTED", "DENIED", "INVALID_INPUT"),
        (*unverified, "@REJECTED", "ERROR", "INVALID_INPUT"),
        (*unverified, "@REJECTED", "ERROR", "PARSE_ERROR"),
        (*alice, name, "ERROR", "INVALID_INPUT"),
        (*alice, "@REJECTED", "DENIED", "UNKNOWN_TOOL"),
        (*unverified, name, "DENIED", "AUTH_REQUIRED"),
        (A, USA, BOB, "HTTP_MCP", name, "OK", "MCP_INVOCATION"),
    ]
    assert s.get("/history", params={"view": "account", "event_type": "MCP_CALL"})["items"] == []
    visible = s.get("/history", params={"region": USA, "event_type": "MCP_CALL"})["items"]
    assert [(row["actor_id"], row["status"]) for row in visible] == [(BOB, "OK"), (ALICE, "DENIED"), (ALICE, "ERROR")]
    assert all(row["channel"] == "HTTP_MCP" and type(row["latency_ms"]) is int for row in visible)
    assert all(secret not in json.dumps(visible) for secret in (TOKEN_A, TOKEN_B, "private-unknown-name"))
    assert_local_only(s)


def seed_staging_and_radar(s, account, region, identifier):
    now = NOW.replace(tzinfo=None)
    classification_id, staging_id, radar_id = (str(uuid4()) for _ in range(3))
    with s.sessions.begin() as db:
        radar_policy(db, account, region, now)
        db.add(M.SubmissionClassification(
            id=classification_id, account_id=account, region=region, alpha_id=identifier, delay=1,
            evidence_hash="a" * 64, evaluated_at=now, created_at=now, language="FASTEXPR",
            operator_count_source="LOCAL", combined_label="REGULAR", ac10_submit_locked=False, description_missing=False,
            **dict.fromkeys(("expression_budget_json", "track_results_json", "native_checks_json",
                             "local_corr_json", "description_check_json", "free_operators_json", "datasets_json"), "{}"),
            **dict.fromkeys(("excluded_grouping_fields_json", "fields_json",
                             "regular_blockers_json", "pp_blockers_json", "atom_blockers_json",
                             "pp_themes_matched_json"), "[]"),
        ))
        db.flush()
        db.add(M.SubmissionStagingItem(
            id=staging_id, account_id=account, region=region, alpha_id=identifier, delay=1,
            classification_id=classification_id, track="REGULAR", status="STAGED", priority_order=1,
            created_at=now, updated_at=now, staged_at=now,
            **dict.fromkeys(("metrics_json", "native_checks_json", "local_corr_json", "mutual_corr_json"), "{}"),
        ))
        db.add(M.QualityRadarSnapshot(
            id=radar_id, account_id=account, region=region, direction_key=identifier, direction_kind="CAMPAIGN",
            request_id=str(uuid4()), request_hash="b" * 64, input_hash="c" * 64, signal="GREEN", dsi=0.8,
            as_of=now, created_at=now, input_json="{}", metrics_json='{"coverage":{"observed":9}}',
            guards_json="[]", comparison_json="{}",
        ))
    return radar_id


def test_mcp_eight_read_tools_project_verified_scope_on_http_and_stdio(scenario, callers):
    s = scenario
    owned, hidden, foreign = "visible-alpha", "hidden-eur", "hidden-account"
    M.SimResult.__table__.create(s.engine, checkfirst=True)
    M.FieldAvailability.__table__.create(s.engine, checkfirst=True)
    with s.sessions.begin() as db:
        for account, region, identifier in ((A, USA, owned), (A, EUR, hidden), (B, USA, foreign)):
            db.add(M.SimResult(alpha_id=identifier, alpha_owner=account, region=region, universe="TOP3000",
                               expression="rank(close)", created_at=NOW.timestamp()))
        for region, identifier in ((USA, "fixture_close"), (EUR, "fixture_hidden")):
            db.add(M.FieldAvailability(field_id=identifier, region=region, delay=1, universe="TOP3000",
                                       last_verified=NOW.timestamp()))
    radar_id = seed_staging_and_radar(s, A, USA, owned)
    foreign_radar = seed_staging_and_radar(s, B, USA, foreign)
    seed_staging_and_radar(s, A, EUR, hidden)
    candidate = s.save("PREFLIGHT_CANDIDATE", "saved-candidate", expression="rank(fixture_close)",
                       settings=settings(USA), source="saved-research", as_of=iso(NOW))
    job, _ = create_job(s)
    s.state.account = B
    foreign_job, _ = create_job(s)
    s.state.account = A
    save_ledger(s, region=USA, attempts=[attempt("memetic", "us-sim")],
                events=[usage("memetic", "us-tokens", tokens=17, cost=None)])
    save_playbook(s, [alpha(owned), alpha(hidden, region=EUR)])
    s.service.publish_playbook(**cmd())

    tool_args = {
        "katyusha_catalog_search": {"query": "fixture_", "kind": "FIELD"},
        "katyusha_alpha_dossier": {"alpha_id": owned},
        "katyusha_staging_summary": {"status": "STAGED"},
        "katyusha_preflight_check": {"candidate_ref": candidate["id"]},
        "katyusha_radar_status": {"snapshot_id": radar_id},
        "katyusha_job_status": {"job_id": job["id"]},
        "katyusha_cost_roi_summary": PERIOD,
        "katyusha_playbook_query": {"version": 1, "operator": "rank", "dataset": "prices"},
    }
    assert set(tool_args) == READ_TOOLS
    discovery = s.get("/mcp/tools", headers=mcp_headers(), params={"region": USA})
    assert discovery["brain_calls"] == discovery["policy_revision"] == 0
    assert {tool["name"] for tool in discovery["tools"] if tool["enabled"]} == READ_TOOLS
    assert {tool["name"] for tool in discovery["tools"] if tool["denied_reason"]} == {OSMOSIS_TOOL, QUEUE_TOOL}
    listed = rpc(s, envelope("tools/list"))["result"]["tools"]
    assert {item["name"] for item in listed} == READ_TOOLS
    for descriptor in listed:
        assert descriptor["annotations"]["readOnlyHint"] is True
        assert descriptor["inputSchema"]["additionalProperties"] is False
        assert "region" in descriptor["inputSchema"]["required"]
        assert "brain_calls" in descriptor["outputSchema"]["required"]

    messages = [invocation(name, {"region": USA, **args}, request_id=name) for name, args in tool_args.items()]
    http = [rpc(s, message, headers={"MCP-Protocol-Version": VERSION}) for message in messages]
    server = MCPServer(
        s.service, credentials={
            token: MCPCaller(record["caller_id"], frozenset(record["capabilities"])) for token, record in callers.items()
        },
    )
    stdout = io.BytesIO()
    serve_stdio(server, io.BytesIO(framing([
        envelope("tools/list", request_id="early"), initialize("1900-01-01", request_id="old"),
        initialize(request_id="hello"), envelope("tools/list", request_id="premature"),
        envelope("notifications/initialized", request_id=None), envelope("tools/list", request_id="ready"),
        envelope("unsupported", request_id="unknown"), *messages,
    ])), stdout, credential=TOKEN_B)
    early, old, hello, premature, ready, unknown, *stdio = replies(stdout.getvalue())
    assert_rpc_error(early, -32600, "early")
    assert_rpc_error(old, -32602, "old")
    assert hello["result"]["protocolVersion"] == VERSION
    assert_rpc_error(premature, -32600, "premature")
    assert ready["result"]["tools"] == listed
    assert_rpc_error(unknown, -32601, "unknown")
    assert stdio == http
    assert [out["id"] for out in http] == list(tool_args)
    catalog, dossier, staging, preflight, radar, job_status, roi, playbook = map(tool_data, http)

    field, = catalog["items"]
    assert (field["field_id"], field["region"], field["source"], field["as_of"]) == (
        "fixture_close", USA, "LOCAL_CATALOG", iso(NOW),
    )
    assert catalog["status"] == "OK"
    assert dossier["status"] == "OK" and dossier["alpha_id"] == owned
    assert dossier["dossier"]["overview"]["profile"]["region"] == USA
    assert dossier["links"]["dossier_url"] == f"/results?source=all&alpha={owned}"
    item, = staging["items"]
    assert (item["alpha_id"], item["region"], item["status"]) == (owned, USA, "STAGED")
    assert staging["coverage"] == {"matched": 1, "returned": 1, "reason": None}
    verdict, = preflight["results"]
    assert verdict["candidate_id"] == candidate["id"] and verdict["status"] == "PASS"
    assert verdict["settings_context"]["settings"]["region"] == USA
    assert verdict["reasons"] == verdict["warnings"] == []
    assert preflight["source_refs"] == [candidate | {"source": "saved-research", "as_of": iso(NOW)}]
    assert radar["status"] == "OK" and radar["snapshot"]["id"] == radar_id
    assert (radar["snapshot"]["region"], radar["snapshot"]["signal"], radar["snapshot"]["dsi"]) == (USA, "GREEN", 0.8)
    assert radar["snapshot"]["metrics"] == {"coverage": {"observed": 9}}
    assert "account_id" not in radar["snapshot"] and "request_hash" not in radar["snapshot"]
    assert (job_status["id"], job_status["status"], job_status["receipt"], job_status["approval"]) == (
        job["id"], "QUEUED", None, None,
    )
    assert isinstance(job_status["blockers"], list)
    assert (roi["branches"]["memetic"]["simulation_count"], roi["branches"]["memetic"]["tokens"],
            roi["branches"]["memetic"]["events_missing_cost"]) == (1, 17, 1)
    assert roi["branches"]["memetic"]["metrics"]["cost_per_survivor"]["value"] is None
    exemplar, = playbook["items"]
    assert (playbook["version"], exemplar["alpha_id"], exemplar["region"], exemplar["source_id"]) == (1, owned, USA, owned)
    assert exemplar["links"]["dossier_url"] == dossier["links"]["dossier_url"]

    for name, argument in (("katyusha_alpha_dossier", {"alpha_id": foreign}),
                           ("katyusha_radar_status", {"snapshot_id": foreign_radar}),
                           ("katyusha_job_status", {"job_id": foreign_job["id"]})):
        tool_data(rpc(s, invocation(name, {"region": USA, **argument})), error="NOT_FOUND")
    assert audit_rows(s) == [
        *((A, USA, ALICE, "HTTP_MCP", name, "OK", "MCP_INVOCATION") for name in tool_args),
        *((A, USA, BOB, "STDIO_MCP", name, "OK", "MCP_INVOCATION") for name in tool_args),
        *((A, USA, ALICE, "HTTP_MCP", name, "DENIED", "NOT_FOUND") for name in (
            "katyusha_alpha_dossier", "katyusha_radar_status", "katyusha_job_status",
        )),
    ]
    assert_local_only(s, jobs=2)
    with s.sessions() as db:
        assert db.scalar(select(func.count()).select_from(M.QualityPreflightRun)) == 0



def test_mcp_runner_keeps_stdout_framed_and_logs_to_stderr(scenario, callers, tmp_path):
    s = scenario
    job, _ = create_job(s)
    secrets = tmp_path / "offline-home" / "secrets"
    secrets.mkdir(parents=True)
    session_marker = secrets / "session.pkl"
    session_marker.write_text("metadata-only fixture", encoding="utf-8")
    (secrets / "brain-profile.json").write_text(
        json.dumps({"user_id": A, "session_mtime": session_marker.stat().st_mtime}), encoding="utf-8",
    )
    # Run the actual launcher with an isolated home and fail explicitly on child-process network use.
    bootstrap = """
import logging
import runpy
import socket
import sys
from pathlib import Path

import httpx
import requests

def offline(*args, **kwargs):
    raise AssertionError("Unexpected network access in the offline MCP launcher")

Path.home = classmethod(lambda cls: Path(sys.argv[1]))
socket.create_connection = requests.Session.request = offline
httpx.HTTPTransport.handle_request = httpx.AsyncHTTPTransport.handle_async_request = offline

from app.brain import engine
from app.ops_center import mcp_server

engine.ui_session_status = offline
load_callers = mcp_server.load_callers

def noisy_configuration():
    print("offline launcher configuration loaded")
    logging.getLogger("offline-mcp-fixture").info("offline launcher log")
    return load_callers()

mcp_server.load_callers = noisy_configuration
runpy.run_path("run_mcp_server.py", run_name="__main__")
"""
    environment = os.environ | {"KATYUSHA_MCP_REGION": USA, "KATYUSHA_MCP_STDIO_TOKEN": TOKEN_B}
    messages = framing([
        initialize(request_id="startup"), envelope("notifications/initialized", request_id=None),
        invocation("katyusha_job_status", {"region": USA, "job_id": job["id"]}, request_id="job"),
    ])
    command = [sys.executable, "-B", "-c", bootstrap, str(secrets.parent)]
    completed = subprocess.run(command, cwd=ROOT / "backend", env=environment, input=messages,
                               capture_output=True, timeout=30, check=False)
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    hello, result = replies(completed.stdout)
    assert hello["id"] == "startup" and hello["result"]["protocolVersion"] == VERSION
    assert result["id"] == "job" and tool_data(result)["id"] == job["id"]
    assert b"offline launcher configuration loaded" in completed.stderr
    assert b"offline launcher log" in completed.stderr
    assert audit_rows(s) == [(A, USA, BOB, "STDIO_MCP", "katyusha_job_status", "OK", "MCP_INVOCATION")]

    rejected = subprocess.run(command, cwd=ROOT / "backend", input=messages, capture_output=True, timeout=30,
                              env=environment | {"KATYUSHA_MCP_STDIO_TOKEN": "unknown-secret"}, check=False)
    assert rejected.returncode == 1 and rejected.stdout == b""
    assert b"Local MCP startup, authentication or transport failed." in rejected.stderr
    for stream in (completed.stdout, completed.stderr, rejected.stderr):
        assert all(secret.encode() not in stream for secret in (TOKEN_A, TOKEN_B, "unknown-secret"))


def native_gateway(s):
    gateway = FakeOsmosisGateway()
    gateway.account = A
    gateway.rows[A], gateway.rules[A] = gateway.rows[OWNER], gateway.rules[OWNER]
    native = OsmosisService(s.sessions, gateway=gateway, clock=lambda: s.state.now)
    return native, gateway


def clear_plan(s):
    native, gateway = native_gateway(s)
    gateway.add("to-clear", 30)
    snapshot = native.capture_snapshot(A, SCOPE["scope_key"], include_pnl=False, include_correlations=False)
    return native.preview_clear_plan(A, snapshot["id"])


def queue_arguments(s):
    identifier, subject = "saved-check", "offline-queue-alpha"
    source = s.save("CORRELATION_REQUEST", identifier, alpha_id=subject, check_kind="SELF",
                    attempt=job_attempt(identifier, action="CHECK", target=subject),
                    requester={"source_ref": identifier, "source_branch": "MEMETIC"})
    return cmd(region=USA, alpha_id=subject, check_kind="SELF", source_ref=source)


def test_mcp_preview_policy_cas_and_unconfirmed_queue_proposal(scenario, callers):
    s = scenario
    plan = clear_plan(s)
    order = cmd(1, **SCOPE, plan_ref=plan["id"])
    queue = queue_arguments(s)
    for name, args in ((OSMOSIS_TOOL, order), (QUEUE_TOOL, queue)):
        tool_data(rpc(s, invocation(name, args)), error="POLICY_DENIED")
    assert_local_only(s)

    barrier = Barrier(2, timeout=10)

    def enable(flag):
        with s.http() as client:
            barrier.wait()
            return client.patch(API + "/policy", json=cmd(reason=f"Approve {flag}", changes={flag: True}))

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = dict(zip((ORDER_POLICY, QUEUE_POLICY), pool.map(enable, (ORDER_POLICY, QUEUE_POLICY)), strict=True))
    assert sorted(response.status_code for response in attempts.values()) == [200, 409]
    winner = next(name for name, response in attempts.items() if response.status_code == 200)
    loser = next(name for name in attempts if name != winner)
    assert attempts[loser].json()["error"]["code"] == "REVISION_CONFLICT"
    assert attempts[loser].json()["error"]["details"]["current_revision"] == 1
    first = s.get("/policy", params={})
    assert (first["revision"], first[winner], first[loser]) == (1, True, False)
    disabled_name, disabled_args = (OSMOSIS_TOOL, order) if loser == ORDER_POLICY else (QUEUE_TOOL, queue)
    tool_data(rpc(s, invocation(disabled_name, disabled_args)), error="POLICY_DENIED")
    second = s.request("PATCH", "/policy", json=cmd(1, reason="Approve second preview", changes={loser: True})).json()
    assert second["revision"] == 2 and second[ORDER_POLICY] and second[QUEUE_POLICY]
    for token, expected in ((TOKEN_A, READ_TOOLS | {OSMOSIS_TOOL, QUEUE_TOOL}), (TOKEN_B, READ_TOOLS)):
        actual = s.get("/mcp/tools", headers=mcp_headers(token), params={"region": USA})
        assert actual["policy_revision"] == 2
        assert {tool["name"] for tool in actual["tools"] if tool["enabled"]} == expected
    tool_data(rpc(s, invocation(QUEUE_TOOL, queue), token=TOKEN_B), error="POLICY_DENIED")
    tool_data(rpc(s, invocation(OSMOSIS_TOOL, order | {"expected_revision": 0})), error="REVISION_CONFLICT")
    preview = tool_data(rpc(s, invocation(OSMOSIS_TOOL, order)))
    assert preview["status"] == "VALID" and preview["plan_hash"] == plan["plan_hash"]
    assert preview["links"]["osmosis_url"] == "/osmosis"
    assert s.get(ORDER + "s", params=SCOPE)["items"] == [preview]

    proposal = tool_data(rpc(s, invocation(QUEUE_TOOL, queue, request_id="proposal")))
    item = proposal["item"]
    assert proposal["acknowledged"] is True and proposal["deduplicated"] is False
    assert (item["status"], item["alpha_id"], item["holds_slot"], item["receipt"]) == (
        "QUEUED", queue["alpha_id"], False, None,
    )
    job = s.get(f"/jobs/{item['job_id']}")
    assert job["status"] == "QUEUED" and job["approval"] is None and job["receipt"] is None
    assert "DISPATCH" not in job["available_actions"]
    assert s.get("/correlation-queue")["account_slot"] == "FREE"
    assert tool_data(rpc(s, invocation(QUEUE_TOOL, queue, request_id="different-rpc-id"))) == proposal
    tool_data(rpc(s, invocation(QUEUE_TOOL, queue | {"priority": 2})), error="HASH_MISMATCH")
    dedup = tool_data(rpc(s, invocation(QUEUE_TOOL, queue | cmd(priority=2))))
    assert dedup["deduplicated"] is True and dedup["item"]["id"] == item["id"]
    assert_local_only(s, jobs=1, items=1)

    s.request("PATCH", "/policy", json=cmd(2, reason="Revoke the preview", changes={QUEUE_POLICY: False}))
    tool_data(rpc(s, invocation(QUEUE_TOOL, queue)), error="POLICY_DENIED")
    assert_local_only(s, jobs=1, items=1)

    prefix = (A, USA, ALICE, "HTTP_MCP")
    assert audit_rows(s) == [
        (*prefix, OSMOSIS_TOOL, "DENIED", "POLICY_DENIED"),
        (*prefix, QUEUE_TOOL, "DENIED", "POLICY_DENIED"),
        (*prefix, disabled_name, "DENIED", "POLICY_DENIED"),
        (A, USA, BOB, "HTTP_MCP", QUEUE_TOOL, "DENIED", "POLICY_DENIED"),
        (*prefix, OSMOSIS_TOOL, "CONFLICT", "REVISION_CONFLICT"),
        (*prefix, OSMOSIS_TOOL, "OK", "order_preview.create"),
        (*prefix, QUEUE_TOOL, "OK", "queue.enqueue"),
        (*prefix, QUEUE_TOOL, "REPLAY", "queue.enqueue"),
        (*prefix, QUEUE_TOOL, "CONFLICT", "HASH_MISMATCH"),
        (*prefix, QUEUE_TOOL, "OK", "queue.enqueue"),
        (*prefix, QUEUE_TOOL, "DENIED", "POLICY_DENIED"),
    ]


def test_mcp_audit_commit_failure_rolls_back_effects_and_replay_keys(scenario, callers):
    s = scenario
    plan = clear_plan(s)
    order = cmd(1, **SCOPE, plan_ref=plan["id"])
    queue = queue_arguments(s)
    s.request("PATCH", "/policy", json=cmd(reason="Approve local-only tools",
                                          changes={ORDER_POLICY: True, QUEUE_POLICY: True}))
    with s.engine.begin() as db:
        db.exec_driver_sql(
            """CREATE TRIGGER inject_mcp_audit_failure BEFORE INSERT ON ops_center_audit_events
            WHEN NEW.event_type='MCP_CALL' AND NEW.status='OK'
            BEGIN SELECT RAISE(ABORT,'injected MCP audit failure'); END"""
        )
    read = "katyusha_catalog_search"
    for name, args in ((OSMOSIS_TOOL, order), (QUEUE_TOOL, queue), (read, {"region": USA, "query": "missing"})):
        assert_rpc_error(rpc(s, invocation(name, args)), -32603, 1)
    assert_local_only(s)
    assert s.get(ORDER + "s", params=SCOPE)["items"] == []
    with s.engine.connect() as db:
        assert db.exec_driver_sql("SELECT count(*) FROM ops_center_audit_events WHERE request_id IN (?, ?)",
                                  (queue["request_id"], order["request_id"])).scalar_one() == 0
    assert audit_rows(s) == [
        (A, USA, ALICE, "HTTP_MCP", name, "ERROR", "AUDIT_UNAVAILABLE") for name in (OSMOSIS_TOOL, QUEUE_TOOL)
    ]
    with s.engine.begin() as db:
        db.exec_driver_sql("DROP TRIGGER inject_mcp_audit_failure")
    assert tool_data(rpc(s, invocation(OSMOSIS_TOOL, order)))["status"] == "VALID"
    assert tool_data(rpc(s, invocation(QUEUE_TOOL, queue)))["deduplicated"] is False
    assert_local_only(s, jobs=1, items=1)


@pytest.mark.parametrize("missing_readback", [False, True], ids=["verified-phases", "missing-reduction"])
def test_osmosis_mixed_near_cap_order_and_native_readback_barriers(scenario, missing_readback):
    s = scenario
    s.state.now = datetime.fromisoformat("2025-06-01T12:00:00+00:00")
    native, gateway = native_gateway(s)
    rules = seed_pool(gateway)
    rules.update(total_points=100_000, min_alphas=5, max_alphas=5, group_caps=[],
                 alpha_bounds={key: {"min": 500, "max": 30_000} for key in gateway.current_points()})
    before = {"A": 25_000, "B": 10_000, "C": 26_000, "D": 15_000, "E": 16_000, "S": 8_000}
    for identifier, points in before.items():
        gateway.update_points(identifier, points)
    native.upsert_policies(A, SCOPE["scope_key"], [policy("BLACKLIST", "B"), policy("PROTECT", "D")])
    snapshot = native.capture_snapshot(A, SCOPE["scope_key"])
    plan = native.preview_apply_plan(A, snapshot["id"], "equal_weight", {"step": 1})
    assert plan["status"] == "SEALED", plan["allocation_json"]["diagnostics"]
    target = plan["target_state_json"]
    assert target["B"] is None and target["D"] == 15_000
    decreases = sorted(k for k, value in target.items() if value != before[k] and (value or 0) < before[k])
    increases = sorted(k for k, value in target.items() if (value or 0) > before[k])
    assert "B" in decreases and len(decreases) > 1 and increases
    expected = []
    total = 100_000
    for phase, keys in (("REDUCTION", decreases), ("INCREASE", increases)):
        for key in keys:
            after = total - before[key] + (target[key] or 0)
            expected.append({"alpha_id": key, "phase": phase, "before_points": before[key],
                             "target_points": target[key], "total_before": total, "total_after": after})
            assert 0 <= after <= 100_000
            total = after

    reads_before_preview = gateway.reads[:]
    preview = s.post(ORDER, cmd(1, **SCOPE, plan_ref=plan["id"]))
    assert (preview["status"], preview["effective_cap"], preview["protected_points"], preview["brain_calls"]) == (
        "VALID", 100_000, 15_000, 0,
    )
    assert preview["order_changes"] == expected
    assert (preview["total_before"], preview["total_after_reductions"], preview["total_target"]) == (
        100_000, expected[len(decreases) - 1]["total_after"], 100_000,
    )
    assert preview["plan_hash"] == plan["plan_hash"] and preview["plan_ref"] == plan["id"]
    assert preview["links"] == {"dossier_url": None, "osmosis_url": "/osmosis", "osmosis_scope_key": SCOPE["scope_key"],
                                "link_reasons": {}}
    assert preview["lock"]["effective_date"] == "2025-06-09"
    assert gateway.reads == reads_before_preview and gateway.patches == []
    s.state.now += timedelta(days=1)
    assert s.get(LOCK, params=SCOPE)["effective_date"] == "2025-06-16"
    assert s.get(ORDER + "s", params=SCOPE | {"status": "VALID"})["items"] == [preview]
    assert s.get(f"{ORDER}s/{preview['id']}", params=SCOPE) == preview

    markers = []
    if missing_readback:
        gateway.hide_points_after = "B"

    def before_patch():
        markers.append((len(gateway.reads), gateway.current_points()))
        if len(gateway.patches) == len(decreases):
            holder = s.get(LOCK, params=SCOPE)["holding_job"]
            assert holder["status"] == "RUNNING"
            with s.sessions() as db:
                row = db.get(M.OsmosisApplyJob, holder["id"])
                assert json.loads(row.readback_state_json)["phase_one"]["verified"] is True

    gateway.before_patch = before_patch
    hashes = {key: plan[key] for key in HASHES}
    job = native.confirm_and_execute_plan(A, plan["id"], str(uuid4()), **hashes)
    dispatched = decreases if missing_readback else decreases + increases
    assert gateway.patches == [(A, key, {"osmosisPoints": target[key]}) for key in dispatched]
    phase = job["readback_state_json"]["phase_one"]
    assert phase["target_total"] == preview["total_after_reductions"]
    assert phase["verified"] is (not missing_readback)
    if missing_readback:
        assert "B" in phase["missing_ids"]
        assert job["status"] in {"NEEDS_RECONCILE", "PARTIAL_APPLIED"} and job["holds_scope_lock"] is True
        assert s.get(LOCK, params=SCOPE)["holding_job"] == {"id": job["id"], "status": job["status"]}
        blocked = s.post(ORDER, cmd(1, **SCOPE, plan_ref=plan["id"]))
        assert blocked["status"] == "INVALID" and "SCOPE_LOCKED" in blocked["reasons"]
        with pytest.raises(OsmosisServiceError) as denied:
            native.confirm_and_execute_plan(A, plan["id"], str(uuid4()), **hashes)
        assert denied.value.error_code == "SCOPE_LOCKED"
        assert len(gateway.patches) == len(decreases)
    else:
        reads = gateway.reads[markers[len(decreases) - 1][0]:markers[len(decreases)][0]]
        assert [key for _, name, key in reads if name == "scan"] == [
            (SCOPE["scope_key"], False), (SCOPE["scope_key"], True),
        ]
        assert any(name == "rules" for _, name, _ in reads)
        assert phase["observed_total"] == phase["target_total"]
        assert phase["points_by_id"] == {**before, **{key: target[key] for key in decreases}}
        assert job["status"] == "APPLIED" and job["holds_scope_lock"] is False
        assert job["readback_state_json"]["points_by_id"] == target == gateway.current_points()
        assert all(receipt["status"] == "CONFIRMED" and receipt["readback_at"] for receipt in job["receipts"])
        assert s.get(LOCK, params=SCOPE)["holding_job"] is None
    assert s.get(f"{ORDER}s/{preview['id']}", params=SCOPE) == preview


@pytest.mark.parametrize("fallback", [False, True], ids=["zoneinfo", "fallback"])
@pytest.mark.parametrize(("lock", "wall", "effective", "next_lock", "next_effective"), [
    ("2026-03-09T03:59:00+00:00", "2026-03-08T23:59:00.000000-04:00", "2026-03-16",
     "2026-03-16T03:59:00.000000Z", "2026-03-23"),
    ("2026-11-02T04:59:00+00:00", "2026-11-01T23:59:00.000000-05:00", "2026-11-09",
     "2026-11-09T04:59:00.000000Z", "2026-11-16"),
], ids=["spring-forward", "fall-back"])
def test_osmosis_lock_dst_warning_and_effective_monday(scenario, monkeypatch, fallback, lock, wall, effective,
                                                       next_lock, next_effective):
    s = scenario
    with s.engine.begin() as db:
        osm_snapshot(db.connection.driver_connection)
    if fallback:
        force_missing_timezone(monkeypatch)
    lock = datetime.fromisoformat(lock)
    for seconds, warning in ((30 * 3600, False), (21_600, False), (21_599, True), (1, True)):
        s.state.now = lock - timedelta(seconds=seconds)
        status = s.get(LOCK, params=SCOPE)
        assert status == {
            **SCOPE, "observed_at": iso(s.state.now), "timezone": "America/New_York",
            "timezone_source": "US_EASTERN_POST_2007_V1" if fallback else "ZONEINFO",
            "next_lock_local": wall, "next_lock_utc": iso(lock), "remaining_seconds": seconds,
            "warning_under_six_hours": warning, "effective_date": effective, "holding_job": None,
            "reason": None, "brain_calls": 0,
        }
    s.state.now = lock
    following = s.get(LOCK, params=SCOPE)
    assert (following["next_lock_utc"], following["effective_date"], following["remaining_seconds"],
            following["warning_under_six_hours"]) == (next_lock, next_effective, 7 * 86_400, False)


def force_missing_timezone(monkeypatch):
    def missing(zone):
        raise ZoneInfoNotFoundError(zone)

    monkeypatch.setattr(osmosis_safety, "ZoneInfo", missing)


@pytest.mark.parametrize("observed", ["2006-06-01T00:00:00+00:00", "2031-01-01T04:59:00+00:00",
                                      "2031-01-01T05:00:00+00:00"])
def test_osmosis_fallback_reports_unavailable_outside_covered_cycles(scenario, monkeypatch, observed):
    s = scenario
    with s.engine.begin() as db:
        osm_snapshot(db.connection.driver_connection)
    force_missing_timezone(monkeypatch)
    s.state.now = datetime.fromisoformat(observed)
    result = s.get(LOCK, params=SCOPE)
    assert result["observed_at"] == iso(s.state.now)
    assert result["timezone_source"] == "US_EASTERN_POST_2007_V1"
    assert result["reason"] == "TIMEZONE_COVERAGE_UNAVAILABLE" and result["brain_calls"] == 0
    assert all(result[field] is None for field in (
        "next_lock_local", "next_lock_utc", "remaining_seconds", "warning_under_six_hours", "effective_date",
    ))


@pytest.mark.parametrize(("saved", "target", "unit", "status", "reasons", "withdrawal"), [
    ({}, 0, "fraction", "VALID", [], True),
    ({"model": None, "frequency": None}, 0.2, "fraction", "VALID", [], False),
    ({}, 0, "percent", "INVALID", ["WEIGHT_UNIT_MISMATCH"], False),
    ({}, 1.5, "fraction", "INVALID", ["TARGET_WEIGHT_OUT_OF_DOMAIN"], False),
    ({"before_weight": None, "maximum_weight": None}, 0, "fraction", "INCOMPLETE",
     ["BEFORE_WEIGHT_UNAVAILABLE", "MAXIMUM_WEIGHT_UNAVAILABLE"], False),
    ({"submitted": False}, 0, "fraction", "INCOMPLETE",
     ["SUBMITTED_ENTRY_UNVERIFIED", "ENTRY_AS_OF_UNAVAILABLE", "ENTRY_SOURCE_UNAVAILABLE"], False),
], ids=["zero", "native-nulls", "wrong-unit", "out-of-domain", "incomplete-weight", "unverified-submission"])
def test_spc_preview_freezes_verified_submission_and_only_valid_zero_withdraws(
    scenario, saved, target, unit, status, reasons, withdrawal,
):
    s = scenario
    entry = "submitted-spc"
    facts = {"entry_id": entry, "as_of": iso(NOW), "source": "submitted-spc-cache", "submitted": True,
             "before_weight": 0.45, "minimum_weight": 0, "maximum_weight": 1, "unit": "fraction",
             "prompt": "Submitted prompt: giữ nguyên", "model": "submitted-model", "frequency": "weekly"} | saved
    ref = s.save("SPC_ENTRY", entry, **facts)
    response = s.post(SPC, cmd(region=USA, entry_ref=ref, target_weight=target, unit=unit))
    assert (response["entry_id"], response["as_of"], response["target_weight"], response["unit"]) == (
        entry, iso(NOW), target, unit,
    )
    assert (response["status"], response["withdrawal_intent"], response["reasons"], response["brain_calls"]) == (
        status, withdrawal, reasons, 0,
    )
    for key in ("before_weight", "minimum_weight", "maximum_weight", "prompt", "model", "frequency", "source"):
        assert response[key] == (facts[key] if facts["submitted"] else None)
    s.save("SPC_ENTRY", entry, **(facts | {"prompt": "Changed after preview", "model": "new", "frequency": "daily"}))
    assert s.get(f"{SPC}s/{response['id']}") == response
    assert s.get(SPC + "s", params={"region": USA, "entry_id": entry, "status": status})["items"] == [response]
    s.state.account = B
    assert s.get(SPC + "s")["items"] == []
    s.get(f"{SPC}s/{response['id']}", status=404, code="NOT_FOUND")
    assert_local_only(s)


def test_spc_rejects_nonfinite_targets_before_saving(scenario):
    s = scenario
    for value in ("NaN", "Infinity", "-Infinity", "null"):
        body = json.dumps(cmd(region=USA, entry_ref="submitted", unit="fraction", target_weight="replace-me"))
        s.request("POST", SPC, content=body.replace('"replace-me"', value),
                  headers={"Content-Type": "application/json"}, status=400, code="INVALID_INPUT")
    assert s.get(SPC + "s")["items"] == []
