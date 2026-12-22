"""Spec 026 T039 offline backend acceptance tests."""

import base64
import codecs
import csv
import io
import json
import sqlite3
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from itertools import accumulate
from math import exp, log1p, sqrt
from pathlib import Path
from random import Random
from shutil import copyfile
from statistics import correlation, mean, stdev
from threading import Barrier
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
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
from app.db.base import _sqlite_pragmas
from app.modules import rescue_tuner as routes
from app.quality_guards import ast_dedup as ast
from app.quality_guards.service import QualityGuardsService
from app.rescue_tuner import RescueTunerError, RescueTunerService
from app.rescue_tuner import clinic, combo_planner as combo, history, robustness, settings_tuner as tuner
from app.submission_hub.service import canonical_json_bytes

API = "/api/rescue-tuner"
ACCOUNT, OTHER, ACTOR = "rescue-a", "rescue-b", "offline-actor"
USA, EUR = "USA", "EUR"
NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
SCOPE = {"account_id": ACCOUNT, "region": USA}
ALPHA = {"kind": "ALPHA", "id": "shared-alpha"}
EXPRESSION = "/* Tiếng Việt 🧪 */  rank(close) / (open+2)  "
R025, R026 = "025_quality_guards_radar", "026_rescue_combo_tuner"
ROOT = Path(__file__).resolve().parents[2]


def uid():
    return str(uuid4())


def iso(when):
    return when.isoformat(timespec="microseconds").replace("+00:00", "Z")


def command_body(revision=0, **fields):
    return dict(request_id=uid(), region=USA, expected_revision=revision, **fields)


def settings(region=USA, **changes):
    return dict(instrument="EQUITY", region=region, universe="TOP3000", delay=1,
                neutralization="INDUSTRY", decay=4, truncation=0.08, maxTrade="OFF") | changes


def levels(**changes):
    return dict(delay=[1], universe=["TOP3000"], neutralization=["INDUSTRY"],
                decay=[4], truncation=[0.08], maxTrade=["OFF"]) | changes


def dates(size, start=date(2023, 12, 29)):
    return [(start + timedelta(days=i)).isoformat() for i in range(size)]


def period(start, end):
    return {"from": start + "T00:00:00.000000Z", "to": end + "T00:00:00.000000Z",
            "calendar_ref": {"kind": "CALENDAR", "id": "offline-calendar"}}


CALENDAR = dates(820, date(2023, 11, 1))
STUDY = period(CALENDAR[1], CALENDAR[12])
HOLDOUT = period("2024-01-01", "2026-01-01")
DEFAULT_WINDOW = (CALENDAR[0], CALENDAR[250])


def pnl(days, increments, *, missing=()):
    return dict(kind="cumulative", status="OK", verified=True, calendar_dates=days,
                missing_dates=list(missing),
                records=[[day, value] for day, value in zip(days, accumulate(increments, initial=32), strict=True)
                         if day not in missing])


def sharpe(values):
    return sqrt(252) * mean(values) / stdev(values)


def os_snapshot(scope=SCOPE, **changes):
    return dict(scope, id=uid(), source="offline OS", as_of=iso(NOW), ttl_hours=24,
                status="COMPLETE", alphas_json=[], pnl_json={},
                coverage_json={"pagination_complete": True}) | changes


def alpha(expression, *, scope=SCOPE, identifier=ALPHA["id"], **changes):
    return dict(scope, scope=scope, alpha_id=identifier, expression=expression,
                expression_verified=True, settings=settings(scope["region"]), settings_verified=True,
                measurement_window=list(DEFAULT_WINDOW), window_verified=True, verified=True,
                metrics_verified=True, sharpe=1.5, fitness=0.95, status="FAIL",
                submitted=False, skipped=False, gates_complete=True, gates=[gate()]) | changes


def gate(code="LOW_FITNESS", observed=0.95, threshold=1.1, **changes):
    return dict(code=code, observed=observed, threshold=threshold, verdict="FAIL",
                comparator=">=", verified=True, applicability="APPLICABLE") | changes


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    calls = []

    def forbidden(*_args, **_kwargs):
        calls.append("live transport or session validation")
        pytest.fail("Spec 026 attempted a live BRAIN call")

    monkeypatch.setattr(requests.Session, "request", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(brain, "ui_session_status", forbidden)
    yield calls
    assert calls == []


def migration_config():
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("path_separator", "os")
    return config


def sqlite_engine(database):
    engine = create_engine(f"sqlite:///{database}", poolclass=NullPool)
    event.listen(engine, "connect", _sqlite_pragmas)
    return engine


@pytest.fixture(scope="module")
def migrated_db(tmp_path_factory):
    folder = tmp_path_factory.mktemp("rescue-026-template")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ACE_DATA_DIR", str(folder))
        get_settings.cache_clear()
        try:
            command.upgrade(migration_config(), R026)
            database = get_settings().db_path
            engine = sqlite_engine(database)
            try:
                with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as db:
                    assert db.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
                M.Base.metadata.create_all(engine, checkfirst=True)
            finally:
                engine.dispose()
            return database
        finally:
            get_settings.cache_clear()


class ScriptedExecutor:
    def __init__(self):
        self.script = deque()
        self.poll_script = deque()
        self.sends = []
        self.polls = []
        self.submissions = []

    @staticmethod
    def result(args, state, **details):
        return {key: args[key] for key in ("scope", "attempt_id", "fingerprint")} | {
            "verified": True, "state": state, **details,
        }

    @staticmethod
    def play(script, args):
        assert script, "Unexpected executor call"
        response = script.popleft()
        return response(args)

    def simulate(self, **args):
        self.sends.append(args)
        return self.play(self.script, args)

    def poll_receipt(self, **args):
        self.polls.append(args)
        return self.play(self.poll_script, args)

    def submit(self, **args):
        self.submissions.append(args)
        pytest.fail("Spec 026 must never submit")

    def simulate_result(self, state="COMPLETED", **outcome):
        self.script.append(lambda args: self.result(args, state, period=args["period"], outcome=outcome))


class Scenario:
    def __init__(self, engine, client, calls):
        self.engine, self.client, self.calls = engine, client, calls
        self.sessions = sessionmaker(engine, autoflush=False, expire_on_commit=False)
        self.state = SimpleNamespace(account=ACCOUNT, region=USA, now=NOW, generation="offline-session")
        self.executor = ScriptedExecutor()
        self.evidence = {}
        self.library, self.catalog, self.os = {}, {}, {}
        self.guards = QualityGuardsService(
            self.sessions, clock=lambda: self.state.now, identity_provider=self.identity,
            session_generation_provider=lambda: self.state.generation, initialize=False,
            evidence_resolver=lambda _db, account, ref: self.evidence.get((account, ref["kind"], ref["id"])),
        )
        self.service = RescueTunerService(
            self.sessions, clock=lambda: self.state.now,
            identity_provider=lambda: (*self.identity(), self.state.region) if self.state.account else None,
            session_generation_provider=lambda: self.state.generation,
            library_provider=lambda _db, account, region: self.library.get((account, region)),
            catalog_provider=lambda _db, account, region: self.catalog.get((account, region)),
            os_pool_provider=lambda _db, account, region: self.os.get((account, region)),
            executor=self.executor, quality_guards=self.guards, cursor_key=b"offline-rescue-026", initialize=False,
        )

    def identity(self):
        return self.state.account, ACTOR

    def seed(self, *alphas, account=ACCOUNT, region=USA, **library):
        scope = dict(account_id=account, region=region)
        self.library[account, region] = dict(scope, verified=True, complete=True, submitted_complete=True,
                                             alphas=list(alphas), **library)
        triple = [region, 1, "TOP3000"]
        self.catalog[account, region] = dict(
            scope, verified=True, complete=True, fields=dict.fromkeys(("close", "open", "volume"), "prices"),
            calendar=dict(id="offline-calendar", verified=True, dates=CALENDAR, complete_years=[2024, 2025]),
            field_metadata={field: dict(verified=True, triples=[triple]) for field in ("close", "open", "volume")},
            context_domains=[dict(triple=triple, verified=True, levels=levels(
                decay=[0, 1, 2, 3, 4, 5, 6, 8, 10, 12, 13, 14, 15, 20, 30],
                neutralization=["INDUSTRY", "MARKET", "NONE"], truncation=[0.04, 0.05, 0.08],
                maxTrade=["OFF", "ON"]))],
        )
        self.os[account, region] = os_snapshot(scope)
        return self.catalog[account, region]

    def request(self, method, suffix, *, status=200, code=None, client=None, **kwargs):
        response = (client or self.client).request(method, API + suffix, **kwargs)
        assert response.headers["Cache-Control"] == "no-store"
        assert self.calls == []
        assert response.status_code == status, response.text
        if code:
            assert response.json()["error"]["code"] == code, response.text
        return response

    def get(self, suffix, *, params=None, **kwargs):
        return self.request("GET", suffix, params={"region": self.state.region} if params is None else params,
                            **kwargs).json()

    def post(self, suffix, body, *, status=201, **kwargs):
        return self.request("POST", suffix, json=body, status=status, **kwargs).json()

    def settings_preview(self, **changes):
        return self.post("/settings-tuner/preview", command_body(**(
            dict(candidate_ref=ALPHA, study_period=STUDY, holdout_period=HOLDOUT, mode="BRUTE_FORCE",
                 objective="FITNESS", levels=levels()) | changes)))

    def robustness_preview(self, **changes):
        return self.post("/robustness/params", command_body(**(
            dict(candidate_ref=ALPHA, holdout_period=HOLDOUT) | changes)))

    def create(self, endpoint, preview, **changes):
        return self.post(endpoint, command_body(preview_id=preview["preview_id"],
                                                preview_hash=preview["preview_hash"], **changes))

    def confirm(self, endpoint, row, preview, **changes):
        return self.post(endpoint + "/confirm", command_body(row["revision"], **(
            dict(preview_id=preview["preview_id"], preview_hash=preview["preview_hash"],
                 approved_send_cap=preview["send_cap"],
                 acknowledged_warning_ids=[warning["id"] for warning in preview["warnings"]]) | changes)),
            status=200)

    def step(self, endpoint, row, *, mode="NEXT", **changes):
        body = command_body(row["revision"], confirmation_id=row["confirmation"]["confirmation_id"],
                            mode=mode, **changes)
        receipt = self.post(endpoint + "/run-step", body, status=202)
        assert receipt["brain_calls"] == 0
        assert receipt["admitted_revision"] == row["revision"] + 1
        return body, receipt, self.get(endpoint)

    def quarantine(self, expression, reason):
        run = self.guards.run_preflight(ACCOUNT, USA, actor_id=ACTOR, candidates=[
            dict(candidate_id="quarantine-evidence", expression=expression, settings=settings()),
        ])
        assert run["brain_calls"] == 0
        self.guards.ban_dead_core(ACCOUNT, USA, core_hash=run["results"][0]["core_hash"],
                                  expected_revision=0, reason=reason, actor_id=ACTOR)

    def save_alpha(self, identifier, expression="rank(close)", *, account=ACCOUNT, region=USA):
        with self.sessions.begin() as db:
            row = M.SimResult(alpha_id=identifier, alpha_owner=account, alpha_source="simulation",
                              expression=expression, region=region, universe="TOP3000", delay=1,
                              neutralization="INDUSTRY", configuration_json=json.dumps(settings(region)))
            db.add(row)
            db.flush()
            return row.id


@pytest.fixture
def scenario(tmp_path, migrated_db, monkeypatch, offline):
    monkeypatch.setenv("ACE_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    database = tmp_path / migrated_db.name
    copyfile(migrated_db, database)
    engine = sqlite_engine(database)
    try:
        from app.main import app

        # Exercise the real middleware without running startup or background workers.
        with closing(TestClient(app, base_url="http://127.0.0.1", follow_redirects=False,
                                raise_server_exceptions=False)) as client:
            s = Scenario(engine, client, offline)
            monkeypatch.setitem(app.dependency_overrides, routes.get_rescue_tuner_service, lambda: s.service)
            yield s
            assert s.executor.submissions == []
            assert not s.executor.script and not s.executor.poll_script
    finally:
        engine.dispose()
        get_settings.cache_clear()


def test_sc001_policy_replay_and_scope_isolation(scenario):
    s = scenario
    expressions = {(ACCOUNT, USA): "close", (ACCOUNT, EUR): "open",
                   (OTHER, USA): "volume", (OTHER, EUR): "-close"}
    for (account, region), expression in expressions.items():
        s.seed(alpha(expression, scope=dict(account_id=account, region=region)), account=account, region=region)
    original = s.get("/policy")
    assert (original["region"], original["revision"], original["updated_at"]) == (USA, 0, None)
    assert (original["near_miss_sharpe"], original["near_miss_fitness"]) == (1.25, 1.0)
    body = command_body(reason="Adjust local threshold", changes={"near_miss_sharpe": 1.4})
    result = s.request("PATCH", "/policy", json=body).json()
    assert result == original | {"revision": 1, "near_miss_sharpe": 1.4, "updated_at": iso(NOW)}
    s.request("PATCH", "/policy", json=body | {"reason": "Changed intent"}, status=409, code="HASH_MISMATCH")
    stale = s.request("PATCH", "/policy", json=body | {"request_id": uid()},
                      status=409, code="REVISION_CONFLICT")
    assert stale.json()["error"]["details"]["current_revision"] == 1
    next_body = command_body(1, reason="Second change", changes={"near_miss_sharpe": 1.6})
    assert s.request("PATCH", "/policy", json=next_body).json()["revision"] == 2
    assert s.request("PATCH", "/policy", json=body).json() == result
    policy_events = s.get("/history", params={"region": USA, "event_type": "POLICY_CHANGED"})["items"]
    assert sorted((row["evidence"]["before"]["revision"], row["evidence"]["after"]["revision"])
                  for row in policy_events) == [(0, 1), (1, 2)]

    scans = {}
    scan_body = command_body()
    for (account, region), expression in expressions.items():
        s.state.account, s.state.region = account, region
        if (account, region) != (ACCOUNT, USA):
            assert s.get("/policy")["revision"] == 0
            assert s.get("/clinic/near-miss/scans")["items"] == []
            for old_id in scans.values():
                s.get(f"/clinic/near-miss/scans/{old_id}", status=404, code="NOT_FOUND")
        request = scan_body | {"region": region}
        scan = s.post("/clinic/near-miss/scan", request)
        assert scan["brain_calls"] == 0
        row, = scan["results"]["rows"]
        assert (row["alpha_id"], row["expression"]) == (ALPHA["id"], expression)
        assert s.post("/clinic/near-miss/scan", request, status=200) == scan
        scans[account, region] = scan["id"]
    assert len(set(scans.values())) == 4
    s.get("/policy", params={"region": USA}, status=401, code="AUTH_REQUIRED")

@pytest.mark.parametrize(("s", "f", "failures", "eligible"), [
    (1.25, 1.0, 1, False), (1.250001, 1.0, 1, True), (1.25, 1.000001, 2, True),
    (1.5, 1.1, 3, False), (1.5, 1.1, 0, False),
])
def test_sc002_near_miss_thresholds(s, f, failures, eligible):
    checks = [gate(f"QUALITY_{i}") for i in range(failures)]
    checks += [gate("TIMEOUT", kind="TECHNICAL"), gate("OPERATOR_DENIED", kind="PERMISSION")]
    result = clinic.evaluate_near_miss(alpha("close", sharpe=s, fitness=f, gates=checks))
    assert result["failed_gate_count"] == failures
    assert (result["eligibility"] == "NEAR_MISS") is eligible


@pytest.mark.parametrize("evidence", [
    {"gates_complete": False},
    {"gates": [gate(), gate("UNKNOWN", verified=False)]},
    {"gates": [gate(), gate(observed=1.2, verdict="PASS")]},
    {"gates": [gate(observed=1.2)]},
    {"metrics_verified": False},
])
def test_sc002_near_miss_requires_verified_consistent_evidence(evidence):
    assert clinic.evaluate_near_miss(alpha("close", **evidence))["eligibility"] == "INELIGIBLE"


def test_sc002_turnover_floor_and_recovery():
    domains = {key: {"verified": True, "levels": allowed}
               for key, allowed in {"decay": [4, 12, 15], "hump": [0.02, 0.01], "neutralization": ["MARKET"]}.items()}
    result = clinic.evaluate_near_miss(alpha("x = close; x", returns=0.10, turnover=0.25), domains=domains)
    trap = result["turnover_trap"]
    target = 0.10 * 1.5**2 / 1.1**2
    assert trap["rescuable"] is True
    assert [round(float(trap[key]), 6) for key in ("recomputed_fitness", "target_max_turnover", "turnover_reduction")] == [
        round(1.5 * sqrt(0.10 / 0.25), 6), round(target, 6), round(0.25 - target, 6),
    ]
    changes = {item["parameter"]: item["change"] for item in result["suggestions"]}
    assert changes["decay"]["settings"] == settings(decay=12)
    assert changes["neutralization"]["settings"] == settings(neutralization="MARKET")
    assert changes["hump"]["expression"] == "x = close; hump((x), hump=0.01)"
    assert changes["hump"]["settings"] == settings()
    for turnover in (0.124999, 0.125, 0.125001):
        assert float(clinic.fitness(1.5, 0.10, turnover)) == pytest.approx(1.5 * sqrt(0.10 / max(0.125, turnover)))
    for turnover, threshold, reason in [
        (0.125, 1.1, "TURNOVER_AT_OR_BELOW_FLOOR"), (0.25, 1.5, "FITNESS_FAILS_AT_FLOOR"),
    ]:
        result = clinic.turnover_trap(1.5, 0.10, turnover, gate(threshold=threshold))
        assert result["reason"] == reason and result["target_max_turnover"] is None


def test_sc002_negation_ast_pairs_and_dead_zone():
    sample = []
    for field, values in {
        "close": [(0.69, 1.0)], "open": [(0.70, 1.0)],
        "volume": [(0.2, 0.3), (0.5, 0.6), (0.7, 0.99)],
        "returns": [(0.2, 0.3), (0.5, 0.6), (0.7, 1.0)],
        "vwap": [(0.3, None)], "high": [(0.2, 0.99)],
    }.items():
        for i, (positive, negative) in enumerate(values, 5):
            sample.append(alpha(f"x = ts_mean({field},{i}); (x);", identifier=f"{field}-{i}-p", sharpe=positive))
            if negative is not None:
                sample.append(alpha(f"x=ts_mean( {field}, {i} ); -(x)", identifier=f"{field}-{i}-n", sharpe=negative))
    result = clinic.negation_sweep(sample)
    fields = {row["id"]: row for row in result["fields"]}
    proposal, = result["proposals"]
    assert proposal["alpha_refs"] == ["close-5-p", "close-5-n"]
    assert fields["close"]["negation_dominant"] is True
    assert fields["open"]["negation_dominant"] is False
    assert fields["volume"]["valid_pair_count"] == fields["returns"]["valid_pair_count"] == 3
    assert fields["volume"]["dead_zone"] is True
    assert fields["returns"]["dead_zone"] is False
    assert fields["vwap"]["pairs"][0]["status"] == "UNKNOWN"
    assert fields["vwap"]["dead_zone"] is None
    assert fields["high"]["negation_dominant"] is False  # The negative side must reach 1.0.


def test_sc002_field_gap_weights_and_verified_empty():
    catalog = dict.fromkeys(["close", "open", "volume"], "prices")
    submitted = [alpha("open+volume", identifier="a"), alpha("volume", identifier="b")]
    os_members = [submitted[0], alpha("volume", identifier="c")]
    verified = dict(catalog_verified=True, submitted_complete=True, os_complete=True)
    usage = clinic.field_usage(catalog, submitted, os_members, **verified)
    result = clinic.sample_field_gaps(usage, {}, include_low_usage=True)
    counts = [0, 1, 3]
    logs = [log1p(count) for count in counts]
    weights = [exp(-value / max(logs)) for value in logs]
    assert [row["uses"] for row in result["fields"]] == counts
    assert round(usage["gini"], 6) == round(sum(abs(a - b) for a in counts for b in counts) / (6 * sum(counts)), 6)
    group, = usage["groups"]
    assert [round(group[key]["value"], 6) for key in ("coverage", "gap")] == [0.666667, 0.333333]
    assert [round(row["weight"], 6) for row in result["fields"]] == [round(w / sum(weights), 6) for w in weights]
    assert [round(row["weight"], 6) for row in result["fields"]] == [0.506480, 0.307196, 0.186324]
    empty = clinic.field_usage(catalog, [], [], **verified)
    assert empty["portfolio_status"] == "VERIFIED_EMPTY" and empty["gini"] == 0
    assert [row["weight"] for row in clinic.sample_field_gaps(empty, {})["fields"]] == [1 / 3] * 3
    missing = clinic.field_usage(catalog, [], [], **(verified | {"catalog_verified": False}))
    assert missing["portfolio_status"] == "INCOMPLETE" and missing["gini"] is None
    assert all(row["weight"] is None for row in clinic.sample_field_gaps(missing, {})["fields"])
    assert clinic.field_usage({}, [], [], **verified)["gini_reason"] == "EMPTY_CATALOG"


def test_sc002_field_gap_preflight_uses_active_025_guards(scenario, monkeypatch):
    s = scenario
    catalog = s.seed()
    catalog["templates"] = {"close": [
        dict(template_ref="1-blacklist", expression="close+open", settings=settings(), verified=True),
        dict(template_ref="2-quarantine", expression="rank(close)", settings=settings(), verified=True),
        dict(template_ref="3-clean", expression="zscore(close)", settings=settings(), verified=True),
    ]}
    ref = dict(kind="FIELD_CATALOG", id="open")
    s.evidence[ACCOUNT, "FIELD_CATALOG", "open"] = dict(
        **SCOPE, verified=True, field_name="open", source="verified catalog", original_verdict="FAIL",
        field_health=dict(attributed=True, coverage=0.05),
    )
    s.guards.add_field_blacklist(ACCOUNT, USA, field_name="open", scope="PERSISTENT",
                                 reason_code="LOW_COVERAGE", reason="Verified low coverage",
                                 evidence_ref=ref, expected_revision=0, actor_id=ACTOR)
    s.quarantine("rank(close)", "Quarantine exhausted signal")
    observed = []
    real_preflight = s.guards.run_preflight

    def record(*args, **kwargs):
        assert kwargs["db"].in_transaction()
        run = real_preflight(*args, **kwargs)
        assert run["brain_calls"] == 0
        observed.extend(row["status"] for row in run["results"])
        return run

    monkeypatch.setattr(s.guards, "run_preflight", record)
    scan = s.post("/clinic/field-gap/scan", command_body())
    result = scan["results"]
    assert scan["brain_calls"] == 0
    assert next(row for row in result["fields"] if row["id"] == "open")["weight"] is None
    proposals = {row["template_ref"]: row for row in result["proposals"] if row["template_ref"]}
    assert {"REJECT", "QUARANTINED", "PASS"} <= set(observed)
    assert proposals["1-blacklist"]["status"] == proposals["2-quarantine"]["status"] == "REFERENCE"
    assert proposals["1-blacklist"]["preflight"]["status"] == "REJECT"
    assert proposals["2-quarantine"]["preflight"]["status"] == "QUARANTINED"
    assert proposals["3-clean"]["status"] == "ELIGIBLE"


def combo_alpha(expression, days, moves, **changes):
    window = (days[0], days[-1])
    return alpha(expression, measurement_window=list(window), pnl=pnl(days, moves),
                 metrics=dict(verified=True, period=window, capital_convention="fixed", returns=0.12,
                              turnover=0.2, fitness=1.4), **changes)


@pytest.mark.parametrize(("mode", "weight", "sign"), [("STANDARDIZED", 1, 1), ("WEIGHTED", 0.5, -1)])
def test_sc003_forecast_curves_and_metrics_against_reference(mode, weight, sign):
    days = dates(251)
    left = [4 + (-2 if i % 2 else 2) for i in range(250)]
    right = [2 + (i % 5) * 4 for i in range(250)]
    parent = combo_alpha("rank(close)", days, left)
    companion = combo_alpha("rank(volume)", days, right)
    companion["metrics"].update(returns=0.06, turnover=0.08)
    result = combo.forecast_combo(parent, companion, scope=SCOPE, period=(days[0], days[-1]),
                                  calendar_dates=days, mode=mode, weight=weight, sign=sign)
    rho = correlation(left, right)
    theoretical = (sharpe(left) + sign * sharpe(right)) / sqrt(2 + 2 * sign * rho)
    if mode == "STANDARDIZED":
        a, b = 1 / stdev(left), 1 / stdev(right)
        expected = [a * (x - mean(left)) + b * (y - mean(right)) for x, y in zip(left, right)]
        predicted = theoretical
    else:
        a, b = 1, weight * sign
        expected = [x + b * y for x, y in zip(left, right)]
        predicted = sharpe(expected)
    returns = (a * 0.12 + b * 0.06) / (a + abs(b))
    turnover = (a * 0.2 + abs(b) * 0.08) / (a + abs(b))
    fitness = predicted * sqrt(abs(returns) / max(0.125, turnover))
    assert (result["status"], result["brain_calls"], result["overlap_days"]) == ("OK", 0, 250)
    assert [(point["previous_date"], point["current_date"]) for point in result["curve"]] == list(zip(days, days[1:]))
    assert [round(point["increment"], 6) for point in result["curve"]] == [round(x, 6) for x in expected]
    for name, value in dict(raw_rho=rho, signed_rho=sign * rho, theoretical_sharpe=theoretical,
                            curve_sharpe=sharpe(expected), predicted_sharpe=predicted, returns=returns,
                            turnover=turnover, fitness=fitness, fitness_delta=fitness - 1.4,
                            turnover_reduction=0.2 - turnover).items():
        assert round(result[name], 6) == round(value, 6), name


@pytest.mark.parametrize(("count", "gap", "flat", "overlap", "accepted"), [
    (249, None, False, 249, False), (250, None, False, 250, True),
    (251, 110, False, 249, False), (252, 110, False, 250, True),
    (250, None, True, 250, False),
])
def test_sc003_adjacent_exact_intervals(count, gap, flat, overlap, accepted):
    days = dates(count + 1)
    parent = combo_alpha("close", days, [i % 3 + 1 for i in range(count)])
    points = [2 if flat else i % 7 + 1 for i in range(count)]
    companion = combo_alpha("open", days, points)
    if gap is not None:
        companion["pnl"] = pnl(days, points, missing=[days[gap]])
    result = combo.forecast_combo(parent, companion, scope=SCOPE, period=(days[0], days[-1]), calendar_dates=days)
    assert result["overlap_days"] == overlap
    assert (result["status"] == "OK") is accepted
    assert len(result["curve"]) == (overlap if accepted else 0)
    if gap is not None:
        assert result["coverage"]["companion_gaps"] == [(days[gap - 1], days[gap]), (days[gap], days[gap + 1])]
        assert all(days[gap] not in (row["previous_date"], row["current_date"]) for row in result["curve"])
        assert not any(row["previous_date"] == days[gap - 1] and row["current_date"] == days[gap + 1]
                       for row in result["curve"])

def lineage(root, *members, **changes):
    return dict(root_id=root, members=members, verified=True, complete=True,
                ancestry_verified=True, ancestor_ids=[]) | changes


def test_sc003_observed_peak_ranking_and_ancestry():
    def member(identifier, fitness, sharpe_value, grade="EXCELLENT"):
        return dict(alpha_id=identifier, fitness=fitness, sharpe=sharpe_value, grade=grade,
                    grade_verified=True, metrics_verified=True, expression="close+open")

    a = lineage("root-a", member("b", 2, 2), member("a", 2, 2), member("c", 2, 1.9),
                member("d", 1.9, 3), member("weak", 3, 3, grade="AVERAGE"))
    b = lineage("root-b", member("e", 2.5, 2))
    decision = combo.cross_lineage_pair([a, b])
    assert decision["lineage_independent"] is True
    assert [r["alpha_id"] for r in decision["parents"]] == ["e", "a"]
    assert decision["term_counts"] == [2, 2]
    for changes, reason in [
        ({"ancestor_ids": ["root-a"]}, "LINEAGES_SHARE_ANCESTRY"),
        ({"ancestry_verified": False}, "LINEAGE_INDEPENDENCE_UNVERIFIED"),
        ({"complete": False}, "LINEAGE_MEMBERSHIP_UNVERIFIED"),
    ]:
        bad = combo.cross_lineage_pair([a, b | changes])
        assert bad["lineage_independent"] is False and reason in bad["reasons"]


def selection_candidate(days, moves, *, identifier="child", root="root-a", companion="comp",
                        kind="CROSS_LINEAGE", expressions=("close+open", "volume+vwap"), **changes):
    parents = [dict(alpha_id=identifier + "-parent", root_id=root, expression=expressions[0]),
               dict(alpha_id=companion, root_id="root-b", expression=expressions[1])]
    return dict(id=identifier, kind=kind, scope=SCOPE, period=(days[0], days[-1]), fitness=2.0,
                parents=parents, predicted_sharpe=2.5, turnover=0.15, returns=0.12, raw_rho=0.3,
                fitness_delta=0.01, mode="STANDARDIZED", weight=1, sign=1, status="OK",
                lineage_independent=True, expression="close+open+volume+vwap",
                settings=settings(), settings_verified=True, rendering_verified=True,
                preflight={"status": "PASS", "mandatory_evaluated": True},
                curve=[dict(previous_date=a, current_date=b, increment=x)
                       for a, b, x in zip(days[:-1], days[1:], moves, strict=True)]) | changes


@pytest.mark.parametrize("kind", ["OS", "OTHER_LINEAGE", "CYCLE_CHILD"])
@pytest.mark.parametrize(("flips", "sign", "expected"), [(48, 1, "VETO"), (48, -1, "VETO"), (50, 1, "CLEAR")])
def test_sc003_signed_correlation_veto(kind, flips, sign, expected):
    days = dates(321)
    x = [(-1)**i for i in range(320)]
    y = [sign * value * (-1 if i < flips else 1) for i, value in enumerate(x)]
    snapshot = os_snapshot()
    options = {}
    row = selection_candidate(days, x, kind="COMPLEMENTARY" if kind == "OTHER_LINEAGE" else "CROSS_LINEAGE")
    if kind == "OS":
        snapshot.update(alphas_json=[dict(SCOPE, alpha_id="peer", stage="OS")], pnl_json={"peer": pnl(days, y)})
    elif kind == "OTHER_LINEAGE":
        options["other_lineage_peaks"] = [dict(alpha_id="peer", root_id="other", pnl=pnl(days, y))]
    else:
        options["selected"] = [selection_candidate(days, y, identifier="peer")]
    result = combo.select_cycle([row], scope=SCOPE, calendar_dates=days, os_snapshot=snapshot, now=NOW, **options)
    selected, = result["candidates"]
    comparator, = selected["comparators"]
    assert comparator["kind"] == kind
    assert comparator["rho"] == pytest.approx(sign * (320 - 2 * flips) / 320)
    assert comparator["status"] == expected
    assert selected["status"] == ("VETOED" if expected == "VETO" else "SELECTED")


def orthogonal_moves(bits, size=256):
    return [1 if (i & bits).bit_count() % 2 else -1 for i in range(size)]


def test_sc003_selection_target_and_hard_cycle_limits():
    days = dates(257)

    def select_rows(rows, **changes):
        return combo.select_cycle(rows, scope=SCOPE, calendar_dates=days, now=NOW,
                                  **({"os_snapshot": os_snapshot(), "other_lineage_peaks": []} | changes))

    assert (combo.MAX_LINEAGES_PER_COMPANION, combo.MAX_MERGE_TERMS, combo.MAX_MERGES_PER_CYCLE) == (3, 4, 10)
    rows = [selection_candidate(days, orthogonal_moves(i + 1), identifier=f"child-{i:02}") for i in range(11)]
    result = select_rows(rows)
    assert result["os_status"] == "VERIFIED_EMPTY"
    assert result["selected_count"] == 10
    assert result["candidates"][-1]["reasons"] == ["CYCLE_CHILD_CAP"]
    first = result["candidates"][0]
    assert (first["status"], first["term_counts"], first["target_met"], first["target_grade"]) == (
        "SELECTED", [2, 2], True, "EXCELLENT",
    )
    below, = select_rows([rows[0] | {"fitness": 1.999999}])["candidates"]
    assert below["target_met"] is False and below["target_grade"] is None
    terms = selection_candidate(days, orthogonal_moves(1), expressions=("close+open+high", "volume+vwap+low"))
    assert select_rows([terms])["candidates"][0]["reasons"] == ["MERGE_TERM_CAP"]
    complementary = [selection_candidate(days, orthogonal_moves(i + 1), identifier=f"child-{i}",
                                          kind="COMPLEMENTARY", root=f"root-{i}") for i in range(4)]
    result = select_rows(complementary)
    assert result["selected_count"] == 3
    assert result["candidates"][-1]["reasons"] == ["COMPANION_LINEAGE_CAP"]
    for snapshot, status in [(None, "MISSING"), (os_snapshot(status="PARTIAL"), "PARTIAL"),
                             (os_snapshot(as_of=iso(NOW - timedelta(days=2))), "EXPIRED")]:
        result = select_rows(rows[:1], os_snapshot=snapshot)
        assert result["os_status"] == status and result["selected_count"] == 0


def create_combo(s):
    days = CALENDAR[:257]
    s.seed(combo_alpha("close", days, [3 + n for n in orthogonal_moves(1)], identifier="left",
                       grade="EXCELLENT", grade_verified=True),
           combo_alpha("volume", days, [3 + n for n in orthogonal_moves(2)], identifier="right",
                       grade="GOOD", grade_verified=True),
           lineages=[lineage("root-a", "left"), lineage("root-b", "right")])
    body = command_body(kind="CROSS_LINEAGE",
                        lineage_refs=[dict(kind="LINEAGE", id=root) for root in ("root-a", "root-b")],
                        weights=[0.5], signs=[1])
    return body, s.post("/combo/plans", body)


def test_sc003_atomic_cycle_cas_and_new_preflight_block(scenario):
    s = scenario
    body, initial = create_combo(s)
    assert initial["cycle_revision"] == 1 and initial["brain_calls"] == 0
    child, = initial["selected_child_ids"]
    s.guards.ban_dead_core(ACCOUNT, USA, core_hash=ast.core_hash(initial["candidates"][0]["expression"]),
                           expected_revision=0, reason="Newly effective 025 block", actor_id=ACTOR)
    barrier = Barrier(2)

    def contend():
        request = dict(kind=body["kind"], lineage_refs=body["lineage_refs"], weights=[0.5], signs=[1],
                       cycle_id=initial["cycle_id"], request_id=uid(), expected_revision=1)
        barrier.wait(timeout=5)
        try:
            return s.service.create_combo_plan(ACCOUNT, USA, **request)
        except RescueTunerError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(lambda _: contend(), range(2)))
    winner, = [x for x in outcomes if isinstance(x, dict)]
    loser, = [x for x in outcomes if isinstance(x, RescueTunerError)]
    assert (loser.status_code, loser.code, loser.details["current_revision"]) == (409, "REVISION_CONFLICT", 2)
    assert winner["cycle_revision"] == 2 and winner["selected_child_ids"] == []
    assert any(row["preflight"]["status"] == "QUARANTINED" for row in winner["candidates"])
    assert s.get(f"/combo/plans/{initial['id']}")["selected_child_ids"] == [child]
    assert len(s.get("/combo/plans")["items"]) == 2
    assert len(s.get("/history", params=dict(region=USA, event_type="COMBO_PLAN"))["items"]) == 2


def test_sc004_verified_context_intersection_presets_none_and_cap():
    triple = (USA, 1, "TOP3000")
    metadata = {"close": dict(verified=True, triples=[triple, (USA, 0, "TOP3000")]),
                "open": dict(verified=True, triples=[triple, (USA, 1, "TOP1000"), (EUR, 1, "TOP3000")])}
    supported = dict(verified=True, levels=levels(decay=[4, 12, 13, 14, 15], truncation=[0.04, 0.05, 0.08],
                                                   neutralization=["INDUSTRY", "MARKET", "NONE"]))

    def preview(mode, **changes):
        return tuner.preview_settings(EXPRESSION, settings(), mode=mode, scope=SCOPE,
                                      study_window=DEFAULT_WINDOW, holdout_window=HOLDOUT_WINDOW,
                                      context_domains={triple: supported}, field_metadata=metadata, **changes)

    result = tuner.metadata_intersection(EXPRESSION, metadata, region=USA)
    assert result["contexts"] == [triple]
    assert [row["field"] for row in result["field_metadata"]] == ["close", "open"]
    for extra, status in [({}, "MISSING"), ({"volume": dict(verified=True, conflicting=True, triples=[triple])}, "CONFLICTING")]:
        missing = tuner.metadata_intersection(EXPRESSION + "+volume", metadata | extra, region=USA)
        assert missing["status"] == "UNKNOWN" and missing["contexts"] == []
        assert missing["field_metadata"][-1]["status"] == status

    preset = preview("TURNOVER_RESCUE_PRESET")
    assert preset["expression"] == EXPRESSION
    assert [(row["settings"]["decay"], float(row["settings"]["truncation"])) for row in preset["tuples"]] == [
        (decay, truncation) for decay in (12, 13, 14, 15) for truncation in (0.04, 0.05)
    ]
    assert {row["settings"]["neutralization"] for row in preset["tuples"]} == {"MARKET"}
    grid = levels(delay=[0, 1, 1], universe=["TOP3000", "TOP1000"],
                  neutralization=["INDUSTRY", "industry", "NONE"], decay=[4, 4, 12])
    denied = preview("BRUTE_FORCE", levels=grid)
    allowed = preview("BRUTE_FORCE", levels=grid, allow_none=True, send_cap=3)
    assert len(denied["tuples"]) == len(denied["planned_order"]) == 2
    assert {row["reason"] for row in denied["excluded"]} == {
        "CONTEXT_OUTSIDE_FIELD_INTERSECTION", "NONE_OPT_IN_REQUIRED",
    }
    assert len(allowed["tuples"]) == 4 and len(set(allowed["planned_order"])) == 4
    assert allowed["can_confirm"] is False and allowed["blockers"] == ["FIXED_SWEEP_EXCEEDS_SEND_CAP"]


HOLDOUT_WINDOW = ("2025-01-01", "2025-12-31")


def test_sc004_tpe_seeded_order_and_score_oracle():
    triple = (USA, 1, "TOP3000")
    grid = levels(decay=[2, 3, 4, 5], neutralization=["INDUSTRY", "MARKET"], maxTrade=["OFF", "ON"])
    preview = tuner.preview_settings("rank(close)", settings(), scope=SCOPE, study_window=DEFAULT_WINDOW,
                                    holdout_window=HOLDOUT_WINDOW, mode="TPE", seed=1701, objective="FITNESS",
                                    levels=grid, field_metadata={"close": dict(verified=True, triples=[triple])},
                                    context_domains={triple: dict(verified=True, levels=grid)})
    assert preview["planned_order"] is None and preview["required_new_sends"] is None
    indexed = {row["tuple_id"]: row for row in preview["tuples"]}

    def tie(row):
        payload = json.dumps(["rescue-categorical-tpe", 1, 1701, row["tuple_id"]], separators=(",", ":"))
        return sha256(payload.encode()).hexdigest()

    def conduct():
        prefix, finished = [], []
        for i in range(8):
            remaining = [row for row in preview["tuples"] if row["tuple_id"] not in {x["tuple_id"] for x in finished}]
            ranked = sorted(finished, key=lambda row: (-row["fitness"], indexed[row["tuple_id"]]["ordinal"]))
            good_count = (len(ranked) + 4) // 5
            good, bad = ranked[:good_count], ranked[good_count:]

            def order(row):
                ratio = 1
                for j, value in enumerate(row["values"]):
                    g = sum(indexed[x["tuple_id"]]["values"][j] == value for x in good)
                    b = sum(indexed[x["tuple_id"]]["values"][j] == value for x in bad)
                    ratio *= (g + 1) / (b + 1)
                return (-round(ratio, 12), tie(row)) if i >= 5 else (0, tie(row))

            selected = tuner.tpe_next(preview, finished, chosen_prefix=prefix)
            key = min(remaining, key=order)["tuple_id"]
            assert selected["selection"]["tuple_id"] == key
            assert selected["selection"]["observed_completion_prefix"] == [
                dict(tuple_id=row["tuple_id"], score=row["fitness"]) for row in finished
            ]
            prefix = selected["chosen_prefix"]
            finished.append(dict(tuple_id=key, scope=SCOPE, state="COMPLETED", verified=True,
                                 study_window=DEFAULT_WINDOW, fitness=i % 3))
        return prefix, finished

    prefix, results = conduct()
    assert conduct() == (prefix, results)
    absent = next(key for key in indexed if key not in {x["tuple_id"] for x in results})
    ranking = tuner.rank_trials(preview, [*results, results[0] | {"tuple_id": absent, "fitness": None}])
    assert [r["tuple_id"] for r in ranking["ranking"]] == [
        r["tuple_id"] for r in sorted(results, key=lambda row: (-row["fitness"], indexed[row["tuple_id"]]["ordinal"]))
    ]
    assert ranking["unranked"][0]["reason"] == "VERIFIED_FITNESS_UNDEFINED"
    net = tuner.score_trial(results[0] | {"annual_net_returns": 0.12, "drawdown": 0}, objective="NET_CALMAR",
                            scope=SCOPE, study_window=DEFAULT_WINDOW)
    assert net["score"] == pytest.approx(120000)

@pytest.mark.parametrize("retry_state", ["FAILED", "CANCELLED"])
def test_sc004_execution_reuse_retry_reconcile_and_seal(scenario, retry_state):
    s = scenario
    saved = dict(verified=True, scope=SCOPE, state="COMPLETED", period=STUDY, expression=EXPRESSION,
                 full_settings=settings(decay=2), reference="saved-fitness", fitness=1.8)
    s.seed(alpha(EXPRESSION), settings_evidence=[saved, saved | {"expression": EXPRESSION.strip(), "fitness": 99}])
    # A similar local core produces an advisory AST-dedup warning without an exact match.
    s.save_alpha("nearby", EXPRESSION.replace("+2", "+3"))
    endpoint = "/settings-tuner/studies"
    preview = s.settings_preview(levels=levels(decay=[2, 3, 4]), send_cap=4)
    assert preview["can_confirm"] and preview["warnings"]
    assert (preview["expression"], preview["required_new_sends"], preview["reuse_count"], preview["brain_calls"]) == (
        EXPRESSION, 2, 1, 0,
    )
    study = s.create(endpoint, preview)
    url = endpoint + "/" + study["id"]
    s.post(url + "/run-step", command_body(study["revision"], confirmation_id=uid(), mode="NEXT"),
           status=409, code="CONFIRMATION_REQUIRED")
    confirmation = dict(preview_id=preview["preview_id"], preview_hash=preview["preview_hash"], approved_send_cap=4)
    s.post(url + "/confirm", command_body(study["revision"], acknowledged_warning_ids=[], **confirmation),
           status=409, code="PREFLIGHT_BLOCKED")
    assert s.executor.sends == s.executor.polls == []
    study = s.confirm(url, study, preview)
    expires = NOW + timedelta(minutes=15)
    assert study["confirmation"]["expires_at"] == iso(expires)
    s.state.now = expires - timedelta(microseconds=1)
    _, _, study = s.step(url, study)
    reused, = study["trials"]
    assert (reused["reused"], reused["score"], reused["source"], reused["attempts"]) == (True, 1.8, "saved-fitness", [])
    assert s.executor.sends == [] and study["budget"]["used"] == 0

    s.executor.simulate_result(retry_state)
    body, receipt, study = s.step(url, study)
    assert s.post(url + "/run-step", body, status=200) == receipt
    assert len(s.executor.sends) == 1 and study["budget"]["used"] == 1
    attempted = study["trials"][-1]
    assert attempted["state"] == retry_state
    retry = command_body(study["revision"], trial_id=attempted["trial_id"],
                         confirmation_id=study["confirmation"]["confirmation_id"])
    s.state.now = expires
    s.post(url + "/retry-failed", retry, status=409, code="CONFIRMATION_REQUIRED")
    assert len(s.executor.sends) == 1
    study = s.confirm(url, study, preview)
    s.executor.simulate_result(fitness=2.25)
    s.post(url + "/retry-failed", retry | {"expected_revision": study["revision"],
                                          "confirmation_id": study["confirmation"]["confirmation_id"]}, status=202)
    study = s.get(url)
    terminal = study["trials"][-1]
    assert terminal["state"] == "COMPLETED"
    assert [attempt["state"] for attempt in terminal["attempts"]] == [retry_state, "COMPLETED"]
    assert len({x["attempt_id"] for x in s.executor.sends}) == 2
    s.post(url + "/retry-failed", command_body(study["revision"], trial_id=terminal["trial_id"],
                                              confirmation_id=study["confirmation"]["confirmation_id"]),
           status=409, code="STATE_CONFLICT")

    s.executor.script.append(lambda args: s.executor.result(args, "PENDING", receipt="offline-opaque-receipt"))
    _, _, study = s.step(url, study)
    assert study["status"] == "NEEDS_RECONCILE" and study["budget"]["used"] == 3
    s.post(url + "/run-step", command_body(study["revision"], mode="NEXT",
                                          confirmation_id=study["confirmation"]["confirmation_id"]),
           status=409, code="STATE_CONFLICT")
    s.post(url + "/close", command_body(study["revision"], action="SEAL", reason="Unsettled receipt"),
           status=409, code="STATE_CONFLICT")
    s.executor.poll_script.append(lambda args: s.executor.result(args, "COMPLETED", period=STUDY,
                                                                  outcome={"fitness": 9.9}) | {
        "scope": {"account_id": OTHER, "region": USA},
    })
    _, _, study = s.step(url, study, mode="RECONCILE")
    assert study["status"] == "NEEDS_RECONCILE" and study["budget"]["used"] == 3
    s.executor.poll_script.append(lambda args: s.executor.result(args, "COMPLETED", period=STUDY,
                                                                  outcome={"fitness": 2.0}))
    _, _, study = s.step(url, study, mode="RECONCILE")
    assert len(s.executor.sends) == 3 and len(s.executor.polls) == 2
    assert {x["attempt_id"] for x in s.executor.polls} == {s.executor.sends[-1]["attempt_id"]}
    assert all(x["expression"].encode() == EXPRESSION.encode() and x["scope"] == SCOPE for x in s.executor.sends)
    assert "offline-opaque-receipt" not in json.dumps(study)
    sealed = s.post(url + "/close", command_body(study["revision"], action="SEAL", reason="Completed sweep"), status=200)
    assert sealed["status"] == "SEALED" and sealed["budget"] == {"cap": 4, "used": 3, "remaining": 1}
    assert [row["score"] for row in sealed["ranking"]] == [2.25, 2.0, 1.8]
    assert s.get(url) == sealed


@pytest.mark.parametrize(("change", "reason"), [
    ("session", "BASIS_CHANGED"), ("logout", "AUTH_REQUIRED"), ("region", "AUTH_REQUIRED"),
    ("policy", "BASIS_CHANGED"), ("blacklist", "BASIS_CHANGED"),
])
def test_sc001_worker_revalidates_before_send(scenario, monkeypatch, change, reason):
    s = scenario
    s.seed(alpha("rank(close)"))
    endpoint = "/settings-tuner/studies"
    preview = s.settings_preview(send_cap=1)
    assert preview["can_confirm"] and not preview["warnings"]
    study = s.create(endpoint, preview)
    url = endpoint + "/" + study["id"]
    study = s.confirm(url, study, preview)
    worker = s.service._execution
    work = worker._work

    def after_admission(*args):
        if change == "session":
            s.state.generation = "replacement"
        elif change == "logout":
            s.state.account = None
        elif change == "region":
            s.state.region = EUR
        elif change == "policy":
            s.service.patch_policy(ACCOUNT, USA, request_id=uid(), expected_revision=0,
                                   changes={"settings_send_cap": 0}, reason="Cap changed")
        else:
            s.quarantine("rank(close)", "New quarantine")
        try:
            work(*args)
        finally:
            s.state.account, s.state.region = ACCOUNT, USA

    monkeypatch.setattr(worker, "_work", after_admission)
    _, _, study = s.step(url, study)
    assert study["step"]["reason"] == reason
    assert study["step"]["status"] == "PAUSED" and study["budget"]["used"] == 0
    assert s.executor.sends == []


def test_sc004_fixed_cap_and_rejected_preflight_block_confirmation(scenario):
    s = scenario
    s.seed(alpha("rank(close)"))
    endpoint = "/settings-tuner/studies"
    preview = s.settings_preview(levels=levels(decay=[3, 4]), send_cap=1)
    assert not preview["can_confirm"]
    assert "FIXED_SWEEP_EXCEEDS_SEND_CAP" in preview["blockers"]
    row = s.create(endpoint, preview)
    s.post(f"{endpoint}/{row['id']}/confirm", command_body(row["revision"], preview_id=preview["preview_id"],
           preview_hash=preview["preview_hash"], approved_send_cap=1, acknowledged_warning_ids=[]),
           status=409, code="BUDGET_EXHAUSTED")
    s.seed(alpha("close-close"))
    rejected = s.settings_preview(send_cap=1)
    assert rejected["tuples"][0]["preflight"]["status"] == "REJECT"
    assert not rejected["can_confirm"] and s.executor.sends == []


def reasons_for(parameters, size=15):
    return {row["id"]: "ế🧪" * (size // 2) + "ệ" * (size % 2) + "\n\u3000 " for row in parameters}


def test_sc005_unicode_occurrences_rationales_and_exact_variants():
    expression = "/* Việt 🧪 */ a=ts_mean(close,5); trade_when(close>1,a+ts_mean(open,5)+ts_mean(volume,1260),-1)"
    base = settings(decay=0, truncation=0)
    domains = {"neutralization": {"verified": True, "levels": ["INDUSTRY", "MARKET", "NONE"]}}
    parameters = robustness.extract_parameters(expression, base, domains=domains)
    literals = [p for p in parameters if p["token_start"] is not None]
    assert [(p["role"], expression[p["token_start"]:p["token_end"]]) for p in literals] == [
        ("window", "5"), ("threshold", "1"), ("window", "5"), ("window", "1260"),
    ]
    assert len({p["id"] for p in literals}) == 4
    assert literals[0]["token_start"] == expression.index(",5") + 1
    for structural in ("if_else(close>1,open,0)", "if_else(close>1,open,1)", "if_else(close>1,open,-1)"):
        assert [p["role"] for p in robustness.extract_parameters(structural, base) if p["token_start"] is not None] == [
            "threshold",
        ]
    assert not robustness.validate_rationales(parameters, reasons_for(parameters, 14))["valid"]
    reasons = reasons_for(parameters)
    assert robustness.validate_rationales(parameters, reasons)["valid"]
    preview = robustness.generate_variants(expression, base, scope=SCOPE, domains=domains, rationales=reasons)
    assert preview["can_confirm"]
    runnable = [row for row in preview["variants"] if row["variant_id"]]
    by_kind = {row["kind"]: row for row in runnable if row["kind"] != "NEIGHBOUR"}
    assert by_kind["LAG1"]["expression"] == expression.replace("trade_when", "ts_delay((trade_when", 1) + "), 1)"
    assert by_kind["FLIP"]["expression"] == expression.replace("trade_when", "-(trade_when", 1) + ")"
    assert by_kind["GATE_INVERSION"]["expression"] == expression.replace("close>1", "!(close>1)")
    assert by_kind["FILTER_REMOVAL"]["expression"] == expression.replace("close>1", "1")
    market = by_kind["OTHER_NEUTRALIZATION"]
    assert market["settings"]["neutralization"] == "MARKET" and len(market["obligation_ids"]) == 2
    assert len({row["variant_id"] for row in runnable}) == len(runnable)
    assert any("NONE_REQUIRES_OPT_IN" in row["reasons"] for row in preview["variants"])
    for row in runnable:
        if row["kind"] != "NEIGHBOUR" or row["changes"][0]["token_start"] is None:
            continue
        change, = row["changes"]
        begin, end = change["token_start"], change["token_end"]
        assert row["expression"] == expression[:begin] + str(change["after"]) + expression[end:]
    for role, values in {"window": [(5, {10}), (10, {5, 22}), (11, {10, 22}), (1260, {1008})],
                         "decay": [(0, {1}), (4, {3, 5}), (30, {20})]}.items():
        for start, expected in values:
            text = f"ts_mean(close,{start})" if role == "window" else "rank(close)"
            preview = robustness.generate_variants(text, settings(decay=start), scope=SCOPE, domains=domains)
            key = next(p["id"] for p in preview["parameters"] if p["role"] == role)
            actual = {o["change"]["after"] for o in preview["obligations"] if o["parameter_id"] == key and o["variant_id"]}
            assert actual == expected

def audit_candidate(s):
    expression = "(close>1)*open"
    catalog = s.seed(alpha(expression, settings=settings(decay=0)))
    catalog["robustness_domains"] = {
        "decay": dict(verified=True, levels=[0, 1]),
        "truncation": dict(verified=True, levels=[0.08]),
        "neutralization": dict(verified=True, levels=["INDUSTRY", "MARKET"]),
        "maxTrade": dict(verified=True, levels=["OFF"]),
    }
    return expression


def audit_draft(s):
    expression = audit_candidate(s)
    parameters = s.robustness_preview()["parameters"]
    rationales = reasons_for(parameters)
    preview = s.robustness_preview(rationales=rationales, send_cap=10)
    endpoint = "/robustness/audits"
    body = command_body(preview_id=preview["preview_id"], preview_hash=preview["preview_hash"],
                        rationales=reasons_for(parameters, 14))
    failure = s.post(endpoint, body, status=400, code="RATIONALE_REQUIRED")
    assert set(failure["error"]["details"]["parameter_ids"]) == rationales.keys()
    assert s.get(endpoint)["items"] == []
    assert preview["fingerprint"] == robustness.fingerprint(expression, settings(decay=0), scope=SCOPE)
    row = s.create(endpoint, preview, rationales=rationales)
    return preview, row, endpoint + "/" + row["id"]


def placebo_pnl(kind):
    ratio = {"BASELINE": 1, "NEIGHBOUR": 0.9, "GATE_INVERSION": 0.9, "FILTER_REMOVAL": 0.55,
             "OTHER_NEUTRALIZATION": 0.9, "LAG1": 0.75, "FLIP": -0.5}[kind]
    return pnl(CALENDAR, [4 * ratio + (-1)**i for i in range(len(CALENDAR) - 1)])


def test_sc005_sc006_audit_batch_cancel_retry_pass_and_exact_ttl(scenario):
    s = scenario
    preview, row, url = audit_draft(s)
    live = {v["variant_id"]: v for v in preview["variants"] if v["state"] == "PENDING"}
    assert preview["batch_limit"] == 8 and len(live) == preview["required_new_sends"] == 9
    assert preview["can_confirm"]
    row = s.confirm(url, row, preview)
    keys = list(live)
    canceled = keys[3]
    for key in keys[:8]:
        if key == canceled:
            s.executor.simulate_result("CANCELLED")
        else:
            s.executor.simulate_result(pnl=placebo_pnl(live[key]["kind"]))
    first_body, first, row = s.step(url, row)
    assert first["planned_item_ids"] == keys[:8]
    assert s.post(url + "/run-step", first_body, status=200) == first
    before = {v["variant_id"]: v for v in row["variants"] if v["state"] == "COMPLETED"}
    assert len(before) == 7 and row["progress"]["CANCELLED"] == 1
    assert row["verdict"] is None
    assert any(rule["status"] == "INCOMPLETE" for rule in row["rules"])
    s.executor.simulate_result(pnl=placebo_pnl(live[keys[-1]]["kind"]))
    _, second, row = s.step(url, row)
    assert second["planned_item_ids"] == keys[-1:]
    s.executor.simulate_result(pnl=placebo_pnl(live[canceled]["kind"]))
    _, retry, row = s.step(url, row, mode="RETRY", variant_ids=[canceled])
    assert retry["planned_item_ids"] == [canceled]
    assert [send["item_id"] for send in s.executor.sends] == [*keys, canceled]
    found = {v["variant_id"]: v for v in row["variants"] if v["state"] == "COMPLETED"}
    assert {k: found[k] for k in before} == before
    assert [x["state"] for x in found[canceled]["attempts"]] == ["CANCELLED", "COMPLETED"]
    assert row["budget"] == {"cap": 10, "used": 10, "remaining": 0}

    sealed = s.post(url + "/close", command_body(row["revision"], reason="Audit all verified outcomes"), status=200)
    assert (sealed["status"], sealed["verdict"], sealed["valid_for_handoff"]) == ("SEALED", "PASS", True)
    assert sealed["expires_at"] == iso(NOW + timedelta(days=30))
    assert {rule["status"] for rule in sealed["rules"]} <= {"PASS", "NOT_APPLICABLE"}
    handoff = command_body(1, candidate_ref=ALPHA, audit_id=sealed["id"], purpose="STAGING_REVIEW")
    s.state.now = NOW + timedelta(days=30) - timedelta(microseconds=1)
    assert s.get(url)["valid_for_handoff"]
    staged = s.post("/handoffs", handoff)
    assert staged["status"] == "ELIGIBLE" and staged["alpha_id"] == ALPHA["id"]
    assert staged["evidence"]["fingerprint"] == sealed["fingerprint"]
    library = s.library[ACCOUNT, USA]
    original = library["alphas"][0]
    for changed in [original | {"expression": " " + original["expression"]},
                    original | {"settings": original["settings"] | {"decay": 1}}]:
        library["alphas"] = [changed]  # Same Alpha ID, different verified candidate fingerprint.
        s.post("/handoffs", handoff | {"request_id": uid()}, status=409, code="STATE_CONFLICT")
        assert s.get(url)["fingerprint"] == sealed["fingerprint"]
    library["alphas"] = [original]
    for now in [NOW + timedelta(days=30), NOW + timedelta(days=30, microseconds=1)]:
        s.state.now = now
        expired = s.get(url)
        assert expired["verdict"] == "PASS" and expired["valid_for_handoff"] is False
        s.post("/handoffs", handoff | {"request_id": uid()}, status=409, code="STATE_CONFLICT")


def test_sc005_fingerprint_bound_reuse_and_blocked_obligations(scenario):
    s = scenario
    expression = audit_candidate(s)
    base = settings(decay=0)
    domains = s.catalog[ACCOUNT, USA]["robustness_domains"]
    plan = robustness.generate_variants(expression, base, scope=SCOPE, domains=domains, holdout_period=HOLDOUT)
    item = next(row for row in plan["variants"] if row["kind"] == "LAG1")
    evidence = {item["variant_id"]: dict(verified=True, state="COMPLETED", fingerprint=plan["fingerprint"],
                                        period=HOLDOUT, variant_id=item["variant_id"], reference="verified-lag")}
    for changes in ({}, {"expression": expression + " "}, {"base_settings": settings(decay=1)}):
        fresh = robustness.generate_variants(**(dict(expression=expression, base_settings=base) | changes),
                                             scope=SCOPE, domains=domains, evidence=evidence,
                                             holdout_period=HOLDOUT)
        assert fresh["reuse_count"] == (0 if changes else 1)
    s.quarantine(item["expression"], "Block the mandatory lag placebo")
    params = s.robustness_preview()["parameters"]
    preview = s.robustness_preview(rationales=reasons_for(params))
    lag, = [v for v in preview["variants"] if v["kind"] == "LAG1"]
    assert lag["state"] == "BLOCKED" and lag["preflight"]["status"] == "QUARANTINED"
    assert next(o for o in preview["obligations"] if o["kind"] == "LAG1")["state"] == "BLOCKED"
    row = s.create("/robustness/audits", preview, rationales=reasons_for(params))
    sealed = s.post(f"/robustness/audits/{row['id']}/close", command_body(row["revision"], reason="Verified gap"),
                    status=200)
    assert sealed["verdict"] == "INCOMPLETE" and sealed["expires_at"] is None
    assert next(rule for rule in sealed["rules"] if rule["code"] == "LAG1")["status"] == "INCOMPLETE"
    assert s.executor.sends == []


RULES = [
    ("NEIGHBOUR_SPIKE", 0.15, "<="), ("MEDIUM_SHARPE_RATIO", 0.85, ">="),
    ("GATE_INVERSION", 0.30, ">="), ("FILTER_REMOVAL", 0.50, "<="),
    ("FLIP", 0.70, "<="), ("LAG1", 0.60, ">="), ("OTHER_NEUTRALIZATION", 0.60, ">="),
    ("DROP_YEAR", 0.70, ">="), ("HALF_SAMPLE", 0.40, ">="), ("BOOTSTRAP", 0.10, "<="),
]


def judgment_evidence():
    expression = "(close>1)*open"
    domain = {"neutralization": {"verified": True, "levels": ["INDUSTRY", "MARKET"]}}
    # Two complete synthetic exchange years of 125 intervals each.
    calendar = ["2023-12-29", *dates(125, date(2024, 1, 1)), *dates(125, date(2025, 1, 1)), "2026-01-01"]
    window = (calendar[0], calendar[-2])
    manifest = robustness.generate_variants(expression, settings(), scope=SCOPE, domains=domain,
                                            holdout_period=window, baseline_required=True)
    outcomes = {}
    tags = {}
    for i, item in enumerate(v for v in manifest["variants"] if v["variant_id"]):
        kind = item["kind"]
        key = item["variant_id"]
        tag = 10 * (i + 1)
        values = [tag + (-1)**j for j in range(250)]
        tags[key] = values[0]
        outcomes[key] = dict(verified=True, fingerprint=manifest["fingerprint"], variant_id=key, period=window,
                             state="COMPLETED", pnl=pnl(calendar[:-1], values), prod_corr_verified=True,
                             prod_corr=0.60 if kind == "BASELINE" else 0.69)
    return calendar, manifest, outcomes, tags


@pytest.mark.parametrize(("code", "limit", "op"), RULES)
@pytest.mark.parametrize("side", [-1, 0, 1])
def test_sc006_every_d4_comparator_at_and_either_side(monkeypatch, code, limit, op, side):
    calendar, manifest, outcomes, tags = judgment_evidence()
    observed = round(limit + side * 0.001, 6)
    by_tag = {}
    for item in manifest["variants"]:
        if not item["variant_id"]:
            continue
        kind = item["kind"]
        value = {"BASELINE": 1.0, "NEIGHBOUR": 1.0, "GATE_INVERSION": 0.5, "FILTER_REMOVAL": 1.0,
                 "OTHER_NEUTRALIZATION": 1.0, "LAG1": 1.0, "FLIP": 0.0}[kind]
        if code == kind:
            value = round(1 - observed, 6) if code in {"GATE_INVERSION", "FILTER_REMOVAL"} else observed
        if kind == "NEIGHBOUR" and code in {"NEIGHBOUR_SPIKE", "MEDIUM_SHARPE_RATIO"}:
            value = round(1 - observed, 6) if code == "NEIGHBOUR_SPIKE" else observed
        by_tag[tags[item["variant_id"]]] = value

    # Isolate the D4 decision boundaries from floating-point Sharpe estimation.
    # Full PnL and the real seeded sampling calculation are exercised separately.
    def controlled_sharpe(values):
        if len(values) == 125:
            return observed if code in {"DROP_YEAR", "HALF_SAMPLE"} else 1.0
        return by_tag[values[0]]

    monkeypatch.setattr(robustness, "daily_sharpe", controlled_sharpe)
    monkeypatch.setattr(robustness, "_bootstrap", lambda *_: (observed if code == "BOOTSTRAP" else 0.0, {}, None))
    result = robustness.judge(manifest, None, outcomes, calendar_dates=calendar, complete_years=[2024, 2025])
    matched = [rule for rule in result["rules"] if rule["code"] == code and rule["status"] != "NOT_APPLICABLE"]
    assert matched
    for rule in matched:
        # The neutralization alternative also contributes a neighbour. Exercise
        # spike/median with the directly targeted decay, truncation and literal rows.
        if code in {"NEIGHBOUR_SPIKE", "MEDIUM_SHARPE_RATIO"} and rule["parameter_id"] == "setting:neutralization":
            continue
        assert (rule["comparator"], rule["threshold"], rule["observed"]) == (op, limit, pytest.approx(observed))
        assert rule["status"] == ("FAIL" if (side > 0 if op == "<=" else side < 0) else "PASS")
    assert result["brain_calls"] == 0


@pytest.mark.parametrize(("enabled", "base", "neighbour", "expected"), [
    (False, None, None, "NOT_APPLICABLE"), (True, None, 0.69, "INCOMPLETE"),
    (True, 0.599999, 0.70, "NOT_APPLICABLE"), (True, 0.60, 0.699999, "PASS"),
    (True, 0.60, 0.70, "FAIL"), (True, 0.699999, 0.700001, "FAIL"),
    (True, 0.70, 0.70, "NOT_APPLICABLE"), (True, 0.60, None, "INCOMPLETE"),
])
def test_sc006_production_neighbour_band(enabled, base, neighbour, expected):
    calendar, manifest, outcomes, _ = judgment_evidence()
    for item in manifest["variants"]:
        if item["variant_id"]:
            row = outcomes[item["variant_id"]]
            row["prod_corr"] = base if item["kind"] == "BASELINE" else neighbour
    result = robustness.judge(manifest, None, outcomes, calendar_dates=calendar, complete_years=[2024, 2025],
                              draws=1, production_neighbours=enabled)
    rules = [r for r in result["rules"] if r["code"] == "PRODUCTION_NEIGHBOUR"]
    assert rules and {row["status"] for row in rules} == {expected}


def test_sc006_bootstrap_seed_oracle_with_missing_and_flat_evidence():
    seed, draws = 1998, 100
    sample = [((i * 17) % 19 - 9) / 4 + 0.08 for i in range(250)]
    days = dates(len(sample) + 1)
    increments = dict(zip(zip(days, days[1:]), sample, strict=True))
    rng = Random(seed)
    populations = [sample[i:i + 20] for i in range(len(sample) - 19)]
    expected = 0
    for _ in range(draws):
        selection = [populations[rng.randrange(len(populations))] for _ in range(13)]
        expected += sharpe([value for block in selection for value in block][:250]) < 1
    result = robustness._bootstrap(increments, seed, draws)
    assert result == robustness._bootstrap(increments, seed, draws)
    assert result[0] == expected / draws and result[1]["draws_evaluated"] == draws
    assert result[1]["contiguous_blocks"] == 231
    assert robustness._bootstrap(dict.fromkeys(increments, 1), seed, draws)[2] == "BOOTSTRAP_DRAW_SHARPE_UNDEFINED"
    assert robustness._bootstrap(dict(list(increments.items())[:-1]), seed, draws)[2] == "INSUFFICIENT_BOOTSTRAP_COVERAGE"


def test_sc006_incomplete_dominates_known_failure_and_checks_coverage():
    calendar, manifest, outcomes, _ = judgment_evidence()
    result = robustness.judge(manifest, None, outcomes, calendar_dates=calendar, complete_years=[2024, 2025], draws=1)
    assert result["verdict"] == "FAIL"
    lag = next(v["variant_id"] for v in manifest["variants"] if v["kind"] == "LAG1")
    complete = next(rule for rule in result["rules"] if rule["code"] == "LAG1")
    assert complete["coverage"]["matched_intervals"] == 250
    outcomes[lag]["pnl"]["records"].pop(0)
    missing = robustness.judge(manifest, None, outcomes, calendar_dates=calendar, complete_years=[2024, 2025], draws=1)
    assert missing["verdict"] == "INCOMPLETE"
    assert any(rule["status"] == "FAIL" for rule in missing["rules"])
    rule = next(r for r in missing["rules"] if r["code"] == "LAG1")
    assert rule["status"] == "INCOMPLETE" and rule["coverage"]["matched_intervals"] == 249
    assert all(r["coverage"]["subset_intervals"] == 125 for r in result["rules"] if r["code"] == "HALF_SAMPLE")
    assert len([r for r in result["rules"] if r["code"] == "DROP_YEAR"]) == 2
    baseline = next(v["variant_id"] for v in manifest["variants"] if v["kind"] == "BASELINE")
    for data, expected in [
        (pnl(calendar[:-1], [-2 + (-1)**i for i in range(250)]), "BASELINE_SHARPE_NOT_POSITIVE"),
        (outcomes[lag]["pnl"], "HOLDOUT_ENDPOINTS_UNVERIFIED"),
    ]:
        changed = outcomes | {baseline: outcomes[baseline] | {"pnl": data}}
        judgment = robustness.judge(manifest, None, changed, calendar_dates=calendar, draws=1)
        assert judgment["verdict"] == "INCOMPLETE"
        assert judgment["rules"][0]["reason"] == expected
    unresolved = robustness.generate_variants("unknown_operator(close)", settings(), holdout_period=manifest["holdout_period"])
    assert unresolved["gate_status"] == "UNKNOWN"
    judgment = robustness.judge(unresolved, None, {}, calendar_dates=calendar, draws=1)
    assert judgment["verdict"] == "INCOMPLETE"
    assert all(r["status"] == "INCOMPLETE" for r in judgment["rules"] if r["code"] in {"GATE_INVERSION", "FILTER_REMOVAL"})
