import csv
import io
import json
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from itertools import product
from pathlib import Path
from shutil import copyfile
from statistics import correlation
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
import requests
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.db import models
from app.modules import submission_hub as routes
from app.submission_hub import genius, power_pool, staging
from app.submission_hub.service import (
    AceSubmissionHubGateway, FixtureSubmissionHubGateway, SubmissionHubError,
    SubmissionHubService, canonical_sha256,
)


API = "/api/submission-hub"
ACCT1, ACCT2, ACTOR = "acct1", "acct2", "fixture-actor"
NOW = datetime(2026, 1, 8, 12, tzinfo=timezone.utc)
DATES = [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(8)]
QUARTER = "2026-01-01"
REVISION_023, REVISION_024 = "023_osmosis_allocator", "024_submission_genius"
CORRELATIONS = ("SELF_CORRELATION", "PROD_CORRELATION", "POWER_POOL_CORRELATION")
PYRAMIDS = (
    "pv", "risk", "earnings", "other", "option", "model", "fundamental", "institutions",
    "analyst", "shortinterest", "insiders", "socialmedia", "news", "sentiment", "macro",
    "imbalance", "broker",
)


@pytest.fixture(autouse=True)
def forbid_live_access(monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("Spec 024 attempted a real gateway or HTTP transport")

    monkeypatch.setattr(AceSubmissionHubGateway, "__init__", forbidden)
    monkeypatch.setattr(requests.Session, "request", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)


def alembic_config():
    repo = Path(__file__).resolve().parents[2]
    config = Config(str(repo / "alembic.ini"))
    config.set_main_option("script_location", str(repo / "migrations"))
    config.set_main_option("path_separator", "os")
    return config


@pytest.fixture(scope="module")
def migrated_db(tmp_path_factory):
    folder = tmp_path_factory.mktemp("submission-hub-024-template")
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("ACE_DATA_DIR", str(folder))
        get_settings.cache_clear()
        try:
            command.upgrade(alembic_config(), REVISION_024)
            db_path = get_settings().db_path
            eng = create_engine(f"sqlite:///{db_path}", poolclass=NullPool)
            models.Base.metadata.create_all(eng, checkfirst=True)
            eng.dispose()
            return db_path
        finally:
            get_settings.cache_clear()


class Scenario:
    def __init__(self, client, gateway, engine, clock):
        self.client = client
        self.gateway = gateway
        self.engine = engine
        self.clock = clock
        self.restart()

    def restart(self):
        self.engine.dispose()
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.service = SubmissionHubService(
            self.sessions, gateway=self.gateway, clock=lambda: self.clock.now, cursor_key=b"offline-024",
        )

    @property
    def account(self):
        return self.gateway.account_id

    @property
    def posts(self):
        return [call[1:] for call in self.gateway.calls if call[0] == "submit_alpha"]

    def request(self, method, path, *, status=200, code=None, **kwargs):
        response = self.client.request(method, API + path, **kwargs)
        assert response.headers["Cache-Control"] == "no-store"
        assert response.status_code == status, response.text
        if code is not None:
            assert response.json()["error"]["code"] == code, response.text
        return response

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs).json()

    def post(self, path, body=None, **kwargs):
        return self.request("POST", path, json=body, **kwargs).json()

    def capture(self, region="USA"):
        return self.post("/os-pool/capture", {"region": region}, status=201)

    def classify(self, alpha_id, *, region="USA", snapshot_id=None, **evidence):
        self.gateway.alpha_details[self.account, alpha_id] = alpha_payload(region=region, **evidence)
        return self.post("/classifications/classify", {"alpha_id": alpha_id, "snapshot_id": snapshot_id}, status=201)

    def stage(self, classification, track="REGULAR", **evidence):
        return self.service.add_staging_item(
            self.account, classification_id=classification["id"], track=track, actor_id=ACTOR, **evidence,
        )

    def preview(self, *alpha_ids, cap=None, region="USA"):
        return self.service.create_review_preview(
            self.account, region=region, selected_alpha_ids=alpha_ids, daily_submit_cap=cap,
            quota_snapshot=self.gateway.quotas[self.account, region], actor_id=ACTOR,
        )

    def confirm(self, batch, confirmation_id="confirm-024", **kwargs):
        return self.request("POST", f"/review/{batch['id']}/confirm", json={
            "pool_hash": batch["pool_hash"], "batch_hash": batch["batch_hash"], "confirmation_id": confirmation_id,
        }, **kwargs)


class ReviewGateway(FixtureSubmissionHubGateway):
    def submit_alpha(self, account_id, region, alpha_id, track, payload):
        assert payload == {}
        result = super().submit_alpha(account_id, region, alpha_id, track, payload)
        if 200 <= result["http_status"] < 300:
            bucket = self.quotas[account_id, region]["buckets"]["daily"]
            bucket["remaining"] -= 1
            bucket["reflected_alpha_ids"].append(alpha_id)
            self.submissions[account_id, region, alpha_id] = self.proof(account_id, region, alpha_id, track)
        return result

    @staticmethod
    def proof(account_id, region, alpha_id, track, *, submitted=True):
        return os_alpha(alpha_id, account_id, region, track=track) | {
            "stage": "OS" if submitted else "IS", "submitted": submitted, "definitive": True,
            **({"platform_receipt_id": f"receipt-{alpha_id}"} if submitted else {}),
        }


@pytest.fixture
def scenario(tmp_path, migrated_db, monkeypatch):
    from app.brain import engine as brain
    from app.main import app

    monkeypatch.setenv("ACE_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    database = tmp_path / migrated_db.name
    copyfile(migrated_db, database)
    engine = create_engine(f"sqlite:///{database}", poolclass=NullPool)
    clock = SimpleNamespace(now=NOW)
    gateway = ReviewGateway(ACCT1, ACTOR, clock=lambda: clock.now)
    monkeypatch.setattr(brain, "ui_session_status", lambda: {"ok": True})
    try:
        # TestClient drives the actual routes and middleware without starting background services.
        with closing(TestClient(app, base_url="http://127.0.0.1", follow_redirects=False)) as client:
            fixture = Scenario(client, gateway, engine, clock)
            monkeypatch.setitem(app.dependency_overrides, routes.get_submission_hub_service, lambda: fixture.service)
            yield fixture
    finally:
        engine.dispose()
        get_settings.cache_clear()


def expect_error(code, function, *args, status=None, **kwargs):
    with pytest.raises(SubmissionHubError) as error:
        function(*args, **kwargs)
    assert error.value.code == code, error.value.details
    if status is not None:
        assert error.value.status_code == status
    return error.value


def os_alpha(alpha_id, account=ACCT1, region="USA", *, track="REGULAR", pyramid="pv"):
    return {"id": alpha_id, "account_id": account, "region": region, "stage": "OS",
            "verified_track": track, "pyramid": pyramid}


def cumulative(values, *, calendar=True):
    days = DATES[:len(values)]
    return {"cumulative": [[day, value] for day, value in zip(days, values) if value is not None],
            **({"verified_trading_dates": days} if calendar else {})}


def alpha_payload(*, region="USA", pp=True, atom=True, regular=True, check_states=None, **evidence):
    states = check_states or {}
    checks = [
        {"name": name, "result": states.get(name, "PASS"), "value": 0.1}
        for name in CORRELATIONS if name not in states or states[name] is not None
    ]
    checks.append({"name": "LOW_SHARPE", "result": "PASS" if regular else "WARNING"})
    return {
        "settings": {"region": region, "delay": 1}, "stage": "IS", "expression": "rank(close)",
        "field_datasets": {"close": "prices"}, "sharpe": 2.5,
        "pp_themes_matched": ["fixture-theme"] if pp else [], "native_checks": checks,
        "atom_candidate": atom, "description": "ý" * 100, **evidence,
    }


def test_sc001_os_snapshot_account_region_isolation_and_no_library_rows(scenario):
    s, snapshots = scenario, {}
    for index, (account, region) in enumerate(product((ACCT1, ACCT2), ("USA", "EUR"))):
        s.gateway.account_id = account
        unique = f"{account}-{region}"
        other = ACCT2 if account == ACCT1 else ACCT1
        other_region = "EUR" if region == "USA" else "USA"
        s.gateway.os_alphas[account, region] = [
            os_alpha("shared", account, region), os_alpha(unique, account, region),
            os_alpha("foreign", other, region), os_alpha("other-region", account, other_region),
        ]
        for alpha_id in ("shared", unique):
            s.gateway.pnl[account, alpha_id] = cumulative([0, index + 1, 10]) | {"region": region}
        snapshot = snapshots[account, region] = s.capture(region)
        assert snapshot["status"] == "COMPLETE"
        assert snapshot["coverage_json"]["foreign_account_skipped"] == 1
        assert snapshot["coverage_json"]["wrong_region_skipped"] == 1
        assert {row["alpha_id"] for row in snapshot["alphas_json"]} == {"shared", unique}
        assert snapshot["pnl_json"]["shared"]["records"][1] == [DATES[1], index + 1]

    reads = list(s.gateway.calls)
    s.restart()
    for (account, region), snapshot in snapshots.items():
        s.gateway.account_id = account
        listed, = s.get("/os-pool/snapshots", params={"region": region})["items"]
        assert listed["id"] == snapshot["id"]
        assert s.get(f"/os-pool/snapshots/{listed['id']}") == snapshot
        other = ACCT2 if account == ACCT1 else ACCT1
        s.get(f"/os-pool/snapshots/{snapshots[other, region]['id']}", status=404, code="NOT_FOUND")
        other_region = "EUR" if region == "USA" else "USA"
        expect_error("NOT_FOUND", s.service.compute_local_corr, account, other_region, "shared", listed["id"])
    assert s.gateway.calls == reads
    with s.sessions() as db:
        assert db.scalar(select(func.count()).select_from(models.SubmissionOsPoolSnapshot)) == 4
        for model in (models.SimResult, models.AlphaObservation):
            assert db.scalar(select(func.count()).select_from(model)) == 0


def test_sc001_partial_capture_import_hash_and_ttl(scenario):
    s = scenario
    s.gateway.os_alphas[ACCT1, "USA"] = {
        "results": [os_alpha("usable"), os_alpha("no-pnl"), os_alpha("no-calendar")],
        "complete": False, "count": 4, "pages_fetched": 1,
    }
    s.gateway.pnl[ACCT1, "usable"] = cumulative([0, 1, 4])
    s.gateway.pnl[ACCT1, "no-calendar"] = cumulative([0, 1, 4], calendar=False)
    captured = s.capture()
    assert captured["status"] == "PARTIAL"
    assert set(captured["coverage_json"]["reasons"]) == {
        "PAGINATION_INCOMPLETE", "PNL_MISSING", "TRADING_CALENDAR_MISSING",
    }
    assert not captured["coverage_json"]["pagination_complete"]
    for alpha_id in ("no-pnl", "no-calendar"):
        assert captured["pnl_json"][alpha_id]["status"] == "MISSING"
    assert s.get(f"/os-pool/snapshots/{captured['id']}") == captured

    # Import new source evidence at a different wall-clock time, then replay its hash.
    source_time = NOW - timedelta(hours=6)
    source = {key: captured[key] for key in (
        "schema_version", "kind", "account_id", "region", "ttl_hours", "status", "alphas_json", "pnl_json",
        "coverage_json",
    )} | {"as_of": source_time.isoformat(timespec="microseconds").replace("+00:00", "Z")}
    payload = {"snapshot": source, "snapshot_hash": canonical_sha256(source)}
    calls = list(s.gateway.calls)
    imported = s.post("/os-pool/import", payload, status=201)
    assert imported["source"] == "IMPORT"
    assert datetime.fromisoformat(imported["as_of"]) == source_time
    assert datetime.fromisoformat(imported["created_at"]) == NOW
    assert imported["ttl_hours"] == 24 and not imported["expired"]
    assert s.post("/os-pool/import", payload) == imported
    s.post("/os-pool/import", payload | {"snapshot_hash": "0" * 64}, status=409, code="HASH_MISMATCH")
    raw = json.dumps(payload).replace('"ttl_hours": 24', '"ttl_hours": 999, "ttl_hours": 24')
    s.request("POST", "/os-pool/import", content=raw, headers={"Content-Type": "application/json"},
              status=400, code="INVALID_INPUT")
    assert len(s.get("/os-pool/snapshots")["items"]) == 2
    assert s.gateway.calls == calls
    expiry = source_time + timedelta(hours=24)
    assert datetime.fromisoformat(imported["expires_at"]) == expiry
    for clock_time, expired in ((expiry - timedelta(microseconds=1), False), (expiry, True)):
        s.clock.now = clock_time
        assert s.get(f"/os-pool/snapshots/{imported['id']}")["expired"] is expired


def test_sc002_correlates_daily_increments_with_verified_calendar(scenario):
    s = scenario
    s.gateway.os_alphas[ACCT1, "USA"] = [
        os_alpha("candidate"), os_alpha("regular"), os_alpha("power", track="POWER_POOL"),
    ]
    s.gateway.pnl.update({
        (ACCT1, "candidate"): cumulative([0, 1, 4, None, 8, 12, 10, 15]),
        (ACCT1, "regular"): cumulative([3, 5, 9, None, 20, 25, 22, 28]),
        (ACCT1, "power"): cumulative([100, 103, 104, None, 200, 201, 205, 206]),
    })
    snapshot = s.capture()
    assert snapshot["status"] == "PARTIAL"
    assert snapshot["pnl_json"]["power"]["missing_dates"] == [DATES[3]]
    calls = list(s.gateway.calls)
    result = s.post("/os-pool/local-corr", {"snapshot_id": snapshot["id"], "alpha_id": "candidate"})
    expected = {"self_corr": ("regular", [2, 4, 5, -3, 6], 2), "pp_corr": ("power", [3, 1, 1, 4, 1], 1)}
    assert result["source"] == "local_os_pnl" and result["brain_corr_slots_used"] == 0
    raw = s.service.compute_local_corr(ACCT1, "USA", "candidate", snapshot["id"])
    assert raw["brain_corr_calls"] == 0
    for key, (comparator, increments, count) in expected.items():
        entry = result[key]
        signed = correlation([1, 3, 4, -2, 5], increments)
        assert entry["value"] == pytest.approx(abs(signed), abs=1e-6)
        assert raw[f"local_{key}"]["signed_value"] == pytest.approx(signed, abs=1e-6)
        assert (entry["status"], entry["comparator_alpha_id"], entry["matched_increments"]) == ("OK", comparator, 5)
        assert entry["window"] == [DATES[0], DATES[-1]]
        assert entry["evaluated_pairs"] == entry["required_pairs"] == count

    flat = s.service.compute_local_corr(ACCT1, "USA", cumulative([5] * 8), snapshot["id"])
    absent = s.post("/os-pool/local-corr", {"snapshot_id": snapshot["id"], "alpha_id": "missing"})
    for key in expected:
        assert flat[key]["status"] == "UNKNOWN" and flat[key]["value"] is None
        assert absent[key]["status"] == "MISSING" and absent[key]["value"] is None
    assert s.gateway.calls == calls and not s.posts


@pytest.mark.parametrize(("expression", "operators", "fields", "eligible"), [
    ("rank(rank(rank(rank(rank(a+b+c)))))", 7, 3, True),
    ("-rank(rank(rank(rank(rank(a+b+c)))))", 8, 3, True),
    ("+rank(rank(rank(rank(rank(a+b+c)))))", 7, 3, True),
    ("-rank(rank(rank(rank(rank(rank(a+b+c))))))", 9, 3, False),
    ("a+b+c+d", 3, 4, False),
])
def test_sc003_fastexpr_operator_and_field_budget(expression, operators, fields, eligible):
    budget = power_pool.compute_expression_budget(expression)
    assert (budget["operators_pp"], budget["n_fields"], budget["pp_budget_ok"]) == (operators, fields, eligible)


def test_sc003_backfill_exemptions_and_brain_count_provenance(scenario):
    s = scenario
    groups = ("country", "industry", "subindustry", "currency", "market", "sector", "exchange")
    expression = "ts_backfill(group_backfill(a, industry, 5), 5) + group_rank(b+c, densify(" + ",".join(groups) + "))"
    for alpha_id, count, source in (("local", None, "LOCAL"), ("gross", 10, "BRAIN_GROSS"), ("net", 8, "BRAIN_PP_NET")):
        result = s.classify(alpha_id, expression=expression, platform_operator_count=count, operator_count_source=source)
        assert result["operator_count_source"] == source
        assert result["expression_budget_json"]["local_gross"] == 6
        assert result["operators_pp"] == (4 if count is None else 8)
        assert result["free_operators_json"] == {"ts_backfill": 1, "group_backfill": 1}
        assert result["excluded_grouping_fields_json"] == sorted(groups)
        assert result["fields_json"] == ["a", "b", "c"]
        assert result["n_fields"] == 3 and result["track_results"]["POWER_POOL"]["eligible"]
    python = s.classify("python", language="PYTHON")
    assert "PYTHON_INELIGIBLE_FOR_POWER_POOL" in python["pp_blockers"]
    assert not python["track_results"]["POWER_POOL"]["eligible"]


@pytest.mark.parametrize(("pp", "atom", "regular", "label"), [
    (True, True, True, "PP+ATOM+REGULAR"), (True, False, True, "PP+REGULAR"),
    (True, True, False, "PP+ATOM"), (True, False, False, "PURE_PP"),
    (False, True, True, "ATOM+REGULAR"), (False, True, False, "ATOM"),
    (False, False, True, "REGULAR"), (False, False, False, "NONE"),
])
def test_sc003_combined_labels_atom_estimate_and_warning(scenario, pp, atom, regular, label):
    result = scenario.classify(
        "label", pp=pp, regular=regular, expression="rank(close+volume)",
        field_datasets={"close": "prices", "volume": "prices" if atom else "volume"},
    )
    assert result["combined_label"] == label
    assert result["single_dataset"] is atom
    assert result["track_results"]["ATOM"] == {"eligible": atom, "atom_estimated": True, "live_rules_verified": False}
    assert result["track_results"]["POWER_POOL"]["eligible"] is pp
    assert result["track_results"]["REGULAR"]["eligible"] is regular
    verdict = "PASS" if regular else "WARNING"
    assert result["native_checks"]["normalized_statuses"]["LOW_SHARPE"] == [verdict]
    assert {"name": "LOW_SHARPE", "result": verdict} in result["native_checks"]["raw"]
    assert result["regular_blockers"] == ([] if regular else ["LOW_SHARPE:WARNING"])


def test_sc003_pure_pp_description_and_latest_before_label_filter(scenario):
    s = scenario
    short = s.classify("same", atom=False, regular=False, description="  " + "ệ" * 99 + "\n")
    assert short["combined_label"] == "PURE_PP"
    assert short["description_check"]["character_count"] == 99
    assert short["description_missing"] and not short["description_check"]["ok"]
    expect_error("TRACK_INELIGIBLE", s.stage, short, "POWER_POOL", status=422)
    s.clock.now += timedelta(seconds=1)
    enough = s.classify("same", atom=False, regular=False, description="  " + "ệ" * 100 + "\n")
    assert enough["combined_label"] == "PURE_PP"
    assert enough["description_check"]["character_count"] == 100
    assert enough["description_check"]["ok"] and not enough["description_missing"]
    assert s.stage(enough, "POWER_POOL")["status"] == "STAGED"
    s.clock.now += timedelta(seconds=1)
    latest = s.classify("same", pp=False, atom=False)
    assert latest["combined_label"] == "REGULAR"
    assert s.get("/classifications", params={"combined_label": "PURE_PP"})["items"] == []
    assert s.get("/classifications", params={"combined_label": "REGULAR"})["items"] == [latest]
    assert s.get(f"/classifications/{short['id']}") == short


@pytest.mark.parametrize("check", CORRELATIONS)
@pytest.mark.parametrize("state", ("PENDING", "MISSING", None), ids=("pending", "missing", "absent"))
def test_ac10_native_correlation_locks_even_with_passing_local_corr(scenario, check, state):
    s = scenario
    s.gateway.os_alphas[ACCT1, "USA"] = [os_alpha("power", track="POWER_POOL")]
    s.gateway.pnl[ACCT1, "power"] = cumulative([0, 1, 2, 1, 0])
    snapshot = s.capture()
    row = s.classify("candidate", snapshot_id=snapshot["id"], check_states={check: state},
                     pnl=cumulative([0, 1, 0, 1, 0]) | {"alpha_id": "candidate"})
    assert row["local_corr"]["source"] == "local_os_pnl"
    for name in ("self_corr", "pp_corr"):
        assert row["local_corr"][name]["status"] == "OK"
        assert row["local_corr"][name]["value"] == pytest.approx(0, abs=1e-12)
    assert row["native_checks"]["normalized_statuses"][check] == [state or "MISSING"]
    assert row["ac10_submit_locked"] is True
    s.post("/staging", {"classification_id": row["id"], "track": "REGULAR"}, status=422,
           code="AC10_NATIVE_CHECK_PENDING")
    assert s.get("/staging")["items"] == [] and s.posts == []


def test_sc004_account_wide_admission_boundaries_and_revision_cas(scenario):
    s = scenario
    first = s.stage(s.classify("first", region="EUR"))
    second = s.classify("second")
    pair = ("first", "second")
    expect_error("CORRELATION_MISSING", s.stage, second, status=422)
    expect_error("DIVERSITY_OVERRIDE_REQUIRED", s.stage, second, pairwise_corr={pair: 0.40}, status=422)
    expect_error("DIVERSITY_OVERRIDE_REQUIRED", s.stage, second, pairwise_corr={pair: 0.40},
                 allow_diversity_override=True, diversity_override_reason=" \t ", status=422)
    expect_error("INVALID_INPUT", s.stage, second, pairwise_corr={pair: 0.40},
                 allow_diversity_override=1, diversity_override_reason="intentional", status=400)
    expect_error("SAFETY_CORR_EXCEEDED", s.stage, second, pairwise_corr={pair: -0.70},
                 allow_diversity_override=True, diversity_override_reason="intentional", status=422)
    admitted = s.stage(second, pairwise_corr={pair: 0.39})
    assert admitted["diversity_override"] is False
    peer = admitted["mutual_corr"]["first"]
    assert (peer["r"], peer["region"], peer["revision"]) == (0.39, "EUR", first["revision"])

    path = f"/staging/{admitted['id']}"
    changed = s.request("PATCH", path, json={"expected_revision": 1, "priority_order": 9}).json()
    assert (changed["revision"], changed["priority_order"]) == (2, 9)
    conflict = s.request("PATCH", path, json={"expected_revision": 1, "priority_order": 10},
                         status=409, code="REVISION_CONFLICT").json()
    assert conflict["error"]["details"]["current_revision"] == 2
    removed = s.post(path + "/remove", {"expected_revision": 2, "reason": "change priority"})
    assert (removed["status"], removed["revision"]) == ("REMOVED", 3)
    readmitted = s.stage(second, pairwise_corr={pair: 0.40}, allow_diversity_override=True,
                        diversity_override_reason="  distinct research family  ")
    assert (readmitted["id"], readmitted["revision"]) == (admitted["id"], removed["revision"] + 1)
    assert readmitted["diversity_override"] is True
    assert readmitted["diversity_override_reason"] == "distinct research family"
    audit, = s.get("/history", params={"event_type": "DIVERSITY_OVERRIDE"})["items"]
    assert audit["staging_item_id"] == admitted["id"] and audit["reason"] == "distinct research family"

    payload = alpha_payload()
    next(check for check in payload["native_checks"] if check["name"] == "POWER_POOL_CORRELATION")["value"] = 0.55
    pp = s.classify("pp", native_checks=payload["native_checks"])
    error = expect_error("NATIVE_CORRELATION_GATE_FAILED", s.stage, pp, "POWER_POOL",
                         pairwise_corr={("pp", "first"): 0.1, ("pp", "second"): 0.1}, status=422)
    assert error.details["blockers"][0]["check"] == "POWER_POOL_CORRELATION"
    assert s.posts == []


def test_sc004_pyramid_matrix_unique_membership_and_missing_evidence():
    def row(alpha_id, pyramid, **kwargs):
        return {"alpha_id": alpha_id, "pyramid": pyramid, "account_id": ACCT1, "region": "USA", **kwargs}

    os_rows = [row("shared", "pv", stage="OS"), row("os-only", "risk", stage="OS")]
    receipts = [row("shared", "pv", status="CONFIRMED"), row("receipt-only", "macro", status="CONFIRMED"),
                row("unconfirmed", "news", status="AMBIGUOUS")]
    staged_rows = [row("shared", "news", status="STAGED"), row("receipt-only", "macro", status="STAGED"),
                   row("staged-only", "analyst", status="STAGED")]
    matrix = staging.build_pyramid_matrix(
        os_rows, receipts, staged_rows, account_id=ACCT1, pyramid_count_submitted=8,
        pyramid_contributions={"staged-only": 3}, contribution_source="verified-count-fixture",
    )
    cells = matrix["categories"]
    assert tuple(cells) == PYRAMIDS and matrix["covered_groups"] == 4
    assert {name: (cell["submitted_alpha_ids"], cell["staged_alpha_ids"]) for name, cell in cells.items()} == {
        name: {"pv": (["shared"], []), "risk": (["os-only"], []), "macro": (["receipt-only"], []),
               "analyst": ([], ["staged-only"])}.get(name, ([], [])) for name in PYRAMIDS
    }
    assert sum(cell["total_unique_count"] for cell in cells.values()) == 4
    assert matrix["gaps_submitted"] == {"Expert": 2, "Master": 22, "Grandmaster": 52}
    assert matrix["gaps_projected"] == {"Expert": 0, "Master": 19, "Grandmaster": 49}
    unknown = staging.build_pyramid_matrix(None, receipts, staged_rows, missing_regions=["EUR"])
    assert unknown["categories"]["pv"]["total_unique_count"] is None
    assert unknown["categories"]["pv"]["count_reason"] == "PYRAMID_COVERAGE_INCOMPLETE"
    assert unknown["pyramid_count_submitted"] is None and unknown["pyramid_count_submitted_reason"]
    assert unknown["gaps_submitted"] == dict.fromkeys(("Expert", "Master", "Grandmaster"))
    assert "OS_REGION_EVIDENCE_MISSING" in unknown["coverage_reasons"]


def test_sc004_prefix_projection_uses_only_preceding_power_pool_members():
    regular, pp1, pp2, remaining = [
        {"alpha_id": alpha, "track": track, "status": "STAGED"}
        for alpha, track in (("r", "REGULAR"), ("p1", "POWER_POOL"), ("p2", "POWER_POOL"), ("p3", "POWER_POOL"))
    ]
    baseline = {row["alpha_id"]: {"prod_corr": 0.12, "self_corr": 0.25, "pp_corr": 0.1}
                for row in (regular, pp1, pp2, remaining)}
    result = staging.project_submission_batch(
        [regular, pp1, pp2], baseline, remaining_items=[remaining],
        pairwise_corr={("r", "p1"): 0.62, ("r", "p2"): 0.65, ("p1", "p2"): -0.43,
                       ("r", "p3"): 0.56, ("p1", "p3"): 0.51},
    )
    steps = result["steps"]
    assert [step["prefix_alpha_ids"] for step in steps] == [[], ["r"], ["r", "p1"]]
    assert [step["projected_prod_corr"] for step in steps] == [0.12, 0.62, 0.65]
    assert [step["projected_self_corr"] for step in steps] == [0.25, 0.62, 0.65]
    assert [step["projected_pp_corr"] for step in steps] == [None, 0.1, 0.43]
    assert steps[-1]["pp_corr"]["dominant_alpha_id"] == "p1"
    assert steps[-1]["pp_corr"]["dominant_corr"] == -0.43
    after, = result["remaining_impacts"]
    assert after["prefix_alpha_ids"] == ["r", "p1", "p2"]
    assert after["missing_pairs"] == ["p2"] and after["lower_bound_only"] is True
    assert after["pp_corr"]["projected"] is None and after["pp_corr"]["observed_lower_bound"] == 0.51
    assert after["pp_corr"]["threshold_risk"] is True


def stage_review(s, alpha_ids, *, remaining=3):
    s.capture()
    s.gateway.quotas[ACCT1, "USA"] = {
        "brain_day": NOW.date().isoformat(), "daily_submit_cap": remaining,
        "buckets": {"daily": {"cap": remaining, "remaining": remaining, "reflected_alpha_ids": []}},
    }
    items = {}
    for index, alpha_id in enumerate(alpha_ids):
        track = "POWER_POOL" if index == 1 else "REGULAR"
        items[alpha_id] = s.stage(s.classify(alpha_id), track, pyramid=("pv", "risk", "macro", "analyst")[index],
                                  pairwise_corr={(alpha_id, peer): 0.2 for peer in items})
        s.gateway.submissions[ACCT1, "USA", alpha_id, track] = {"http_status": 201}
    return items


def test_sc004_sealed_and_over_cap_previews_are_audited(scenario):
    s = scenario
    stage_review(s, ("a", "b"))
    over = s.preview("b", "a", cap=1)
    assert over["status"] == "BLOCKED" and over["daily_submit_cap"] == 1
    assert [entry["code"] for entry in over["blockers"]] == ["DAILY_QUOTA_EXCEEDED"]
    # The previous preview saved verified quota for the offline HTTP preview.
    sealed = s.post("/review/preview", {"region": "USA", "selected_alpha_ids": ["b", "a"]}, status=201)
    assert sealed["status"] == "SEALED" and sealed["daily_submit_cap"] == 3
    assert sealed["selected_alpha_ids"] == ["b", "a"]
    assert sealed["pool_hash"] == over["pool_hash"] and sealed["batch_hash"] != over["batch_hash"]
    audit = s.get("/history", params={"event_type": "REVIEW_PREVIEW"})["items"]
    assert {event["batch_id"]: (event["status"], event["evidence"]["batch_hash"]) for event in audit} == {
        over["id"]: ("BLOCKED", over["batch_hash"]), sealed["id"]: ("OK", sealed["batch_hash"]),
    }
    s.confirm(over, status=409, code="BATCH_BLOCKED")
    s.post(f"/review/{sealed['id']}/confirm", {"batch_hash": sealed["batch_hash"], "pool_hash": sealed["pool_hash"]},
           status=400, code="INVALID_INPUT")
    assert s.posts == []


@pytest.mark.parametrize("drift", ("quota", "native_checks"))
def test_sc004_live_preflight_drift_before_first_post(scenario, drift):
    s = scenario
    stage_review(s, ("a", "b"))
    batch = s.preview("a", "b")
    assert batch["status"] == "SEALED"
    if drift == "quota":
        s.gateway.quotas[ACCT1, "USA"]["buckets"]["daily"]["remaining"] = 2
    else:
        s.gateway.alpha_details[ACCT1, "b"]["native_checks"][0]["value"] = 0.33
    before = list(s.gateway.calls)
    error = s.confirm(batch, status=409, code="POOL_CHANGED").json()["error"]
    assert {diff["field"] for diff in error["details"]["diff"]} == {drift}
    saved = s.get(f"/review/{batch['id']}")
    assert saved["status"] == "BLOCKED" and saved["stop_reason"]["code"] == "POOL_CHANGED"
    assert all(receipt["send_attempts"] == 0 for receipt in saved["receipts"])
    assert any(call[0] == "fetch_submission_quota" for call in s.gateway.calls[len(before):])
    assert s.posts == []


def test_sc004_ordered_submissions_idempotent_replay_and_conflicting_confirmation(scenario):
    s = scenario
    items = stage_review(s, ("a", "b"))
    batch = s.preview("b", "a")
    different = s.preview("a", "b")
    assert batch["status"] == different["status"] == "SEALED"
    before = len(s.gateway.calls)
    result = s.confirm(batch).json()
    assert result["status"] == "SUBMITTED"
    assert result["selection"] == batch["selection"]
    assert [(r["alpha_id"], r["sequence_no"], r["status"], r["send_attempts"], r["platform_receipt_id"])
            for r in result["receipts"]] == [("b", 1, "CONFIRMED", 1, "receipt-b"), ("a", 2, "CONFIRMED", 1, "receipt-a")]
    assert s.posts == [(ACCT1, "USA", "b", "POWER_POOL"), (ACCT1, "USA", "a", "REGULAR")]
    assert [(call[0], call[3]) for call in s.gateway.calls[before:]
            if call[0] in {"submit_alpha", "readback_alpha_submission"}] == [
        ("submit_alpha", "b"), ("readback_alpha_submission", "b"),
        ("submit_alpha", "a"), ("readback_alpha_submission", "a"),
    ]
    assert {row["id"]: row["revision"] for row in s.get("/staging", params={"status": "SUBMITTED"})["items"]} == {
        item["id"]: item["revision"] + 1 for item in items.values()
    }
    # A later OS capture contains an already confirmed alpha. Coverage counts it once.
    s.gateway.os_alphas[ACCT1, "USA"] = [os_alpha("a")]
    s.gateway.pnl[ACCT1, "a"] = cumulative([0, 1, 3])
    s.clock.now += timedelta(seconds=1)
    s.capture()
    counts = {row["pyramid"]: (row["submitted"], row["staged"], row["total"])
              for row in s.get("/pyramids", params={"region": "USA"})["items"]}
    assert counts["pv"] == counts["risk"] == (1, 0, 1)
    assert sum(total for _, _, total in counts.values()) == 2

    s.restart()
    assert s.confirm(batch).json() == result
    expect_error("CONFIRMATION_CONFLICT", s.service.confirm_review_batch, ACCT1, different["id"],
                 expected_pool_hash=different["pool_hash"], expected_batch_hash=different["batch_hash"],
                 confirmation_id="confirm-024", actor_id=ACTOR, status=409)
    s.confirm(different, status=409, code="HASH_MISMATCH")
    assert len(s.posts) == 2


@pytest.mark.parametrize(("stop_code", "http_status"), [
    ("RATE_LIMITED", 429), ("CAPTCHA_REQUIRED", 403), ("AUTH_REQUIRED", 401), ("AMBIGUOUS_SUBMIT", None),
])
def test_sc004_dispatch_stop_preserves_lock_and_quota_until_readback(scenario, stop_code, http_status):
    s = scenario
    items = stage_review(s, ("a", "b", "c", "d"))
    running = s.preview("a", "b", "c")
    competitor = s.preview("c", "d")
    assert running["status"] == competitor["status"] == "SEALED"
    key = (ACCT1, "USA", "b")
    if stop_code == "AMBIGUOUS_SUBMIT":
        failure = requests.Timeout("fixture POST timed out")
        s.gateway.submissions[key] = {"account_id": ACCT2, "id": "b", "region": "USA", "stage": "OS"}
    elif stop_code == "RATE_LIMITED":
        failure = {"http_status": 429, "retry_after": 37}
        s.gateway.submissions[key] = SubmissionHubError(stop_code, "Readback rate-limited", retry_after=37)
    else:
        failure = SubmissionHubError(stop_code, "Fixture dispatch stopped", {"http_status": http_status})
        s.gateway.submissions[key] = failure
    s.gateway.submissions[*key, "POWER_POOL"] = failure
    response = s.confirm(running)
    stopped = response.json()
    assert stopped["status"] == "NEEDS_RECONCILE" and stopped["finished_at"] is None
    assert stopped["stop_reason"]["code"] == stop_code
    assert stopped["stop_reason"]["http_status"] == http_status
    if stop_code == "RATE_LIMITED":
        assert response.headers["Retry-After"] == "37" and stopped["stop_reason"]["retry_after"] == 37
    assert [(r["alpha_id"], r["status"], r["send_attempts"]) for r in stopped["receipts"]] == [
        ("a", "CONFIRMED", 1), ("b", "AMBIGUOUS", 1), ("c", "PENDING", 0),
    ]
    posts = [(ACCT1, "USA", "a", "REGULAR"), (ACCT1, "USA", "b", "POWER_POOL")]
    assert s.posts == posts

    s.restart()
    assert s.get(f"/review/{running['id']}") == stopped
    assert s.confirm(running).json() == stopped
    s.confirm(competitor, "concurrent-confirm", status=409, code="SCOPE_LOCKED")
    s.request("PATCH", f"/staging/{items['c']['id']}", json={"expected_revision": 1, "priority_order": 99},
              status=409, code="SCOPE_LOCKED")
    quota_blocked = s.preview("c", "d")
    assert quota_blocked["status"] == "BLOCKED"
    assert any(blocker["code"] == "DAILY_QUOTA_EXCEEDED" and blocker["details"].get("remaining") == 1
               for blocker in quota_blocked["blockers"])
    assert s.posts == posts

    confirmed = stop_code == "AMBIGUOUS_SUBMIT"
    s.gateway.submissions[key] = s.gateway.proof(*key, "POWER_POOL", submitted=confirmed)
    before = len(s.gateway.calls)
    resolved = s.post(f"/review/{running['id']}/reconcile")
    assert resolved["status"] == "PARTIAL_SUBMITTED" and resolved["finished_at"] is not None
    assert [r["status"] for r in resolved["receipts"]] == ["CONFIRMED", "CONFIRMED" if confirmed else "FAILED", "PENDING"]
    assert s.gateway.calls[before:] == [("reverify_live_account", ACCT1), ("readback_alpha_submission", *key)]
    assert s.posts == posts
    assert s.get(f"/staging/{items['b']['id']}")["status"] == ("SUBMITTED" if confirmed else "STAGED")
    changed = s.request("PATCH", f"/staging/{items['c']['id']}", json={"expected_revision": 1, "priority_order": 99})
    assert changed.json()["revision"] == 2
    fresh = s.preview(*(("c",) if confirmed else ("c", "d")))
    assert fresh["status"] == "SEALED" and fresh["daily_submit_cap"] == (1 if confirmed else 2)


DIMENSIONS = ("operatorCount", "fieldCount", "operatorAvg", "fieldAvg", "communityActivity", "maxSimulationStreak")
TIERS = ("EXPERT", "MASTER", "GRANDMASTER")


def genius_row(user, values, *, alphas=220, pyramids=60):
    return {"user_id": user, "alphaCount": alphas, "pyramidCount": pyramids, "combinedPerformance": 2,
            **dict(zip(DIMENSIONS, values, strict=True))}


def quota_only_rows(count):
    return [genius_row(f"quota-{index}", (0, 0, 2, 2, 0, 0), alphas=40, pyramids=0) for index in range(count)]


def test_sc005_six_competition_ranks_and_quota_boundary_ties():
    best = (10, 9, 2, 3, 8, 6)
    worse = (8, 7, 4, 5, 6, 4)
    report = genius.analyze_genius_board({"user_id": ACCT1, "rows": [
        genius_row("z-tied", best), genius_row("third", worse), genius_row(ACCT1, best),
        *quota_only_rows(2), genius_row("below-denominator", worse, alphas=39, pyramids=0),
    ]})
    for tier, quota in zip(TIERS, (1, 0, 0), strict=True):
        entry = report[tier]
        assert (entry["n_eligible"], entry["cohort_size"], entry["estimated_quota"]) == (5, 3, quota)
        assert entry["quota_label"] == "Ước tính quota"
        assert [(r["user_id"], r["rank_sum"], r["position"], r["tie_end_position"]) for r in entry["standings"]] == [
            (ACCT1, 6, 1, 2), ("z-tied", 6, 1, 2), ("third", 18, 3, 3),
        ]
        for row, rank in zip(entry["standings"], (1, 1, 3), strict=True):
            assert row["ranks"] == dict.fromkeys(DIMENSIONS, rank)
        assert entry["median_inside_quota"] is None
        assert entry["median_inside_quota_reason"] == ("QUOTA_BOUNDARY_TIE" if quota else "QUOTA_ZERO")
        assert entry["quota_boundary_tie"] == ([ACCT1, "z-tied"] if quota else [])
        assert entry["user"]["at_quota_boundary_tie"] is bool(quota)
        assert entry["user"]["quota_qualified"] is (None if quota else False)


@pytest.mark.parametrize(("denominator", "quotas"), [(4, (0, 0, 0)), (53, (10, 4, 1)), (3800, (675, 250, 75))])
def test_sc005_quota_floor_uses_alpha_count_40_and_caps_each_tier(denominator, quotas):
    first = (10, 9, 2, 3, 8, 6)
    second = (8, 7, 4, 5, 6, 4)
    report = genius.analyze_genius_board({"user_id": ACCT1, "rows": [
        genius_row(ACCT1, first), genius_row("second", second), *quota_only_rows(denominator - 2),
        genius_row("excluded-39", second, alphas=39, pyramids=0),
    ]})
    for tier, quota in zip(TIERS, quotas, strict=True):
        entry = report[tier]
        assert entry["n_eligible"] == denominator and entry["estimated_quota"] == quota
        assert entry["quota_label"] == "Ước tính quota"
        assert entry["user"]["positions_to_spare"] == max(quota - 1, 0)
        assert entry["standings"][1]["positions_short"] == max(2 - quota, 0)
        if quota == 0:
            assert entry["median_inside_quota"] is None
            assert entry["median_inside_quota_reason"] == "QUOTA_ZERO"
        else:
            median = first if quota == 1 else (9, 8, 3, 4, 7, 5)
            assert entry["median_inside_quota"] == dict(zip(DIMENSIONS, median, strict=True))


def test_sc006_gain_binary_search_respects_domain_and_step():
    start = Fraction(1, 2)
    step = Fraction(1, 4)
    maximum = Fraction(10001, 2)
    threshold = Fraction(1000, 3)
    domain = genius._Domain(start, maximum, step)
    checked = []

    def qualifies(value):
        assert domain.allows(value)
        checked.append(value)
        return value > threshold

    gain = genius._gain(start, -1, domain, (start, maximum), qualifies, "ALREADY_QUALIFIED")
    target = Fraction(str(gain["target_value"]))
    assert gain == {"gain": 333, "steps": 1332, "target_value": 333.5, "reason": None}
    assert target > threshold >= target - step
    assert len(checked) <= 18
    bounded = genius._gain(start, -1, domain, (start, target - step), qualifies, "ALREADY_QUALIFIED")
    assert bounded == {"gain": None, "reason": "UNACHIEVABLE_WITHIN_DOMAIN"}


def test_sc006_multidimension_what_if_and_steering_keep_snapshot_immutable(scenario):
    s = scenario
    s.gateway.os_alphas[ACCT1, "USA"] = [os_alpha("covered", pyramid="pv")]
    s.gateway.pnl[ACCT1, "covered"] = cumulative([0, 1, 4])
    s.capture()
    s.gateway.genius_boards[ACCT1, QUARTER] = {
        "rows": [genius_row("peer", (10, 10, 2, 2, 10, 10)), genius_row(ACCT1, (8, 11, 2.5, 2, 11, 9)),
                 *quota_only_rows(3)],
        "domains": {"operatorAvg": {"min": 0.5, "max": 10, "step": 0.25},
                    "communityActivity": {"min": 0, "max": 30, "step": 0.5}},
        "research_evidence": {"unused_operators": ["fixture-operator"], "unused_operators_verified": True},
    }
    captured = s.post("/genius/snapshots/capture", {"quarter_date": QUARTER}, status=201)
    path = f"/genius/snapshots/{captured['id']}"
    metadata, = s.get("/genius/snapshots", params={"quarter_date": QUARTER})["items"]
    assert metadata["id"] == captured["id"]
    with s.engine.connect() as db:
        saved = db.execute(text("SELECT * FROM genius_board_snapshots")).one()

    what_if = {"tier": "EXPERT", "changes": {"operatorAvg": 1.75, "fieldCount": 9, "maxSimulationStreak": 12}}
    result = s.post(path + "/what-if", what_if)
    assert result["snapshot_id"] == captured["id"]
    assert result["baseline"]["user"]["ranks"] == dict(zip(DIMENSIONS, (2, 1, 2, 1, 1, 2), strict=True))
    assert result["baseline"]["user"]["rank_sum"] == 9 and result["baseline"]["user"]["position"] == 2
    assert result["scenario"]["user"]["ranks"] == dict(zip(DIMENSIONS, (2, 2, 1, 1, 1, 1), strict=True))
    assert result["scenario"]["user"]["rank_sum"] == 8 and result["scenario"]["user"]["position"] == 1
    gain = result["baseline"]["dimension_gains"]["operatorAvg"]
    assert (gain["current_value"], gain["step"], gain["min"], gain["max"]) == (2.5, 0.25, 0.5, 10)
    assert gain["enter_quota"] == {"gain": 0.75, "reason": None}
    for value, qualified in ((2, None), (1.75, True)):
        single = s.post(path + "/what-if", {"tier": "EXPERT", "changes": {"operatorAvg": value}})
        assert single["scenario"]["user"]["quota_qualified"] is qualified
    s.post(path + "/what-if", {"tier": "EXPERT", "changes": {"operatorAvg": 1.7}}, status=400, code="INVALID_INPUT")

    steering = captured["steering_json"]["EXPERT"]
    hints = {hint["dimension"]: hint for hint in steering["bottlenecks"]}
    assert hints["operatorCount"]["unused_operators"] == ["fixture-operator"]
    assert hints["operatorAvg"]["enter_quota"]["target_value"] == 1.75
    assert all(hint["research_path"] == "/evolution" for hint in hints.values())
    assert steering["uncovered_categories"] == list(PYRAMIDS[1:])
    assert {target["category"]: (target["research_path"], target["filters"]) for target in steering["pyramid_targets"]} == {
        name: ("/results?source=all", {"pyramid": name}) for name in PYRAMIDS[1:]
    }
    assert result["steering_json"]["uncovered_categories"] == list(PYRAMIDS[1:])
    with s.engine.connect() as db:
        assert db.execute(text("SELECT * FROM genius_board_snapshots")).all() == [saved]
    assert s.get(path) == captured and not s.posts
