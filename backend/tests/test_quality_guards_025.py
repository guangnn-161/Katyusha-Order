"""Spec 025 offline acceptance tests (SC-001 through SC-007)."""

import base64
import codecs
import csv
import io
import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from itertools import product
from math import ceil, sqrt
from pathlib import Path
from random import Random
from shutil import copyfile
from statistics import correlation, mean, stdev
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import requests
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.brain import engine as brain
from app.core.config import get_settings
from app.db import models as M
from app.memetic import identity as memetic_identity
from app.modules import quality_guards as routes
from app.quality_guards import ast_dedup as ast, direction_radar as radar, service as guards
from app.quality_guards.expr_guard import evaluate_expression_guard
from app.quality_guards.failure_taxonomy import evaluate_failure_taxonomy
from app.quality_guards.is_ladder import evaluate_is_ladder


API = "/api/quality-guards"
ACCOUNT, OTHER, ACTOR = "quality-a", "quality-b", "offline-actor"
REGION, OTHER_REGION = "USA", "EUR"
NOW = datetime(2026, 1, 8, 12, tzinfo=timezone.utc)
STEPS = ("EXPRESSION_GUARD", "FIELD_BLACKLIST", "DEAD_CORE", "AST_DEDUP")
CORE = "ts_mean(close,10)"
DEFAULTS = {
    "strict_self_ratio": False, "dedup_similarity_threshold": 0.85,
    "dead_core_ttl_hours": 48, "dead_core_exhaustion_threshold": 12,
    "radar_sharpe_threshold": 1.0,
}
RESEARCH, PLATFORM, TECHNICAL = (
    "RESEARCH_HYPOTHESIS", "PLATFORM_PERMISSION_RULE", "TECHNICAL_NOISE",
)


def iso(value):
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def uid():
    return str(uuid4())


def settings(region=REGION, **changes):
    return {
        "instrument": "EQUITY", "region": region, "universe": "TOP3000",
        "delay": 1, "neutralization": "INDUSTRY", "decay": 4, "truncation": 0.08,
    } | changes


def candidate(identifier, expression, *, region=REGION, slot=None, **changes):
    row = {"candidate_id": identifier, "expression": expression, "settings": settings(region, **changes)}
    return row if slot is None else row | {"planned_slot_id": slot}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    calls = []

    def forbidden(*args, **kwargs):
        calls.append("network/session validation")
        pytest.fail("Spec 025 attempted a live transport or BRAIN session validation")

    monkeypatch.setattr(requests.Session, "request", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(brain, "ui_session_status", forbidden)
    yield calls
    assert calls == []


def sqlite_engine(database):
    engine = create_engine(f"sqlite:///{database}", poolclass=NullPool)

    @event.listens_for(engine, "connect")
    def configure(connection, _record):
        with closing(connection.cursor()) as cursor:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA recursive_triggers=ON")
            cursor.execute("PRAGMA busy_timeout=5000")

    return engine


@pytest.fixture(scope="module")
def migrated_db(tmp_path_factory):
    folder = tmp_path_factory.mktemp("quality-guards-025-template")
    repo = Path(__file__).resolve().parents[2]
    config = Config(str(repo / "alembic.ini"))
    config.set_main_option("script_location", str(repo / "migrations"))
    config.set_main_option("path_separator", "os")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ACE_DATA_DIR", str(folder))
        get_settings.cache_clear()
        try:
            command.upgrade(config, "025_quality_guards_radar")
            database = get_settings().db_path
            engine = sqlite_engine(database)
            try:
                with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                    assert conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
                M.Base.metadata.create_all(engine, checkfirst=True)
            finally:
                engine.dispose()
            return database
        finally:
            get_settings.cache_clear()


class Scenario:
    def __init__(self, engine, client, state, calls):
        self.engine, self.client, self.state, self.calls = engine, client, state, calls
        self.sessions = sessionmaker(engine, expire_on_commit=False)
        self.evidence = {}
        self.service = guards.QualityGuardsService(
            self.sessions, clock=lambda: state.now, cursor_key=b"offline-spec-025",
            evidence_resolver=self.resolve_evidence, initialize=False,
        )

    def resolve_evidence(self, db, account, ref):
        return self.evidence.get((account, ref["kind"], ref["id"])) or guards._local_evidence(db, account, ref)

    def ref(self, kind, identifier, *, region=REGION, **evidence):
        self.evidence[self.state.account, kind, identifier] = {
            "account_id": self.state.account, "region": region, "source": "verified fixture",
            "as_of": iso(self.state.now), "verified": True, **evidence,
        }
        return {"kind": kind, "id": identifier}

    def request(self, method, suffix, *, status=200, code=None, client=None, **kwargs):
        response = (client or self.client).request(method, API + suffix, **kwargs)
        assert response.headers["Cache-Control"] == "no-store"
        assert self.calls == []
        assert response.status_code == status, response.text
        if code:
            assert response.json()["error"]["code"] == code, response.text
        return response

    def get(self, suffix, **kwargs):
        return self.request("GET", suffix, **kwargs).json()

    def post(self, suffix, body, *, status=201, **kwargs):
        return self.request("POST", suffix, status=status, json=body, **kwargs).json()

    def policy(self, revision, *, status=200, code=None, **changes):
        return self.request("PATCH", "/policy", status=status, code=code, json={
            "region": REGION, "expected_revision": revision, "reason": "Controlled policy change", **changes,
        }).json()

    def preflight(self, *rows, region=REGION, **kwargs):
        return self.post("/preflight", {"region": region, "request_id": uid(), "candidates": rows}, **kwargs)

    def field(self, name, scope="PERSISTENT", *, region=REGION, **kwargs):
        ref = self.ref("FIELD_CATALOG", name, region=region, field_name=name, original_verdict="FAIL",
                       field_health={"attributed": True, "coverage": 0.05})
        return self.post("/field-blacklist", {
            "region": region, "field_name": name, "scope": scope, "evidence_ref": ref,
            "reason_code": "LOW_COVERAGE", "reason": "Verified low coverage", "expected_revision": 0,
            **kwargs,
        })

    def attempt(self, identifier, *, expression=CORE, region=REGION, bucket=None, **changes):
        before = {"sharpe": 1.0, "fitness": 0.8, "account_id": self.state.account,
                  "region": region, "core_hash": ast.core_hash(expression), "verified": True,
                  "metric_version": "fixture", "settings": settings(region)}
        return self.service.record_refinement_attempt(
            self.state.account, region, core_expression_or_hash=expression, attempt_id=identifier,
            baseline_metrics=before | {"reference": "parent"},
            observed_metrics=before | {"reference": identifier} | changes,
            failure_bucket=bucket, actor_id=ACTOR, source="evolution",
        )

    def history(self, **params):
        return self.get("/history", params=params)["items"]

    def sim(self, expression, *, region=REGION, alpha_id="sample", **changes):
        st = settings(region)
        with self.sessions.begin() as db:
            row = M.SimResult(**({
                "expression": expression, "alpha_id": alpha_id, "alpha_owner": self.state.account,
                "alpha_source": "simulation", "region": region, "universe": st["universe"],
                "neutralization": st["neutralization"], "configuration_json": json.dumps(st),
            } | changes))
            db.add(row)
            db.flush()
            return row.id


@pytest.fixture
def scenario(tmp_path, migrated_db, monkeypatch, offline):
    monkeypatch.setenv("ACE_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    database = tmp_path / Path(migrated_db).name
    copyfile(migrated_db, database)
    engine = sqlite_engine(database)
    state = SimpleNamespace(account=ACCOUNT, now=NOW, generation="session-a")
    monkeypatch.setattr(brain, "cached_user_profile", lambda: {"user_id": state.account} if state.account else {})
    monkeypatch.setattr(brain, "get_session_generation", lambda: state.generation)
    monkeypatch.setattr(memetic_identity, "windows_sid", lambda: ACTOR)
    try:
        from app.main import app

        # Use real middleware without startup or background services.
        with closing(TestClient(app, base_url="http://127.0.0.1", follow_redirects=False,
                                raise_server_exceptions=False)) as client:
            fixture = Scenario(engine, client, state, offline)
            monkeypatch.setitem(app.dependency_overrides, routes.get_quality_guards_service, lambda: fixture.service)
            yield fixture
    finally:
        engine.dispose()
        get_settings.cache_clear()


@pytest.mark.parametrize(("expression", "strict", "verdict", "code", "reason"), [
    ("close-close", False, "STRICT_REJECT", "S1", "identical operands"),
    ("close*0", False, "STRICT_REJECT", "S2", "literal zero"),
    ("0*close", False, "STRICT_REJECT", "S2", "literal zero"),
    ("close/close", False, "WARN", "S3", "Zero and NaN"),
    ("close/close", True, "STRICT_REJECT", "S3", "Zero and NaN"),
    ("1+2", False, "STRICT_REJECT", "S4", "references no datafields"),
    ("log(close,open)", False, "STRICT_REJECT", "S5", "Unexpected positional"),
    ("signed_power(close)", False, "STRICT_REJECT", "S5", "Missing required argument"),
    ('group_rank(close,"sector")', False, "STRICT_REJECT", "S6", "Quoted strings"),
    ("group_zscore(close,-1)", False, "STRICT_REJECT", "S8", "grouping identifier"),
    ("rank(close)+rank(-close)", False, "WARN", "W1", "unary minus"),
    ("close/(close+1)", False, "WARN", "W2", "nonzero numeric literal"),
    ("abs(rank(zscore(log(close))))", False, "WARN", "W4", "depth 4"),
])
def test_sc001_guard_rules(expression, strict, verdict, code, reason):
    result = evaluate_expression_guard(expression, strict_self_ratio=strict)
    assert result.verdict == verdict
    finding, = result.findings
    assert (finding.code, finding.severity) == (code, verdict)
    assert reason in finding.reason
    assert 0 <= finding.span_start < finding.span_end <= len(expression)


WINDOW_SIGNATURES = (
    "ts_zscore ts_mean ts_std_dev ts_delta ts_sum ts_min ts_max ts_arg_max ts_arg_min ts_delay "
    "ts_product ts_rank ts_scale ts_decay_linear ts_backfill ts_corr ts_covariance"
).split()


@pytest.mark.parametrize("operator", WINDOW_SIGNATURES)
def test_sc001_lookbacks(operator):
    args = "close,open" if operator in {"ts_corr", "ts_covariance"} else "close"
    for window in (",0", ",-1", "", ",10.0"):
        result = evaluate_expression_guard(f"{operator}({args}{window})")
        assert result.verdict == "STRICT_REJECT"
        assert [item.code for item in result.findings] == ["S7"]
        assert "lookback" in result.findings[0].reason.lower()
    assert evaluate_expression_guard(f"{operator}({args},10)").verdict == "PASS"


@pytest.mark.parametrize(("expression", "offset", "reason"), [
    ("", 0, "operand"), ("rank(close", 10, "Expected ')'"),
    ("/* tiếng Việt 🧪 */ close + @", 26, "offset"),
    ('"tiếng Việt 🧪', 13, "Unterminated string"),
])
def test_sc001_syntax_offsets(expression, offset, reason):
    result = evaluate_expression_guard(expression)
    finding, = result.findings
    assert result.verdict == finding.severity == "STRICT_REJECT"
    assert result.ast is None
    assert result.not_evaluated == ("S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8", "W1", "W2", "W4")
    expected = expression.index("@") if "@" in expression else offset
    assert (finding.code, finding.span_start, finding.span_end) == ("S0", expected, expected)
    assert (reason in finding.reason) if reason != "offset" else finding.reason


@pytest.mark.parametrize("expression", ["-close", "winsorize(close, std=4)", "winsorize(close, range=4)", "close"])
def test_sc001_verified_passes(expression):
    result = evaluate_expression_guard(expression)
    assert result.verdict == "PASS"
    assert result.datafields == {"close"}
    assert not result.findings and not result.coverage_gaps


def test_sc001_unverified_operator_is_reported_without_guessing_arity_or_field_roles():
    result = evaluate_expression_guard("Mystery(unknown_field,0)")
    assert result.verdict == "PASS"
    assert {(x.kind, x.symbol) for x in result.coverage_gaps} == {
        ("operator", "Mystery"), ("field", "unknown_field"),
    }


def test_sc002_ast_exact_and_core_identity():
    assert ast.canonical_expr_hash(CORE) == ast.canonical_expr_hash("( ts_mean( close , 10 ) )")
    assert ast.core_hash(CORE) == ast.core_hash("ts_mean(close,20)")
    for left, right in [
        (CORE, "ts_mean(close,20)"), (CORE, "ts_mean(close,10.0)"),
        (CORE, "ts_mean(open,10)"), (CORE, "ts_max(close,10)"),
        (CORE, "TS_MEAN(close,10)"), ("close-open", "open-close"),
        ("-close", "close"), ("close/close", "1"), ("close+NaN", "close+0"),
        ("close*0", "0*close"),
    ]:
        assert ast.canonical_expr_hash(left) != ast.canonical_expr_hash(right)
    assert ast.canonical_expr_hash("close+NaN") == ast.canonical_expr_hash("close+nan")
    assert ast.core_hash("close+NaN") != ast.core_hash("close+0")


def rooted_subtrees(tree):
    """Enumerate raw tuple trees written independently of the application parser."""
    yield tree
    for child in tree[1:]:
        yield from rooted_subtrees(child)


def test_sc002_structural_similarity_against_ordered_subtree_oracle():
    window = ("number",)
    close, open_ = ("close",), ("open",)
    average = ("ts_mean", close, window)
    examples = {
        CORE: average,
        "ts_mean(close,20)": average,
        "ts_mean(open,10)": ("ts_mean", open_, window),
        "rank(ts_mean(close,20))": ("rank", ("data:ts_mean", close, window)),
        "close-open": ("-", close, open_),
        "open-close": ("-", open_, close),
        "-close": ("-", close),
        "volume": ("root:volume",),
    }
    for left, right in product(examples, repeat=2):
        a, b = [list(rooted_subtrees(examples[key])) for key in (left, right)]
        largest = max((len(list(rooted_subtrees(tree))) for tree in set(a) & set(b)), default=0)
        expected = largest / min(len(a), len(b))
        assert ast.structural_similarity(ast.parse_fastexpr(left), ast.parse_fastexpr(right)) == expected


def test_sc002_context_and_account_local_corpus(scenario):
    s = scenario
    s.sim(CORE, alpha_id="saved-alpha")
    s.sim("rank(volume)", alpha_id="partial", configuration_json="{}")
    rows = [
        candidate("exact", "( ts_mean(close,10) )"),
        candidate("advisory", "ts_mean(close,20)"),
        candidate("other-context", CORE, delay=0),
        candidate("partial-context", "rank(volume)"),
    ]
    run = s.preflight(*rows)
    assert run["brain_calls"] == 0
    exact, similar, different, unknown = run["results"]
    assert [r["status"] for r in run["results"]] == ["REJECT", "WARN", "WARN", "WARN"]
    assert exact["reasons"][0]["message"] == "Trùng ngữ nghĩa chính xác"
    assert [r["steps"][3]["detail"]["exact_matches"][0]["context_match"]
            for r in (exact, different, unknown)] == ["SAME", "DIFFERENT", "UNKNOWN"]
    assert similar["steps"][3]["detail"]["score"] == 1
    assert similar["steps"][3]["detail"]["exact_matches"] == []
    s.state.account = OTHER
    independent = s.preflight(rows[0])
    assert independent["results"][0]["status"] == "PASS"
    assert independent["coverage"]["scanned"] == 0
    assert independent["results"][0]["steps"][3]["detail"]["score"] is None
    s.get(f"/preflight/{run['id']}", status=404, code="NOT_FOUND")


def test_sc003_policy_cas_and_manual_lifecycle(scenario):
    s = scenario
    original = s.get("/policy", params={"region": REGION})
    assert original == DEFAULTS | {"revision": 0, "updated_at": None, "region": REGION}
    run = s.preflight(candidate("original", CORE))
    key = run["results"][0]["core_hash"]
    banned = s.post("/dead-cores/ban", {
        "region": REGION, "core_hash": key, "expected_revision": 0, "reason": "Inspect exhausted signal",
    })
    assert banned["expires_at"] == iso(NOW + timedelta(hours=48))
    assert s.policy(1, dead_core_ttl_hours=1, strict_self_ratio=True)["revision"] == 2
    conflict = s.policy(0, status=409, code="REVISION_CONFLICT", dead_core_ttl_hours=2)
    assert conflict["error"]["details"]["current_revision"] == 2
    assert s.get("/dead-cores", params={"region": REGION})["items"] == [banned]
    assert s.preflight(candidate("self-ratio", "close/close"))["counts"]["REJECT"] == 1
    path = f"/dead-cores/{banned['id']}"
    extended = s.post(path + "/extend", {
        "expected_revision": 1, "reason": "Continue review", "expires_at": iso(NOW + timedelta(hours=49)),
    }, status=200)
    assert extended["expires_at"] == iso(NOW + timedelta(hours=49))
    released = s.post(path + "/release", {"expected_revision": 2, "reason": "Evidence reviewed"}, status=200)
    assert released["status"] == "RELEASED"
    assert released["revision"] == 3
    for event_type, reason in [
        ("DEAD_CORE_BANNED", "Inspect exhausted signal"), ("DEAD_CORE_EXTENDED", "Continue review"),
        ("DEAD_CORE_RELEASED", "Evidence reviewed"),
    ]:
        recorded, = s.history(event_type=event_type)
        assert (recorded["actor_id"], recorded["reason"], recorded["dead_core_id"]) == (ACTOR, reason, banned["id"])


def test_sc003_streak_replay_and_exact_48_hour_expiry(scenario):
    s = scenario
    assert s.attempt("before-reset")["attempt_count"] == 1
    result = s.attempt("fitness-only", fitness=0.81, sharpe=0.99)
    assert (result["disposition"], result["attempt_count"]) == ("RESET", 0)
    for n in range(1, 12):
        result = s.attempt(f"attempt-{n}")
        assert (result["disposition"], result["attempt_count"]) == ("COUNTED", n)
        assert result["entry"]["status"] == "RELEASED"
    for i, changes in enumerate([
        {"bucket": PLATFORM}, {"bucket": TECHNICAL}, {"sharpe": None}, {"account_id": OTHER},
    ]):
        ignored = s.attempt(f"ignored-{i}", **changes)
        assert (ignored["disposition"], ignored["attempt_count"]) == ("IGNORED", 11)
    assert s.attempt("attempt-11") == result
    with pytest.raises(guards.QualityGuardsError) as conflict:
        s.attempt("attempt-11", fitness=0.9)
    assert (conflict.value.status_code, conflict.value.code) == (409, "HASH_MISMATCH")
    activated = s.attempt("attempt-12")
    assert (activated["attempt_count"], activated["disposition"], activated["quarantine_activated"]) == (
        12, "QUARANTINED", True,
    )
    expiry = NOW + timedelta(hours=48)
    assert activated["entry"]["expires_at"] == iso(expiry)
    assert s.attempt("attempt-12") == activated
    s.state.now = expiry - timedelta(microseconds=1)
    late = s.attempt("late-arrival", sharpe=2)
    assert (late["disposition"], late["entry"], late["attempt_count"]) == (
        "ALREADY_QUARANTINED", activated["entry"], 12,
    )
    assert s.preflight(candidate("still-banned", "ts_mean(close,20)"))["counts"]["QUARANTINED"] == 1
    assert not s.history(event_type="DEAD_CORE_EXPIRED")
    s.state.now = expiry
    assert s.preflight(candidate("expired", "ts_mean(close,20)"))["counts"]["PASS"] == 1
    expired, = s.history(event_type="DEAD_CORE_EXPIRED")
    assert expired["occurred_at"] == iso(expiry)
    assert expired["evidence"]["current"]["attempt_count"] == 0
    assert s.attempt("after-expiry")["attempt_count"] == 1
    with s.sessions() as db:
        audit = list(db.scalars(select(M.QualityGuardAuditEvent).filter_by(event_type="DEAD_CORE_ATTEMPT")))
    assert len(audit) == 16
    assert len({row.attempt_id for row in audit}) == len({row.attempt_hash for row in audit}) == 16
    assert all(re.fullmatch(r"[a-f0-9]{64}", row.attempt_hash) for row in audit)
    late_events = [row for row in s.history(event_type="DEAD_CORE_ATTEMPT")
                   if row["evidence"]["attempt_id"] == "late-arrival"]
    assert len(late_events) == 1
    assert late_events[0]["evidence"]["outcome"] == late


def test_sc003_field_override_session_rotation_and_persistent_ttl(scenario):
    s = scenario
    persistent_end = NOW + timedelta(hours=2)
    session = s.field("volume", "SESSION")
    persistent = s.field("high", expires_at=iso(persistent_end))
    override_end = NOW + timedelta(minutes=30)
    overridden = s.post(f"/field-blacklist/{persistent['id']}/override", {
        "expected_revision": 1, "expires_at": iso(override_end), "reason": "Temporary local review",
    }, status=200)
    assert overridden["status"] == "ACTIVE" and not overridden["effective_blocked"]
    assert overridden["evidence"] == persistent["evidence"]
    assert overridden["evidence"]["original_verdict"] == "FAIL"
    rows = (candidate("volume", "rank(volume)"), candidate("high", "rank(high)"))
    s.state.now = override_end - timedelta(microseconds=1)
    first = s.preflight(*rows)
    assert [r["status"] for r in first["results"]] == ["REJECT", "PASS"]
    assert first["results"][1]["steps"][1]["detail"]["active_overrides"][0]["effective"]
    s.state.now = override_end
    assert [r["status"] for r in s.preflight(*rows)["results"]] == ["REJECT", "REJECT"]
    ended, = s.history(event_type="FIELD_OVERRIDE_ENDED")
    assert (ended["field_entry_id"], ended["occurred_at"]) == (persistent["id"], iso(override_end))
    s.state.generation = "session-b"
    s.state.now += timedelta(minutes=1)
    assert [r["status"] for r in s.preflight(*rows)["results"]] == ["PASS", "REJECT"]
    remaining, = s.get("/field-blacklist", params={"region": REGION})["items"]
    assert remaining["id"] == persistent["id"]
    assert remaining["evidence"] == persistent["evidence"]
    first_expiry, = s.history(event_type="FIELD_EXPIRED")
    assert (first_expiry["field_entry_id"], first_expiry["occurred_at"],
            first_expiry["evidence"]["boundary"]) == (session["id"], iso(s.state.now), "SESSION")
    s.state.now = persistent_end
    assert [r["status"] for r in s.preflight(*rows)["results"]] == ["PASS", "PASS"]
    field_expiries = s.history(event_type="FIELD_EXPIRED")
    assert [(r["field_entry_id"], r["evidence"]["boundary"]) for r in field_expiries] == [
        (persistent["id"], "TTL"), (session["id"], "SESSION"),
    ]


def test_sc003_preflight_step_order_precedence_and_shared_slots(scenario):
    s = scenario
    s.field("volume")
    s.sim("rank(high)", alpha_id="active-alpha")
    s.preflight(candidate("core-proof", CORE))
    s.post("/dead-cores/ban", {"region": REGION, "core_hash": ast.core_hash(CORE),
                              "expected_revision": 0, "reason": "Verified local proof"})
    batch = {"region": REGION, "request_id": uid(), "candidates": [
        candidate("syntax", "rank(close", slot="saved"),
        candidate("field", "rank(volume)", slot="saved"),
        candidate("core", "ts_mean(close,20)", slot="dead"),
        candidate("dup", "rank(high)", slot="shared"),
        candidate("warn", "close/close", slot="shared"),
        candidate("blocked-again", "rank(volume)", slot="saved"),
        candidate("unplanned", "open-open"),
    ]}
    result = s.post("/preflight", batch)
    assert result["counts"] == {"PASS": 0, "WARN": 1, "REJECT": 5, "QUARANTINED": 1}
    assert result["saved_slot_ids"] == ["dead", "saved"]
    assert result["sim_slots_saved"] == 2 and result["brain_calls"] == 0
    assert [row["candidate_id"] for row in result["results"]] == [row["candidate_id"] for row in batch["candidates"]]
    for row, code in zip(result["results"], ["S0", "FIELD_BLACKLIST", "DEAD_CORE", "EXACT_DUPLICATE",
                                              "S3", "FIELD_BLACKLIST", "S1"], strict=True):
        assert tuple(step["step"] for step in row["steps"]) == STEPS
        assert [step["status"] for step in row["steps"]] == (
            ["EVALUATED"] * 4 if code != "S0" else ["EVALUATED"] + ["NOT_EVALUATED"] * 3
        )
        assert [finding["code"] for finding in row["warnings" if code == "S3" else "reasons"]] == [code]
    assert result["results"][5]["steps"][3]["detail"]["exact_matches"] == []
    assert s.post("/preflight", batch, status=200) == result
    assert s.get(f"/preflight/{result['id']}") == result
    s.post("/preflight", batch | {"candidates": batch["candidates"][:-1]}, status=409, code="HASH_MISMATCH")
    assert sum(r["preflight_run_id"] == result["id"] for r in s.history(event_type="PREFLIGHT_RUN")) == 1

    s.field("close")
    multi = s.preflight(candidate("multiple-blocks", "ts_mean(close,30)"))["results"][0]
    assert multi["status"] == "REJECT"
    assert [r["code"] for r in multi["reasons"]] == ["FIELD_BLACKLIST", "DEAD_CORE"]


def test_sc003_concurrent_preflight_replay_and_policy_race(scenario, monkeypatch):
    s = scenario
    barrier = Barrier(2)
    score = s.service._score_preflight
    request_id = uid()

    def synchronized_score(*args):
        result = score(*args)
        barrier.wait(timeout=10)
        return result

    monkeypatch.setattr(s.service, "_score_preflight", synchronized_score)

    def evaluate():
        return s.service.run_preflight(
            ACCOUNT, REGION, candidates=[candidate("shared", "close/close")],
            request_id=request_id, actor_id=ACTOR, include_replay=True,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = [f.result(timeout=15) for f in (pool.submit(evaluate), pool.submit(evaluate))]
    assert a[0] == b[0]
    assert sorted([a[1], b[1]]) == [False, True]
    assert len(s.history(event_type="PREFLIGHT_RUN")) == 1

    revisions = []

    def race_policy(*args):
        result = score(*args)
        revision = result[0]["policy"]["revision"]
        revisions.append(revision)
        if revision == 1:
            s.service.update_policy(ACCOUNT, REGION, expected_revision=1, reason="Concurrent edit",
                                    actor_id=ACTOR, strict_self_ratio=True)
        return result

    monkeypatch.setattr(s.service, "_score_preflight", race_policy)
    run = s.preflight(candidate("policy-race", "close/close"))
    assert revisions == [1, 2]
    assert run["policy"]["revision"] == 2 and run["counts"]["REJECT"] == 1


@pytest.mark.parametrize(("n", "method", "final"), [
    (0, "NOT_EVALUATED", "YELLOW"), (1, "NOT_EVALUATED", "YELLOW"),
    (2, "BOOTSTRAP_PERCENTILE", "YELLOW"), (4, "BOOTSTRAP_PERCENTILE", "YELLOW"),
    (5, "BOOTSTRAP_PERCENTILE", "YELLOW"), (7, "BOOTSTRAP_PERCENTILE", "YELLOW"),
    (8, "STUDENT_T", "YELLOW"), (9, "STUDENT_T", "YELLOW"), (10, "STUDENT_T", "DEAD"),
])
def test_sc004_sc005_radar_finite_sample_boundaries(n, method, final):
    result = radar.evaluate_direction_radar([0.1] * n + [None, float("nan"), float("inf"), float("-inf")])
    metrics = result["metrics"]
    assert (metrics["finite_count"], metrics["method"], result["signal"], result["brain_calls"]) == (n, method, final, 0)
    assert metrics["discarded"] == [{"position": n + i, "reason": reason}
                                    for i, reason in enumerate(("NULL", "NAN", "POS_INF", "NEG_INF"))]
    assert metrics["max_sharpe"] == (0.1 if n else None)
    assert metrics["pillars"]["s_consist"] == (1 if n >= 2 else None)
    assert (result["dsi"] is None) == (n < 2)
    assert result["guards"][0]["status"] == ("TRIGGERED" if n < 10 else "NOT_TRIGGERED")
    assert result["comparison"]["mann_whitney"]["r"] is None


@pytest.mark.parametrize(("value", "expected_p"), [(0, 1), (1, 0.5), (2, 0)])
def test_sc004_flat_student_convention(value, expected_p):
    metrics = radar.evaluate_direction_radar([value] * 8)["metrics"]
    assert metrics["flat_student_limit"] is True
    assert metrics["p_value"] == expected_p
    assert metrics["upper_bound"] == value
    assert metrics["pillars"]["s_consist"] == (0 if value == 0 else 1)


def wilson_oracle(passed, total):
    z = 1.96
    return (passed + z**2 / 2 - z * sqrt(passed * (total - passed) / total + z**2 / 4)) / (total + z**2)


def test_sc004_published_radar_reference_and_rank_oracles():
    result = radar.evaluate_direction_radar([2, 2], previous_observations=[1, 2], rounds=[1, 1, 2])
    metrics = result["metrics"]
    assert metrics["p_value"] == 0.0001
    assert metrics["pillars"] == pytest.approx({
        "s_ttest": 0.9999, "s_ceiling": 1, "s_passrate": 0.342372, "s_consist": 1,
    }, abs=0.0000005)
    assert result["dsi"] == pytest.approx(0.835563, abs=0.0000005)
    assert (metrics["initial_signal"], result["signal"]) == ("GREEN", "YELLOW")
    assert result["comparison"]["mann_whitney"]["r"] == 0.5
    assert result["comparison"]["spearman"]["rho"] == pytest.approx(0.866025, abs=0.0000005)

    current, previous = [0, 1, 1, 4], [1, 1, 2, 3, 4]
    means = [3, 2, 2, 1, 4]
    paired = [float(a > b) + 0.5 * (a == b) for a, b in product(current, previous)]
    ranks = [mean(i for i, v in enumerate(sorted(means), 1) if v == value) for value in means]
    result = radar.evaluate_direction_radar(current, previous_observations=previous, rounds=means)
    assert result["comparison"]["mann_whitney"]["u1"] == sum(paired)
    assert result["comparison"]["mann_whitney"]["r"] == pytest.approx(2 * mean(paired) - 1, abs=1e-6)
    assert result["comparison"]["spearman"]["rho"] == pytest.approx(correlation(range(1, 6), ranks), abs=1e-6)
    assert radar.spearman([1, 1, 1])["rho"] is None


def test_sc004_seeded_bootstrap_and_nonflat_student_references():
    sample, seed = [0, 0.5, 1.25, 2, 3], 25
    rng = Random(seed)
    resamples = sorted(sum(rng.choice(sample) for _ in sample) / len(sample) for _ in range(9999))
    p_value = (1 + sum(value <= 1 for value in resamples)) / 10000
    expected_upper = resamples[ceil(0.95 * len(resamples)) - 1]
    result = radar.evaluate_direction_radar(sample, seed=seed)
    assert result == radar.evaluate_direction_radar(sample, seed=seed)
    assert result["input"]["bootstrap"]["resamples"] == 9999
    metrics = result["metrics"]
    assert metrics["p_value"] == p_value
    assert metrics["upper_bound"] == pytest.approx(expected_upper, abs=1e-6)
    consistency = abs(mean(sample)) / (abs(mean(sample)) + stdev(sample))
    expected_dsi = 0.30 * (1 - p_value) + 0.25 + 0.25 * wilson_oracle(3, 5) + 0.20 * consistency
    assert metrics["pillars"]["s_consist"] == pytest.approx(consistency, abs=1e-6)
    assert result["dsi"] == pytest.approx(expected_dsi, abs=1e-6)

    # t = 1 with seven degrees of freedom. Tail and 95% quantile are reference constants.
    sample = list(range(1, 9))
    sem = stdev(sample) / sqrt(len(sample))
    metrics = radar.evaluate_direction_radar(sample, sharpe_threshold=mean(sample) - sem)["metrics"]
    assert metrics["p_value"] == pytest.approx(0.1753083314, abs=1e-6)
    assert metrics["upper_bound"] == pytest.approx(mean(sample) + 1.8945786051 * sem, abs=1e-6)
    assert metrics["flat_student_limit"] is False


@pytest.mark.parametrize(("counts", "source", "pair"), [
    (None, "SHARPE_THRESHOLD_PROXY", (2, 3)),
    ({"passed": 3, "total": 10, "verified": True}, "VERIFIED_CHECKS", (3, 10)),
    ({"passed": 3, "verified": True}, "UNAVAILABLE", None),
    ({"passed": 5, "total": 4, "verified": True}, "UNAVAILABLE", None),
    ({"passed": 3, "total": 10, "verified": False}, "UNAVAILABLE", None),
    ({"passed": True, "total": 10, "verified": True}, "UNAVAILABLE", None),
])
def test_sc004_wilson_counts(counts, source, pair):
    result = radar.evaluate_direction_radar([0, 1, 2], pass_counts=counts)
    metrics = result["metrics"]
    assert metrics["pass_rate_source"] == source
    if pair is None:
        assert metrics["pillars"]["s_passrate"] is None
        assert metrics["reasons"]["pass_rate"]
    else:
        assert (metrics["passed"], metrics["total"]) == pair
        assert metrics["pillars"]["s_passrate"] == pytest.approx(wilson_oracle(*pair), abs=1e-6)
    assert metrics["pass_rate_label"] == ("Đại diện theo ngưỡng Sharpe" if counts is None else None)


@pytest.mark.parametrize(("passed", "total"), [(-1, 4), (0, 0), (5, 4), (1.0, 4), (True, 4)])
def test_sc004_wilson_rejects_invalid_pairs(passed, total):
    with pytest.raises(ValueError):
        radar.wilson_lower_bound(passed, total)


def test_sc005_six_operator_families_and_incomplete_coverage():
    expressions = [
        "ts_mean(close,10)", "group_rank(close,sector)", "-close", "close>open", "rank(close)", "ts_delay(close,1)",
    ]
    coverage = radar.classify_operator_families(expressions)
    assert coverage["family_counts"] == dict.fromkeys((
        "time_series", "cross_sectional_group", "math_transform", "conditional_boolean",
        "global_rank_scale", "lag_shift",
    ), 1)
    assert coverage["complete"] is True
    assert coverage["classified_occurrences"] == coverage["occurrences"] == 6
    partial = radar.classify_operator_families([*expressions, "mystery(close)", "rank("])
    assert (partial["attempted_count"], partial["parsed_count"], partial["fully_classified_expression_count"]) == (8, 7, 6)
    assert partial["unclassified_counts"] == {"mystery": 1}
    assert partial["complete"] is False


@pytest.mark.parametrize(("observations", "kwargs", "triggered", "final"), [
    ([0] * 8, {}, {"SAMPLE_SIZE"}, "YELLOW"),
    ([-3, -2.5, -2, -1.5, -1, -0.5, 0, 0.5, 1, 1.5], {"sharpe_threshold": 4}, {"HIGH_CEILING"}, "RED"),
    ([0] * 9 + [1], {}, {"BIMODALITY"}, "YELLOW"),
    ([0] * 10, {"rounds": [0, 1, 2]}, {"IMPROVING_TREND"}, "YELLOW"),
    ([0] * 10, {"attempted_expressions": ["rank(close)", "ts_mean(close,10)"]}, {"NARROW_SEEDS"}, "YELLOW"),
    ([0] * 10, {"rounds": [2, 1, 0], "attempted_expressions": ["rank(close)", "mystery(close)"]}, set(), "DEAD"),
    ([-0.5] * 4 + [1.5] * 4,
     {"rounds": [0, 1, 2], "sharpe_threshold": 3, "attempted_expressions": ["rank(close)", "ts_mean(close,10)"]},
     {"SAMPLE_SIZE", "HIGH_CEILING", "BIMODALITY", "IMPROVING_TREND", "NARROW_SEEDS"}, "YELLOW"),
])
def test_sc005_guardrails_independently_and_together(observations, kwargs, triggered, final):
    result = radar.evaluate_direction_radar(observations, **kwargs)
    status = {g["code"]: g["status"] for g in result["guards"]}
    assert set(status) == {"SAMPLE_SIZE", "HIGH_CEILING", "BIMODALITY", "IMPROVING_TREND", "NARROW_SEEDS"}
    assert {code for code, value in status.items() if value == "TRIGGERED"} == triggered
    assert all(g["reason"] for g in result["guards"])
    assert result["signal"] == final
    if kwargs.get("rounds") == [2, 1, 0]:
        assert status["IMPROVING_TREND"] == "NOT_TRIGGERED"
        assert status["NARROW_SEEDS"] == "NOT_EVALUATED"


@pytest.mark.parametrize(("sample", "bc", "gap", "splits"), [
    ([0] * 9 + [1], True, False, [9]),
    ([-1, -1, -1, 1, 1, 1], False, True, [3]),
    ([-1, -1, 0, 0, 0, 1, 1, 1], False, False, [2, 5]),
    ([-6, -3, 0, 4, 4, 4], False, False, [3]),
    ([0] * 8, False, False, []),
])
def test_sc005_bimodality_evidence(sample, bc, gap, splits):
    result = radar.evaluate_direction_radar(sample)
    evidence = next(g["evidence"] for g in result["guards"] if g["code"] == "BIMODALITY")
    assert (evidence["bc"]["triggered"], evidence["gap"]["triggered"]) == (bc, gap)
    assert evidence["gap"]["largest_splits"] == splits
    if gap:
        split = evidence["gap"]["split"]
        assert min(split["low"]["count"], split["high"]["count"]) >= 3
        assert max(split["low"]["sample_sd"], split["high"]["sample_sd"]) < stdev(sample) / 2


def test_sc004_sc005_radar_http_frozen_snapshot_and_count_evidence(scenario):
    s = scenario
    obs_refs = [{"evidence_ref": s.ref("OBSERVATION", f"obs-{i}", sharpe=value)}
                for i, value in enumerate([2, 2])]
    counts_ref = s.ref("PASS_COUNTS", "verified", pass_counts={"passed": 1, "total": 2})
    round_refs = [s.ref("ROUND", f"round-{i}", mean=value, as_of=iso(NOW + timedelta(days=i - 3)))
                  for i, value in enumerate([1, 1, 2])]
    request = {"request_id": uid(), "region": REGION, "direction_kind": "BATCH", "direction_key": "seed-group",
               "as_of": iso(NOW), "observations": obs_refs, "round_refs": round_refs,
               "pass_counts": {"passed": 1, "total": 2, "evidence_ref": counts_ref}}
    old = s.post("/radar/evaluate", request)
    assert old["brain_calls"] == 0
    assert old["input"]["thresholds"]["sharpe"] == 1.0
    assert old["metrics"]["pass_rate_source"] == "VERIFIED_CHECKS"
    assert old["metrics"]["pillars"]["s_passrate"] == pytest.approx(wilson_oracle(1, 2))
    assert old["comparison"]["spearman"]["rho"] == pytest.approx(sqrt(3) / 2)
    assert s.post("/radar/evaluate", request, status=200) == old
    s.post("/radar/evaluate", request | {"seed": 1}, status=409, code="HASH_MISMATCH")
    s.policy(1, radar_sharpe_threshold=2.5)
    s.state.now += timedelta(days=1)
    another_round = s.ref("ROUND", "round-new", mean=0)
    new = s.post("/radar/evaluate", request | {
        "request_id": uid(), "as_of": iso(s.state.now), "round_refs": [*round_refs, another_round],
        "pass_counts": request["pass_counts"] | {"passed": 2},
    })
    assert new["input"]["thresholds"]["sharpe"] == 2.5
    assert new["metrics"]["pass_rate_source"] == "UNAVAILABLE"
    assert len(new["comparison"]["spearman"]["rounds"]) == 4
    assert s.get(f"/radar/snapshots/{old['id']}") == old
    s.state.account = OTHER
    s.get(f"/radar/snapshots/{old['id']}", status=404, code="NOT_FOUND")
    s.post("/radar/evaluate", request, status=404, code="NOT_FOUND")


LADDER_METRICS = {
    "delay": 1, "max_weight": 0.1, "self_corr": 0.70, "turnover": 0.10, "correlation": 0.30,
    "sharpe": 2, "fitness": 1, "delay1_sharpe": 2, "subuniverse_sharpe": 0.5,
    "universe_illiquid": False, "illiquid_after_cost_sharpe": 0.1,
}
WEIGHT_BANDS = {"pass_max": 0.08, "is_max": 0.10, "pass_comparator": "<=", "is_comparator": "<=", "verified": True}
SUBUNIVERSE = {"threshold": 0.5, "comparator": ">=", "verdict": "PASS", "verified": True}


def ladder(*, subuniverse=SUBUNIVERSE, **metrics):
    return evaluate_is_ladder(
        LADDER_METRICS | metrics, weight_bands=WEIGHT_BANDS, sharpe_min={0: 2, 1: 2},
        fitness_min={0: 1, 1: 1}, subuniverse_rule=subuniverse, source="verified fixture",
    )


@pytest.mark.parametrize(("metrics", "verdicts", "grade"), [
    ({"max_weight": 0.08, "sharpe": 1.5, "turnover": 0.10, "correlation": 0.30},
     ["PASS", "CONDITION_INACTIVE", "CONDITION_INACTIVE"], "0.75"),
    ({"sharpe": 1.7, "turnover": 0.30, "correlation": 0.30},
     ["PASS", "PASS", "CONDITION_INACTIVE"], "0.85"),
    ({"sharpe": 2.0, "turnover": 0.31, "correlation": None},
     ["PASS", "PASS", "PASS"], "1.00"),
    ({"sharpe": 2.0, "turnover": None, "correlation": 0.31},
     ["PASS", "NOT_EVALUATED", "PASS"], "1.00"),
    ({"sharpe": 2.0, "turnover": 0.30, "correlation": None},
     ["PASS", "PASS", "NOT_EVALUATED"], "0.85"),
    ({"sharpe": 2.0, "turnover": None, "correlation": 0.30},
     ["PASS", "NOT_EVALUATED", "NOT_EVALUATED"], "0.75"),
    ({"sharpe": 2.0, "turnover": None, "correlation": None},
     ["PASS", "NOT_EVALUATED", "NOT_EVALUATED"], "0.75"),
])
def test_sc006_ladder_thresholds_and_three_valued_or(metrics, verdicts, grade):
    result = ladder(**metrics)
    steps = result["payload"]["steps"]
    assert len(steps) == 9
    assert steps[0]["weight_band"] == ("PASS" if "max_weight" in metrics else "WARN_OS")
    assert steps[0]["verdict"] == "PASS"
    assert (steps[1]["observed"], steps[1]["threshold"], steps[1]["verdict"]) == (0.70, 0.70, "PASS")
    assert [step["threshold"] for step in steps[2:5]] == [1.5, 1.7, 2.0]
    assert [step["verdict"] for step in steps[2:5]] == verdicts
    assert [step["verdict"] for step in steps[5:]] == ["PASS", "CONDITION_INACTIVE", "PASS", "CONDITION_INACTIVE"]
    assert result["summary"]["clears_at"] == result["summary"]["highest_sharpe_grade"] == grade
    assert all(step["remedy"] is None for step in steps)


@pytest.mark.parametrize(("metrics", "subuniverse", "index", "margin", "grade"), [
    ({"max_weight": 0.11}, SUBUNIVERSE, 1, -0.01, None),
    ({"self_corr": 0.700001}, SUBUNIVERSE, 2, -0.000001, None),
    ({"sharpe": 1.49}, SUBUNIVERSE, 3, -0.01, None),
    ({"sharpe": 1.69, "turnover": 0.30}, SUBUNIVERSE, 4, -0.01, "0.75"),
    ({"sharpe": 1.99, "turnover": 0.31}, SUBUNIVERSE, 5, -0.01, "0.85"),
    ({"fitness": 0.9}, SUBUNIVERSE, 6, -0.1, "0.75"),
    ({"delay": 0, "delay1_sharpe": 2.1}, SUBUNIVERSE, 7, -0.1, "0.75"),
    ({"subuniverse_sharpe": 0.4}, SUBUNIVERSE | {"verdict": "FAIL"}, 8, -0.1, "0.75"),
    ({"universe_illiquid": True, "illiquid_after_cost_sharpe": 0}, SUBUNIVERSE, 9, 0, "0.75"),
])
def test_sc006_first_failure_signed_margin_and_masking(metrics, subuniverse, index, margin, grade):
    result = ladder(subuniverse=subuniverse, **metrics)
    steps = result["payload"]["steps"]
    failed = steps[index - 1]
    assert failed["verdict"] == "FAIL" and failed["remedy"]
    assert failed["margin"] == pytest.approx(margin)
    assert [step["step"] for step in steps if step["remedy"]] == [index]
    assert {step["reason_code"] for step in steps[index:]} == ({"MASKED_AFTER_FAILURE"} if index < 9 else set())
    assert all(step["verdict"] == "NOT_EVALUATED" and step["condition"] == "MASKED"
               and step["margin"] is None and step["observed"] is not None for step in steps[index:])
    summary = result["summary"]
    assert (summary["first_failed_step"], summary["clears_at"]) == (index, grade)
    assert summary["next_requirement"] == {
        "step": index, "status": "FAIL", "margin": failed["margin"], "reason": failed["reason"],
    }
    if index == 1:
        assert failed["weight_band"] == "FAIL_IS"


@pytest.mark.parametrize("delay", [None, 2])
def test_sc006_unsupported_or_missing_delay(delay):
    result = ladder(delay=delay, turnover=0.4, universe_illiquid=True)
    steps = result["payload"]["steps"]
    assert [(step["verdict"], step["threshold"], step["reason_code"]) for step in steps[2:6]] == [
        ("NOT_EVALUATED", None, "MISSING_REQUIREMENT"),
    ] * 4
    assert steps[6]["verdict"] == ("NOT_EVALUATED" if delay is None else "CONDITION_INACTIVE")
    assert [step["verdict"] for step in steps[7:]] == ["PASS", "PASS"]
    assert result["summary"]["clears_at"] is None
    assert result["summary"]["next_requirement"]["step"] == 3
    assert result["summary"]["next_requirement"]["margin"] is None


@pytest.mark.parametrize(("rule", "reason"), [
    (None, "MISSING_REQUIREMENT"),
    ({"threshold": 0.5, "comparator": ">="}, "MISSING_PLATFORM_VERDICT"),
    (SUBUNIVERSE | {"verdict": "FAIL"}, "CONFLICTING_PLATFORM_VERDICT"),
])
def test_sc006_unknown_subuniverse_allows_independent_after_cost_check(rule, reason):
    result = ladder(subuniverse=rule, universe_illiquid=True)
    sub, after_cost = result["payload"]["steps"][-2:]
    assert (sub["verdict"], sub["reason_code"], sub["margin"], sub["remedy"]) == ("NOT_EVALUATED", reason, None, None)
    assert after_cost["verdict"] == "PASS"
    assert result["summary"]["next_requirement"]["step"] == 8


def test_sc006_ladder_http_uses_scoped_saved_evidence(scenario):
    s = scenario
    alpha = "ladder-alpha"
    reference = s.ref("CHECK_BUNDLE", "ladder", alpha_id=alpha, metrics=LADDER_METRICS | {"sharpe": 1.5},
                      weight_bands=WEIGHT_BANDS, subuniverse_rule=SUBUNIVERSE, sharpe_min={"1": 2},
                      fitness_min={"1": 1}, evidence_type="check_bundle")
    body = {"region": REGION, "request_id": uid(), "alpha_id": alpha, "evidence_ref": reference}
    report = s.post("/diagnostics/is-ladder", body)
    assert report["summary"]["highest_sharpe_grade"] == "0.75"
    assert report["payload"]["steps"][0]["reason_code"] == "WARN_OS"
    assert s.post("/diagnostics/is-ladder", body, status=200) == report
    assert s.get(f"/diagnostics/{report['id']}") == report
    s.post("/diagnostics/is-ladder", body | {"region": OTHER_REGION}, status=409, code="HASH_MISMATCH")
    s.post("/diagnostics/is-ladder", body | {"region": OTHER_REGION, "request_id": uid()}, status=404, code="NOT_FOUND")
    s.state.account = OTHER
    s.get(f"/diagnostics/{report['id']}", status=404, code="NOT_FOUND")
    s.post("/diagnostics/is-ladder", body, status=404, code="NOT_FOUND")


def test_sc007_taxonomy_structured_attribution_and_redaction(scenario):
    s = scenario
    long_message = "Tiếng Việt 🧪 " * 53
    secret = "offline-private-value"
    verified = {"verified": True, "source": "saved checks", "original_verdict": "FAIL",
                "scope": {"region": REGION, "authorization": secret}, "denominator": 20}
    rows = [
        {"code": "LOW_SHARPE", "result_id": "same-1"},
        {"code": "LOW_SHARPE", "result_id": "same-1"},
        {"code": "LOW_SHARPE", "result_id": "second-2"},
        {"code": "LOW_FITNESS", "result_id": "fitness-3"},
        {"code": "LOW_SUB_UNIVERSE_SHARPE", "result_id": "sub-4"},
        {"code": "SELF_CORRELATION", "result_id": "structural-5"},
        {"code": "LOW_2Y_SHARPE", "result_id": "two-year-6"},
        {"code": "OPERATOR_DENIED", "message": "Shared failure notification"},
        {"code": "DATASET_ACCESS_DENIED"},
        {"code": "PARAM_SIGNATURE"},
        {"code": "UNIT_TYPE"},
        {"http_status": 429, "message": "Shared failure notification"},
        {"code": "TIMEOUT"},
        {"code": "NETWORK", "message": f'Authorization: Bearer {secret}'},
        {"code": "UNVERIFIED", "message": long_message},
        {"code": "OPERATOR_DENIED", "http_status": 429},
        {"code": "LOW_SHARPE", "verified": False},
    ]
    errors = [verified | row | {"error_id": f"error-{i:02}"} for i, row in enumerate(rows)]
    result = evaluate_failure_taxonomy(errors, check_results=[errors[0] | {"check_code": "LOW_SHARPE"}])
    assert result["summary"]["bucket_counts"] == {RESEARCH: 7, PLATFORM: 4, TECHNICAL: 3, "UNCLASSIFIED": 3}
    payload = result["payload"]
    assert [item["bucket"] for item in payload["errors"]] == (
        [RESEARCH] * 7 + [PLATFORM] * 4 + [TECHNICAL] * 3 + ["UNCLASSIFIED"] * 3
    )
    assert {row["check_code"]: row["count"] for row in payload["fact_channel"]} == {
        "LOW_SHARPE": 2, "LOW_FITNESS": 1, "LOW_SUB_UNIVERSE_SHARPE": 1, "SELF_CORRELATION": 1, "LOW_2Y_SHARPE": 1,
    }
    assert all(row["denominator"] == 20 and row["scope"] == {"region": REGION} for row in payload["fact_channel"])
    assert payload["errors"][13]["original_excerpt"] is None
    assert "credentials" in payload["errors"][13]["excerpt_reason"]
    excerpt = payload["errors"][14]
    assert excerpt["original_excerpt"] == long_message[:512] and excerpt["truncated"] is True
    assert excerpt["warning"] == "Không dùng để nhận định nghiên cứu"
    assert secret not in json.dumps(payload, ensure_ascii=False)
    weak = payload["weak_signal_channel"]
    assert {w["check_code"] for w in weak} == {"LOW_SHARPE", "LOW_FITNESS", "LOW_SUB_UNIVERSE_SHARPE"}
    assert not re.search(r"[0-9]", json.dumps(weak, ensure_ascii=False))

    refs = [s.ref("FAILURE", f"failure-{i:02}", **error) for i, error in enumerate(errors)]
    body = {"request_id": uid(), "region": REGION, "evidence_refs": refs}
    report = s.post("/diagnostics/failures", body)
    assert report["summary"] == result["summary"]
    assert report["payload"]["weak_signal_channel"] == weak
    assert not re.search(r"[0-9]", json.dumps(report["payload"]["weak_signal_channel"], ensure_ascii=False))
    assert secret not in json.dumps(report, ensure_ascii=False)
    assert s.post("/diagnostics/failures", body, status=200) == report
    assert s.get(f"/diagnostics/{report['id']}") == report
    assert len(s.history(event_type="FAILURE_CLASSIFIED")) == len(rows)


@pytest.mark.parametrize("table", [
    "quality_preflight_runs", "quality_radar_snapshots", "quality_diagnostic_reports", "quality_guard_audit_events",
])
def test_sc007_immutable_tables_reject_update_delete_and_replace(scenario, table):
    s = scenario
    if table == "quality_radar_snapshots":
        s.service.evaluate_radar(ACCOUNT, REGION, direction_kind="BATCH", direction_key="immutability",
                                 observations=[1, 2], actor_id=ACTOR)
    elif table == "quality_diagnostic_reports":
        s.service.evaluate_is_ladder_report(ACCOUNT, REGION, metrics=LADDER_METRICS, actor_id=ACTOR)
    else:
        s.preflight(candidate("immutable", "rank(close)"))

    with s.engine.connect() as db:
        assert db.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
        assert db.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        assert db.exec_driver_sql("PRAGMA recursive_triggers").scalar() == 1
        assert db.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        original = db.exec_driver_sql(f"SELECT * FROM {table}").one()
        for statement in (
            f"UPDATE {table} SET id = id",
            f"DELETE FROM {table}",
            f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}",
        ):
            with pytest.raises(IntegrityError, match=rf"{table} is append-only") as err:
                db.exec_driver_sql(statement)
            assert err.value.orig.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_TRIGGER
            db.rollback()
            assert db.exec_driver_sql(f"SELECT * FROM {table}").one() == original


def append_history(s, reason, *, when=NOW, alpha_id=None, evidence=None):
    account = s.state.account
    with s.sessions.begin() as db:
        # The audit writer records whether this account had verified 022 ownership at capture.
        guards._policy(db, account, REGION, when)
        row = s.service._audit(db, account, REGION, ACTOR, when, "POLICY_CHANGED",
                               reason, alpha_id=alpha_id, evidence=evidence)
        return row.id


def test_sc007_history_keyset_watermark_correction_and_exports(scenario):
    s = scenario
    alpha = "same-alpha"
    s.sim("rank(close)", alpha_id=alpha)
    reasons = [
        "=SUM(A1:A2)", "+foo", "-foo", "@foo",
        " \u200b=hidden", " \x01+hidden", "\t \u200b-hidden", " \x1f@hidden",
        'Tiếng Việt "ghi chú", dòng đầu\r\ndòng sau 🧪',
    ]
    typed_evidence = {"number": -25, "verified": True, "missing": None, "multiline": "a\r\nb"}
    expected = {append_history(s, reason, alpha_id=alpha, evidence=typed_evidence): reason for reason in reasons}
    older = append_history(s, "older", when=NOW - timedelta(hours=2), alpha_id=alpha)
    expected[older] = "older"
    filters = {"region": REGION, "alpha_id": alpha}
    expected_ids = sorted(set(expected) - {older}) + [older]
    first = s.get("/history", params=filters | {"limit": 2})
    assert [r["id"] for r in first["items"]] == expected_ids[:2]
    assert first["next_cursor"]
    assert all(r["dossier_url"] == f"/results?source=all&alpha={alpha}" for r in first["items"])
    watermark = first["watermark"]
    raw_watermark = base64.urlsafe_b64decode(watermark + "=" * (-len(watermark) % 4))
    with s.sessions() as db:
        cutoff = db.scalar(select(func.max(M.QualityGuardAuditEvent.ingest_seq)).filter_by(account_id=ACCOUNT))
    assert json.loads(raw_watermark[:-32])["cutoff"] == cutoff

    newer = append_history(s, "inserted after bookmark", when=NOW + timedelta(hours=2), alpha_id=alpha)
    backdated = append_history(s, "backdated after bookmark", when=NOW - timedelta(hours=1), alpha_id=alpha)
    original = s.get(f"/history/{expected_ids[0]}")
    correction = s.post(f"/history/{original['id']}/corrections", {"reason": "Corrected source interpretation"})
    assert (correction["corrected_event_id"], correction["event_type"], correction["actor_id"]) == (
        original["id"], "CORRECTION", ACTOR,
    )
    assert s.get(f"/history/{original['id']}") == original
    bookmark = first["next_cursor"]
    tampered = ("A" if bookmark[0] != "A" else "B") + bookmark[1:]
    s.get("/history", params=filters | {"cursor": tampered}, status=400, code="INVALID_INPUT")
    s.get("/history", params=filters | {"cursor": bookmark, "event_type": "POLICY_CHANGED"},
          status=400, code="INVALID_INPUT")
    tampered_watermark = ("A" if watermark[0] != "A" else "B") + watermark[1:]
    s.get("/exports/history", params=filters | {"format": "json", "watermark": tampered_watermark},
          status=400, code="INVALID_INPUT")

    items, next_page = first["items"], bookmark
    while next_page:
        page = s.get("/history", params=filters | {"limit": 2, "cursor": next_page})
        assert page["watermark"] == watermark
        items.extend(page["items"])
        next_page = page["next_cursor"]
    assert [r["id"] for r in items] == expected_ids
    assert {r["id"] for r in s.history(**filters)} == set(expected_ids) | {newer, backdated, correction["id"]}

    downloads = {}
    for format_ in ("json", "csv"):
        response = s.request("GET", "/exports/history", params=filters | {"format": format_, "watermark": watermark})
        assert response.headers["content-disposition"] == f'attachment; filename="quality-guards-history.{format_}"'
        downloads[format_] = response
    assert downloads["json"].headers["content-type"] == "application/json"
    assert downloads["json"].json() == {"items": items}
    assert downloads["csv"].headers["content-type"] == "text/csv; charset=utf-8"
    content = downloads["csv"].content
    assert content.startswith(codecs.BOM_UTF8) and content.endswith(b"\r\n")
    assert content.count(b"\n") == content.count(b"\r\n") == len(items) + 2
    parsed = list(csv.DictReader(io.StringIO(content.decode("utf-8-sig"), newline="")))
    assert [row["id"] for row in parsed] == expected_ids
    for csv_row, row in zip(parsed, items, strict=True):
        reason = expected[row["id"]]
        assert row["reason"] == reason
        assert csv_row["reason"] == ("'" + reason if reason in reasons[:-1] else reason)
        assert csv_row["dossier_url"] == row["dossier_url"]
        assert csv_row["corrected_event_id"] == ""
        assert row["corrected_event_id"] is None
        saved = json.loads(csv_row["evidence"])
        assert saved == row["evidence"]
        if row["id"] != older:
            assert saved == typed_evidence
            assert type(saved["number"]) is int and saved["verified"] is True

    s.state.account = OTHER
    foreign_ref = append_history(s, "same ID with no local proof", alpha_id=alpha)
    assert s.get(f"/history/{foreign_ref}")["dossier_url"] is None
    s.sim("rank(open)", alpha_id=alpha)
    local_ref = append_history(s, "same ID with account B proof", alpha_id=alpha)
    assert s.get(f"/history/{local_ref}")["dossier_url"] == f"/results?source=all&alpha={alpha}"
    assert s.get(f"/history/{foreign_ref}")["dossier_url"] is None
    assert {r["id"] for r in s.history(**filters)} == {foreign_ref, local_ref}
    s.get(f"/history/{original['id']}", status=404, code="NOT_FOUND")
    s.post(f"/history/{original['id']}/corrections", {"reason": "Foreign event"}, status=404, code="NOT_FOUND")
    s.get("/history", params=filters | {"cursor": bookmark}, status=400, code="INVALID_INPUT")
    s.get("/exports/history", params=filters | {"format": "csv", "watermark": watermark},
          status=400, code="INVALID_INPUT")


def test_sc007_http_security_and_no_store_on_every_response(scenario, monkeypatch):
    s = scenario
    params = {"region": REGION}
    origin = get_settings().frontend_dev_origin
    preflight_headers = {"Origin": origin, "Access-Control-Request-Method": "PATCH"}
    response = s.request("OPTIONS", "/policy", headers=preflight_headers)
    assert response.headers["access-control-allow-origin"] == origin
    s.get("/missing-route", status=404, code="NOT_FOUND")
    method = s.request("DELETE", "/policy", status=405, code="INVALID_INPUT")
    assert "GET" in method.headers["Allow"]
    for headers in (
        {"Origin": "https://invalid.example"}, {"Origin": "http://127.0.0.1:9876"},
        {"Host": "invalid.example"}, [("Host", "127.0.0.1"), ("Host", "invalid.example")],
        [("Origin", origin), ("Origin", origin)],
    ):
        s.request("GET", "/policy", params=params, headers=headers, status=403, code="INVALID_INPUT")
    s.request("OPTIONS", "/unmatched", headers=preflight_headers | {"Origin": "https://invalid.example"},
              status=403, code="INVALID_INPUT")
    from app.main import app

    with closing(TestClient(app, base_url="http://127.0.0.1", client=("198.51.100.25", 51000),
                            raise_server_exceptions=False)) as remote:
        s.request("GET", "/policy", params=params, client=remote, status=403, code="INVALID_INPUT",
                  headers={"Forwarded": "for=127.0.0.1", "X-Forwarded-For": "127.0.0.1"})

    s.request("PATCH", "/policy", content=b'{"region":"USA","region":"EUR","expected_revision":0}',
              headers={"Content-Type": "application/json"}, status=400, code="INVALID_INPUT")
    s.request("PATCH", "/policy", content=b'{"region":"USA","radar_sharpe_threshold":NaN}',
              headers={"Content-Type": "application/json"}, status=400, code="INVALID_INPUT")
    s.get("/policy", params=params | {"account_id": OTHER}, status=400, code="INVALID_INPUT")
    s.get("/policy", params=params, headers={"X-Account-Id": OTHER}, status=400, code="INVALID_INPUT")
    s.get("/policy", params=[("region", REGION), ("region", OTHER_REGION)], status=400, code="INVALID_INPUT")
    s.get("/policy", status=400, code="INVALID_INPUT")
    s.get("/policy", params=params | {"unexpected": "field"}, status=400, code="INVALID_INPUT")
    s.get("/preflight/not-a-uuid", status=400, code="INVALID_INPUT")
    s.get(f"/preflight/{uid()}", status=404, code="NOT_FOUND")
    invalid = candidate("scope", "rank(close)")
    for injected in (
        {"account_id": OTHER, "candidates": [invalid]},
        {"candidates": [invalid | {"settings": invalid["settings"] | {"account_id": OTHER}}]},
        {"candidates": [invalid | {"settings": invalid["settings"] | {"unsupported": True}}]},
        {"candidates": [invalid, invalid]},
        {"candidates": []},
        {"candidates": [candidate("wrong-region", "close", region=OTHER_REGION)]},
    ):
        s.post("/preflight", params | {"request_id": uid()} | injected, status=400, code="INVALID_INPUT")
    s.request("PATCH", "/policy", json=params | {"expected_revision": 0, "reason": "", "unknown": True},
              status=400, code="INVALID_INPUT")
    s.state.account = None
    s.get("/policy", params=params, status=401, code="AUTH_REQUIRED")
    s.get("/exports/history", params={"format": "csv"}, status=401, code="AUTH_REQUIRED")
    s.state.account = ACCOUNT

    def explode(*args, **kwargs):
        raise RuntimeError("fixture internal secret")

    monkeypatch.setattr(s.service, "get_policy", explode)
    failure = s.get("/policy", params=params, status=500, code="INTERNAL_ERROR")
    assert "fixture internal secret" not in json.dumps(failure)
