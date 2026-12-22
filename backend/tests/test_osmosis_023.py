import csv
import io
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from math import ceil, cos, pi, sqrt
from pathlib import Path
from shutil import copyfile
from threading import Event
from types import SimpleNamespace
from uuid import UUID, uuid4

import numpy as np
import pytest
import requests
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.db import base, models
from app.modules import osmosis as routes
from app.osmosis import analytics, service
from app.osmosis.optimizers import deterministic_largest_remainder_round, verify_integer_allocation


API = "/api/osmosis"
SCOPE = "USA/D1"
OWNER, OTHER = "osmosis-owner", "osmosis-other"
NOW = datetime(2025, 6, 1, tzinfo=timezone.utc)
DATES = [(date(2024, 10, 1) + timedelta(days=i)).isoformat() for i in range(200)]
ALPHAS = ("A", "B", "C", "D", "E", "S")
METHODS = (
    "equal_weight", "shrinkage_max_sharpe", "min_variance", "risk_parity",
    "mixed_quality", "mdc", "inverse_vol", "greedy_sharpe",
)
HASHES = ("snapshot_hash", "config_hash", "plan_hash")
BUCKETS = ("<500", "500-1k", "1-2k", "2-5k", "5-10k", "10-20k", ">20k")
METRICS = {"genius": 104, "daily_osmosis_rank": 17, "cop": 2.5}


class FakeOsmosisGateway:
    def __init__(self):
        self.account = OWNER
        self.online = True
        self.rows = {OWNER: {False: {}, True: {}}, OTHER: {False: {}, True: {}}}
        self.rules = {OWNER: self.default_rules(), OTHER: self.default_rules()}
        self.pnl = {}
        self.pairs = {}
        self.reads = []
        self.patches = []
        self.patch_failures = {}
        self.hide_points_after = None
        self.before_patch = lambda: None

    @staticmethod
    def default_rules():
        return {"total_points": 10003, "min_alphas": 1, "max_alphas": 10}

    def add(self, alpha_id, points=None, *, hidden=False, present=True, **fields):
        row = {
            "id": alpha_id, "account_id": self.account,
            "settings": {"region": "USA", "delay": 1}, "type": "REGULAR", "status": "ACTIVE",
            **({"osmosisPoints": points} if present else {}), **fields,
        }
        self.rows[self.account][hidden][alpha_id] = row
        return row

    def update_points(self, alpha_id, points):
        for rows in self.rows[self.account].values():
            if alpha_id in rows:
                rows[alpha_id]["osmosisPoints"] = points

    def current_points(self):
        return {
            alpha_id: row["osmosisPoints"] for rows in self.rows[self.account].values()
            for alpha_id, row in rows.items()
        }

    def _read(self, name, key=None):
        self.reads.append((self.account, name, key))
        assert self.online, f"Unexpected gateway read while offline: {name}"

    def verify_account(self):
        self._read("verify")
        return self.account

    def list_submitted(self, scope_key, *, hidden):
        self._read("scan", (scope_key, hidden))
        items = list(deepcopy(self.rows[self.account][hidden]).values())
        if self.patches and self.hide_points_after:
            for row in items:
                if row["id"] == self.hide_points_after:
                    row.pop("osmosisPoints", None)
        return {"items": items, "complete": True, "pages": 1}

    def read_rules(self, scope_key):
        self._read("rules", scope_key)
        return deepcopy(self.rules[self.account])

    def read_eligibility(self, alpha_id):
        self._read("eligibility", alpha_id)
        return {
            "writable": True, "os_checks_present": True, "compensated_check": {"result": "PASS"},
            "investability_by_date": dict.fromkeys(DATES, 1.0),
            "os_is": {"sr_os": 1.0, "sr_is": 1.0, "period": {"end": DATES[59]}},
        }

    def read_pnl(self, alpha_id, **_window):
        self._read("pnl", alpha_id)
        return deepcopy(self.pnl.get((self.account, alpha_id), {}))

    def read_correlation(self, scope_key, alpha_ids):
        self._read("correlation", (scope_key, tuple(alpha_ids)))
        return {"pairs": deepcopy(self.pairs)}

    def read_official_metrics(self, scope_key):
        self._read("metrics", scope_key)
        return dict(METRICS)

    def patch_points(self, alpha_id, points):
        assert self.online
        self.before_patch()
        self.patches.append((self.account, alpha_id, {"osmosisPoints": points}))
        outcome, apply = self.patch_failures.pop(alpha_id, ({"outcome": "2XX", "http_status": 200}, True))
        if apply:
            self.update_points(alpha_id, points)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture(scope="module")
def migrated_db(tmp_path_factory):
    folder = tmp_path_factory.mktemp("osmosis-migrated")
    repo = Path(__file__).resolve().parents[2]
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("ACE_DATA_DIR", str(folder))
        get_settings.cache_clear()
        try:
            settings = get_settings()
            assert settings.data_dir == folder
            config = Config(str(repo / "alembic.ini"))
            config.set_main_option("script_location", str(repo / "migrations"))
            config.set_main_option("path_separator", "os")
            command.upgrade(config, "head")
            return settings.db_path
        finally:
            get_settings.cache_clear()


class Scenario:
    def __init__(self, client, gateway, sessions, clock, runtime):
        self.client = client
        self.gateway = gateway
        self.sessions = sessions
        self.clock = clock
        self.runtime = runtime

    def select(self, account):
        self.runtime.scope.account = self.gateway.account = account

    def request(self, method, path, status=200, code=None, **kwargs):
        response = self.client.request(method, API + path, **kwargs)
        assert response.headers["Cache-Control"] == "no-store"
        assert response.status_code == status, response.text
        if code is not None:
            assert response.json()["error_code"] == code, response.text
        return response

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs).json()

    def post(self, path, payload=None, **kwargs):
        return self.request("POST", path, json=payload, **kwargs).json()

    def capture(self):
        return self.post("/snapshots/capture", {"scope_key": SCOPE})

    def preview(self, snapshot, method="equal_weight", action="APPLY", **config):
        return self.post("/plans/preview", {
            "scope_key": SCOPE, "snapshot_id": snapshot["id"],
            "action": action, "method": method, "config": config,
        })

    def confirm(self, plan, confirmation_id=None, *, hashes=None, **kwargs):
        return self.post(f"/plans/{plan['id']}/confirm", {
            **{key: plan[key] for key in HASHES}, **(hashes or {}),
            "confirmation_id": confirmation_id or str(uuid4()),
        }, **kwargs)

    def policies(self, *entries, **kwargs):
        return self.request("PUT", "/policies", json={"scope_key": SCOPE, "entries": entries}, **kwargs).json()

    def clear(self):
        return self.preview(self.capture(), method=None, action="CLEAR")


@pytest.fixture
def scenario(tmp_path, migrated_db, monkeypatch):
    monkeypatch.setenv("ACE_DATA_DIR", str(tmp_path))
    database = tmp_path / migrated_db.name
    copyfile(migrated_db, database)
    engine = create_engine(f"sqlite:///{database}", poolclass=NullPool)
    event.listen(engine, "connect", lambda connection, _: connection.execute("PRAGMA foreign_keys=ON").close())
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(base, "SessionLocal", sessions)
    clock = SimpleNamespace(now=NOW)
    gateway = FakeOsmosisGateway()

    def forbid_network(*_args, **_kwargs):
        pytest.fail("A real BRAIN gateway or HTTP request escaped the fixture")

    monkeypatch.setattr(service.AceOsmosisBrainGateway, "__init__", forbid_network)
    monkeypatch.setattr(requests.Session, "request", forbid_network)
    app = FastAPI()
    app.include_router(routes.router, prefix=routes.PREFIX)
    runtime = SimpleNamespace(scope=SimpleNamespace(account=OWNER), verify=lambda: True)
    app.state.memetic_runtime = runtime
    app.state.osmosis_gateway = gateway
    app.state.osmosis_service = service.OsmosisService(sessions, gateway=gateway, clock=lambda: clock.now)
    try:
        with TestClient(app, base_url="http://127.0.0.1") as client:
            yield Scenario(client, gateway, sessions, clock, runtime)
    finally:
        engine.dispose()


def policy(kind, alpha_id):
    return {"policy_kind": kind, "alpha_id": alpha_id, "reason": "acceptance fixture", "active": True}


def snapshot_payload(snapshot):
    return {key: value for key, value in snapshot.items() if key not in ("id", "created_at")} | {"source": "IMPORT"}


def seed_pool(gateway, *, held=False):
    rules = gateway.rules[gateway.account]
    rules.update(
        min_alphas=5, max_alphas=6, regular_min_point_share=0.77, super_max_alpha_count=1,
        alpha_bounds={alpha_id: {"min": 500, "max": 2600} for alpha_id in ALPHAS},
        group_caps=[
            {"dimension": "dataset", "group": "prices", "max_points": 4750},
            {"dimension": "dataset_tags", "group": "shared", "max_points": 5400},
            {"dimension": "dataset_tags", "group": "liquid", "max_share": 0.54},
            {"dimension": "neutralization", "group": "INDUSTRY", "max_points": 5100},
            {"dimension": "family", "group": "value", "max_share": 0.51},
            {"dimension": "primary_field", "group": "close", "max_points": 5200},
        ],
    )
    for i, alpha_id in enumerate(ALPHAS):
        amplitude = 0.25 + 0.10 * i
        daily = [
            [day, round(1 + i * 0.06 + amplitude * cos(2 * pi * (i + 2) * j / 149), 10)]
            for j, day in enumerate(DATES)
        ]
        gateway.pnl[gateway.account, alpha_id] = {"daily": daily}
        gateway.add(
            alpha_id, (2000, 1700, 1800, 1700, 1650, 1153)[i] if held else None,
            hidden=i % 2 == 1, type="SUPER" if alpha_id == "S" else "REGULAR",
            regular={"code": f"rank(field_{i})"}, dataset="prices" if i in (0, 1) else "other",
            dataset_tags=[tag for tag, members in (("shared", (0, 2)), ("liquid", (0, 3))) if i in members],
            neutralization="INDUSTRY" if i in (1, 2) else "MARKET",
            family="value" if i in (2, 3) else "quality",
            primary_field="close" if i in (0, 5) else "volume",
        )
    return rules


def test_sc001_two_pass_conflicts_and_offline_import(scenario):
    g = scenario.gateway
    g.add("shared", 17)
    g.add("shared", 17, hidden=True)
    g.add("native-null")
    g.add("native-zero", 0, hidden=True)
    g.add("foreign", 5, account_id=OTHER)
    g.add("wrong-delay", 5, hidden=True, settings={"region": "USA", "delay": 0})
    complete = scenario.capture()
    assert complete["status"] == "COMPLETE"
    coverage = complete["coverage_json"]
    assert (coverage["foreign_account_skipped"], coverage["out_of_scope_skipped"]) == (1, 1)
    assert [key for _, call, key in g.reads if call == "scan"] == [(SCOPE, False), (SCOPE, True)]
    assert Counter(key for _, call, key in g.reads if call == "eligibility") == {
        "shared": 1, "native-null": 1, "native-zero": 1,
    }
    states = complete["scope_state_json"]
    assert {alpha: row["osmosis_points"] for alpha, row in states.items()} == {
        "native-null": None, "native-zero": 0, "shared": 17,
    }
    assert all(row["points_present"] for row in states.values())
    assert type(states["native-zero"]["osmosis_points"]) is int
    assert states["shared"]["hidden_sources"] == [False, True]

    g.add("shared", 31, hidden=True, writable=False)
    g.add("missing", hidden=True, present=False)
    partial = scenario.capture()
    assert partial["status"] == "PARTIAL"
    missing = partial["scope_state_json"]["missing"]
    assert missing["points_present"] is False and "osmosis_points" not in missing
    assert partial["coverage_json"]["missing_points_ids"] == ["missing"]
    conflict, = partial["coverage_json"]["conflicts"]
    assert conflict["alpha_id"] == "shared"
    assert {"osmosis_points", "eligibility_evidence"} <= set(conflict["fields"])
    assert [(conflict[side]["hidden"], conflict[side]["osmosis_points"],
             conflict[side]["eligibility"]["writable"]) for side in ("left", "right")] == [
        (False, 17, True), (True, 31, False),
    ]
    assert partial["eligibility_json"]["shared"]["writable"] is False

    g.online = False
    reads = list(g.reads)
    assert scenario.get(f"/snapshots/{complete['id']}") == complete
    listed = scenario.get("/snapshots", params={"scope_key": SCOPE, "status": "COMPLETE"})
    assert [row["id"] for row in listed["items"]] == [complete["id"]]
    payload = snapshot_payload(complete)
    assert scenario.post("/snapshots/import", payload)["id"] == complete["id"]
    payload["snapshot_hash"] = "f" * 64
    scenario.post("/snapshots/import", payload, status=422, code="HASH_MISMATCH")
    invalid = snapshot_payload(complete)
    invalid["scope_state_json"] = deepcopy(invalid["scope_state_json"])
    invalid["scope_state_json"]["native-zero"]["osmosis_points"] = False
    scenario.post("/snapshots/import", invalid, status=400, code="INVALID_INPUT")
    scenario.post("/snapshots/import", {**payload, "pnl_json": []}, status=400, code="INVALID_REQUEST")
    resolved = scenario.policies(policy("BLACKLIST", "shared"), policy("PROTECT", "shared"))
    assert resolved["protect_ids"] == ["shared"]
    assert resolved["blacklist_ids"] == []
    assert resolved["conflicts"] == resolved["policy_conflicts"] == [
        {"alpha_id": "shared", "code": "POLICY_CONFLICT", "winner": "PROTECT"},
    ]
    scenario.policies(policy("PROTECT", "shared"), policy("PROTECT", "shared"), status=400, code="INVALID_INPUT")
    scenario.request("PUT", "/policies", content='{"scope_key":"USA/D1","entries":[],"entries":[]}',
                     headers={"Content-Type": "application/json"}, status=400, code="INVALID_REQUEST")
    preview = scenario.preview(complete, method=None, action="CLEAR")
    assert preview["target_state_json"] == {"native-null": None, "native-zero": None, "shared": 17}
    assert g.reads == reads and g.patches == []


def test_sc001_same_alpha_isolated_across_accounts(scenario):
    g = scenario.gateway
    records = {}
    for account, points, kind in ((OWNER, 17, "BLACKLIST"), (OTHER, 41, "PROTECT")):
        scenario.select(account)
        g.add("same-id", points)
        snapshot = scenario.capture()
        assert snapshot["scope_state_json"]["same-id"]["osmosis_points"] == points
        scenario.policies(policy(kind, "same-id"))
        plan = scenario.preview(snapshot, method=None, action="CLEAR")
        job = scenario.confirm(plan)
        assert job["status"] == "APPLIED"
        records[account] = (snapshot, plan, job)

    for account, foreign in ((OWNER, OTHER), (OTHER, OWNER)):
        scenario.select(account)
        snapshot, plan, job = records[account]
        other_snapshot, other_plan, other_job = records[foreign]
        for path, item, external in (
            ("snapshots", snapshot, other_snapshot), ("plans", plan, other_plan), ("jobs", job, other_job),
        ):
            assert scenario.get(f"/{path}/{item['id']}")["account_id"] == account
            scenario.get(f"/{path}/{external['id']}", status=404, code="NOT_FOUND")
        scenario.confirm(other_plan, status=404, code="NOT_FOUND")
        scenario.post(f"/jobs/{other_job['id']}/reconcile", status=404, code="NOT_FOUND")
        for path, expected in (("snapshots", snapshot), ("jobs", job)):
            assert [item["id"] for item in scenario.get(f"/{path}")["items"]] == [expected["id"]]
        row, = scenario.get("/policies", params={"scope_key": SCOPE})["entries"]
        assert (row["account_id"], row["alpha_id"], row["policy_kind"]) == (
            account, "same-id", "BLACKLIST" if account == OWNER else "PROTECT",
        )
        history = scenario.get("/history")["items"]
        assert len(history) == (3 if account == OWNER else 2)
        assert {row["account_id"] for row in history} == {account}
        assert {row["plan_id"] for row in history} == {plan["id"]}
    assert g.patches == [(OWNER, "same-id", {"osmosisPoints": None})]


@pytest.mark.parametrize("method", METHODS)
def test_sc002_optimizer_seals_integer_points_under_overlapping_caps(scenario, method):
    g = scenario.gateway
    rules = seed_pool(g)
    snapshot = scenario.capture()
    plan = scenario.preview(snapshot, method)
    allocation = plan["allocation_json"]
    assert (plan["status"], plan["feasibility"]) == ("SEALED", "FEASIBLE"), allocation["diagnostics"]
    assert allocation["post_checks"] == []
    target = plan["target_state_json"]
    assert set(target) == set(ALPHAS)
    points = {alpha_id: value or 0 for alpha_id, value in target.items()}
    assert all(value is None or type(value) is int for value in target.values())
    total = rules["total_points"]
    assert sum(points.values()) == total
    assert rules["min_alphas"] <= sum(value > 0 for value in points.values()) <= rules["max_alphas"]
    for alpha_id, value in points.items():
        bound = rules["alpha_bounds"][alpha_id]
        assert value == 0 or bound["min"] <= value <= bound["max"]
    assert sum(points[a] > 0 for a in ("S",)) <= rules["super_max_alpha_count"]
    assert sum(points[a] for a in ALPHAS if a != "S") >= ceil(total * rules["regular_min_point_share"])
    for cap in rules["group_caps"]:
        def member(entry):
            labels = entry[cap["dimension"]]
            return cap["group"] in (labels if isinstance(labels, list) else [labels])

        ids = {alpha_id for alpha_id, entry in snapshot["eligibility_json"].items() if member(entry)}
        assert len(ids) == 2
        assert sum(points[a] for a in ids) <= cap.get("max_points", int(total * cap.get("max_share", 1)))
    assert allocation["initial_funding"] is True
    assert allocation["funding_label"] == "Cấp điểm lần đầu"
    weights = allocation["reference_weights_by_id"]
    top = sorted((a for a in weights if weights[a] > 0), key=lambda a: (-weights[a], a))[:rules["min_alphas"]]
    floor = ceil(total * plan["config_json"]["reserve_share"] / len(top))
    assert len(top) == rules["min_alphas"]
    assert allocation["reserve_by_id"] == dict.fromkeys(top, floor)
    assert all(points[a] >= floor for a in top)
    assert g.patches == []


def test_sc002_partial_step_rounding_is_deterministic(scenario):
    g = scenario.gateway
    rules = seed_pool(g, held=True)
    snapshot = scenario.capture()
    plan = scenario.preview(snapshot, step=0.25)
    again = scenario.preview(snapshot, step=0.25)
    assert plan["status"] == "SEALED", plan["allocation_json"]["diagnostics"]
    assert plan["target_state_json"] == again["target_state_json"]
    assert plan["plan_hash"] == again["plan_hash"]
    allocation = plan["allocation_json"]
    assert allocation["initial_funding"] is False and allocation["funding_label"] is None
    for alpha_id in ALPHAS:
        old = allocation["before"][alpha_id]
        target = allocation["continuous_target_by_id"][alpha_id]
        quota = allocation["blended_points_by_id"][alpha_id]
        assert quota == pytest.approx(0.75 * old + 0.25 * target)
        assert abs(plan["target_state_json"][alpha_id] - quota) < 1
    assert sum(plan["target_state_json"].values()) == rules["total_points"]

    quota = dict.fromkeys(("z", "b", "a"), Fraction(10, 3))
    before = dict.fromkeys(quota)
    rounded = deterministic_largest_remainder_round(quota, {}, quota, 10)
    assert rounded["integer_points"] == {"a": 4, "b": 3, "z": 3}
    assert deterministic_largest_remainder_round(dict(reversed(list(quota.items()))), {}, before, 10) == rounded
    assert verify_integer_allocation(rounded["integer_points"], before, (), quota, 10)["feasibility"] == "FEASIBLE"
    failed = verify_integer_allocation({"a": 4, "b": 3, "z": 2}, before, (), quota, 10)
    assert failed["feasibility"] == "INFEASIBLE_POOL" and failed["target_state_json"] is None
    assert any(d["stage"] == "post_rounding" and d["constraint_code"] == "TOTAL_POINTS"
               for d in failed["diagnostics"])
    assert g.patches == []


@pytest.mark.parametrize("constraint", ["count", "overlapping_caps", "empty_shortlist"])
def test_sc002_infeasible_pool_cannot_dispatch(scenario, constraint):
    g = scenario.gateway
    rules = seed_pool(g)
    if constraint == "count":
        rules["min_alphas"] = 7
    elif constraint == "overlapping_caps":
        for cap in rules["group_caps"]:
            cap.pop("max_share", None)
            cap["max_points"] = 250
    else:
        scenario.policies(*(policy("BLACKLIST", alpha_id) for alpha_id in ALPHAS))
    plan = scenario.preview(scenario.capture())
    assert (plan["status"], plan["feasibility"], plan["target_state_json"]) == ("BLOCKED", "INFEASIBLE_POOL", None)
    assert any(row["stage"] and row["constraint_code"] for row in plan["allocation_json"]["diagnostics"])
    scenario.confirm(plan, status=422, code="PLAN_BLOCKED")
    assert g.patches == []


def test_sc003_sc004_train_lock_and_comparison_report(scenario):
    g = scenario.gateway
    seed_pool(g, held=True)
    g.pnl[OWNER, "B"]["daily"].pop(11)
    g.pnl[OWNER, "D"]["daily"].pop(121)
    g.pairs["A|B"] = {"value": -0.23, "period": {"end": DATES[100]}, "coverage_obs": 80}
    snapshot = scenario.capture()
    plan = scenario.preview(snapshot, "min_variance")
    assert plan["status"] == "SEALED", plan["allocation_json"]["diagnostics"]
    common = [d for i, d in enumerate(DATES) if i not in (11, 121)]
    n_train = 3 * len(common) // 4
    report = plan["comparison_report_json"]
    manifest = report["provenance"]["manifest"]
    assert manifest["common_dates"] == common
    assert (manifest["train_dates"], manifest["test_dates"]) == (common[:n_train], common[n_train:])
    assert (manifest["n_train"], manifest["n_test"], manifest["train_end_date"]) == (
        n_train, len(common) - n_train, common[n_train - 1],
    )
    assert manifest["coverage_by_id"]["B"]["missing_dates"] == [DATES[11]]
    assert manifest["coverage_by_id"]["D"]["missing_dates"] == [DATES[121]]
    raw = {a: dict(g.pnl[OWNER, a]["daily"]) for a in ALPHAS}
    matrices = analytics.build_pnl_manifest(
        snapshot["scope_state_json"], snapshot["eligibility_json"], snapshot["pnl_json"],
        snapshot["as_of"], plan["config_json"],
    )
    for split in ("train", "test"):
        expected = [[raw[a][day] for a in manifest["cohort_ids"]] for day in manifest[f"{split}_dates"]]
        np.testing.assert_array_equal(matrices[f"{split}_pnl_matrix"], expected)
        assert np.count_nonzero(matrices[f"{split}_pnl_matrix"] == 0) == 0

    assert report["report_kind"] == "historical_pnl_estimate"
    assert report["official_metrics"] == {"provenance": "BRAIN", "metrics": METRICS}
    assert not METRICS.keys() & report.keys()
    assert not METRICS.keys() & report["proposed"].keys()
    assert report["equal_weight"]["weights_by_id"] == pytest.approx(
        dict.fromkeys(plan["allocation_json"]["shortlist"], 1 / len(plan["allocation_json"]["shortlist"])),
    )
    for name in ("equal_weight", "proposed"):
        metrics = report[name]
        for split in ("train", "test"):
            daily = np.array([
                sum(weight * raw[a][day] for a, weight in metrics["weights_by_id"].items())
                for day in manifest[f"{split}_dates"]
            ])
            assert metrics[split]["n_obs"] == len(daily)
            assert metrics[split]["sharpe"] == pytest.approx(sqrt(252) * daily.mean() / daily.std(ddof=1))

    def comparison(test_dates, evidence):
        series = []
        for name in ("proposed", "equal_weight"):
            weights = report[name]["weights_by_id"]
            series.append(np.array([sum(w * evidence[a][day] for a, w in weights.items()) for day in test_dates]))
        return series

    proposed, equal = comparison(manifest["test_dates"], raw)
    # Independently resample identical circular five-day blocks from both return series.
    rng = np.random.default_rng(23)
    n = len(proposed)
    starts = rng.integers(n, size=(1000, ceil(n / 5)))
    indices = ((starts[:, :, None] + np.arange(5)) % n).reshape(1000, -1)[:, :n]
    left, right = proposed[indices], equal[indices]
    differences = sqrt(252) * (left.mean(axis=1) / left.std(axis=1, ddof=1)
                               - right.mean(axis=1) / right.std(axis=1, ddof=1))
    low, high = np.quantile(differences, [0.025, 0.975])
    delta = report["comparisons"]["equal_weight"]
    bootstrap = delta["bootstrap"]
    assert delta["test_sharpe_diff"] == pytest.approx(report["proposed"]["test"]["sharpe"]
                                                      - report["equal_weight"]["test"]["sharpe"])
    assert bootstrap["observed_diff"] == delta["test_sharpe_diff"]
    assert (bootstrap["total_resamples"], bootstrap["finite_resamples"], bootstrap["block_size"]) == (1000, 1000, 5)
    assert (bootstrap["ci_95_low"], bootstrap["ci_95_high"]) == pytest.approx((low, high))
    assert bootstrap["ci_contains_zero"] == bool(low <= 0 <= high)
    assert bootstrap["positive_diff_rate"] == pytest.approx(np.mean(differences > 0))
    assert scenario.preview(snapshot, "min_variance")["comparison_report_json"]["comparisons"]["equal_weight"] == delta

    projected = report["concentration"]["projected"]
    points = plan["target_state_json"]
    total = sum(v or 0 for v in points.values())
    hhi = sum(((v or 0) / total) ** 2 for v in points.values())
    assert projected["hhi"] == pytest.approx(hhi)
    assert projected["effective_n"] == pytest.approx(1 / hhi)
    assert projected["groups"]["dataset_tags"]["shared"] == pytest.approx({
        "points": points["A"] + points["C"], "share": (points["A"] + points["C"]) / total,
    })
    assert set(projected["buckets"]) == set(BUCKETS)
    assert sum(projected["buckets"].values()) == sum(bool(v) for v in points.values())
    before = plan["allocation_json"]["before"]
    assert projected["one_way_points_moved"] == sum(max(0, (v or 0) - (before[a] or 0)) for a, v in points.items())
    assert {(cell["step"], cell["shrinkage"]) for cell in report["sensitivity"]} == {
        (step, shrinkage) for step in (0.10, 0.25, 0.50) for shrinkage in (0, 0.25, 0.50)
    }
    assert len(report["sensitivity"]) == 9
    assert all(cell["feasibility"] == "FEASIBLE" and cell["test"]["sharpe"] is not None
               for cell in report["sensitivity"])
    pairs = report["provenance"]["correlation_by_pair"]
    assert (pairs["A|B"]["source"], pairs["A|B"]["value"]) == ("platform", -0.23)
    assert pairs["C|D"]["source"] == "pnl"
    assert pairs["C|D"]["coverage_obs"] == n_train
    assert report["correlation_provenance"]["platform"] == 1

    test_dates = set(manifest["test_dates"])
    for i, row in enumerate(g.pnl[OWNER, "A"]["daily"]):
        if row[0] in test_dates:
            row[1] += 2 + cos(i)
    mutated_snapshot = scenario.capture()
    mutated = scenario.preview(mutated_snapshot, "min_variance")
    assert mutated["snapshot_hash"] != plan["snapshot_hash"]
    assert mutated["comparison_report_json"]["provenance"]["manifest"] == manifest
    assert mutated["allocation_json"]["shortlist"] == plan["allocation_json"]["shortlist"]
    assert mutated["target_state_json"] == plan["target_state_json"]
    assert mutated["plan_hash"] == plan["plan_hash"]
    after_report = mutated["comparison_report_json"]
    assert after_report["proposed"]["train"] == report["proposed"]["train"]
    assert after_report["proposed"]["test"]["sharpe"] != pytest.approx(report["proposed"]["test"]["sharpe"])
    for original_cell, new_cell in zip(report["sensitivity"], after_report["sensitivity"], strict=True):
        assert (new_cell["step"], new_cell["shrinkage"], new_cell["target_state_json"]) == (
            original_cell["step"], original_cell["shrinkage"], original_cell["target_state_json"],
        )
        assert new_cell["target_state_json"] is not None
    updated_bootstrap = after_report["comparisons"]["equal_weight"]["bootstrap"]
    assert (updated_bootstrap["ci_95_low"], updated_bootstrap["ci_95_high"]) != pytest.approx((low, high))
    assert g.patches == []


@pytest.mark.parametrize(("variant", "code"), [
    ("missing", "MISSING_BASELINE_PNL"),
    ("short", "MISSING_BASELINE_PNL"),
    ("intersection", "INSUFFICIENT_COMMON_DATES"),
])
def test_sc003_preview_blocks_missing_baseline_or_short_intersection(scenario, variant, code):
    g = scenario.gateway
    seed_pool(g, held=True)
    if variant == "missing":
        g.pnl.pop((OWNER, "A"))
    elif variant == "short":
        g.pnl[OWNER, "A"]["daily"] = g.pnl[OWNER, "A"]["daily"][:99]
    else:
        for a in ALPHAS:
            g.pnl[OWNER, a]["daily"] = g.pnl[OWNER, a]["daily"][:119]
    plan = scenario.preview(scenario.capture())
    assert plan["status"] == "BLOCKED" and plan["target_state_json"] is None
    issue, = [row for row in plan["allocation_json"]["diagnostics"] if row["code"] == code]
    if variant == "intersection":
        assert (issue["actual"], issue["minimum"]) == (119, 120)
    else:
        assert issue["alpha_ids"] == ["A"]
        assert issue["coverage_by_id"]["A"]["obs_count"] == (0 if variant == "missing" else 99)
    scenario.confirm(plan, status=422, code="PLAN_BLOCKED")
    assert g.patches == []


def test_sc004_bucket_edges_and_code_signature_fallback():
    values = (499, 500, 1000, 2000, 5000, 10000, 20000, 20001, 0, None)
    points = dict(zip("abcdefghij", values, strict=True))
    concentration = analytics.compute_concentration_and_buckets(points, {"a": 499}, points, {})
    assert concentration["buckets"] == dict(zip(BUCKETS, (1, 1, 1, 1, 1, 2, 1), strict=True))
    assert (concentration["zero_count"], concentration["null_count"]) == (1, 1)
    assert concentration["one_way_points_moved"] == sum(value or 0 for value in values[1:])
    evidence = service.eligibility.compute_pairwise_correlations(
        ["X", "Y"], {"X": [1, 1, 1], "Y": [4, 3, 2]}, {},
        {"X": {"code_regular": "rank(close)"}, "Y": {"code_regular": "rank(close)"}}, DATES[100],
    )
    assert evidence["pairs"]["X|Y"]["source"] == "code_signature"
    assert evidence["pairs"]["X|Y"]["value"] == 1
    assert evidence["provenance_counts"]["code_signature"] == 1
    identical = analytics.paired_block_bootstrap_sharpe_diff(np.arange(20), np.arange(20))
    assert (identical["ci_95_low"], identical["ci_95_high"], identical["ci_contains_zero"],
            identical["positive_diff_rate"]) == (0.0, 0.0, True, 0.0)


@pytest.mark.parametrize("action", ["APPLY", "CLEAR"])
@pytest.mark.parametrize("drift", ["points", "eligibility", "rules", "policy", "membership"])
def test_sc005_preflight_refuses_changed_snapshot(scenario, action, drift):
    g = scenario.gateway
    seed_pool(g, held=True)
    plan = scenario.preview(scenario.capture(), method="equal_weight" if action == "APPLY" else None, action=action)
    assert plan["status"] == "SEALED"
    if drift == "points":
        g.update_points("A", 1999)
    elif drift == "eligibility":
        g.rows[OWNER][False]["A"]["writable"] = False
    elif drift == "rules":
        g.rules[OWNER]["total_points"] += 1
    elif drift == "policy":
        scenario.policies(policy("PROTECT", "A"))
    else:
        g.add("new-alpha", None)
    result = scenario.confirm(plan, status=409, code="SNAPSHOT_CHANGED")
    assert result["diagnostics"]
    assert g.patches == []


@pytest.mark.parametrize("key", HASHES)
def test_sc005_confirm_requires_each_hash(scenario, key):
    scenario.gateway.add("A", 100)
    plan = scenario.clear()
    scenario.confirm(plan, hashes={key: "f" * 64}, status=409, code="HASH_MISMATCH")
    assert scenario.gateway.patches == []
    assert scenario.get("/jobs")["items"] == []


@pytest.mark.parametrize(("field", "tampered"), [
    ("config_json", '{"action":"CLEAR","method":null,"policy":{}}'),
    ("target_state_json", '{"A":91}'),
])
def test_sc005_persisted_plan_payload_tampering_is_rejected(scenario, field, tampered):
    scenario.gateway.add("A", 100)
    plan = scenario.clear()
    with scenario.sessions.begin() as db:
        db.execute(update(models.OsmosisPlan).where(models.OsmosisPlan.id == plan["id"]).values({field: tampered}))
    scenario.confirm(plan, status=409, code="HASH_MISMATCH")
    assert scenario.gateway.patches == []


def test_sc005_confirmation_retry_and_concurrent_scope_lock(scenario):
    g = scenario.gateway
    g.add("A", 100)
    plan = scenario.clear()
    competing_plan = scenario.preview(scenario.get(f"/snapshots/{plan['snapshot_id']}"), method=None, action="CLEAR")
    confirmation_id = str(UUID(int=1))
    entering_write, allow_write = Event(), Event()

    def pause():
        entering_write.set()
        assert allow_write.wait(10), "Confirmation write was never released"

    g.before_patch = pause
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(scenario.confirm, plan, confirmation_id)
        try:
            assert entering_write.wait(10), "First confirmation never reached dispatch"
            scenario.confirm(competing_plan, status=409, code="SCOPE_LOCKED")
            assert g.patches == []
        finally:
            allow_write.set()
        applied = result.result(timeout=10)
    assert applied["status"] == "APPLIED" and applied["holds_scope_lock"] is False
    assert scenario.confirm(plan, confirmation_id) == applied
    scenario.confirm(plan, confirmation_id, hashes={"plan_hash": "f" * 64}, status=409, code="HASH_MISMATCH")
    scenario.confirm(competing_plan, confirmation_id, status=409, code="HASH_MISMATCH")
    assert g.patches == [(OWNER, "A", {"osmosisPoints": None})]


def clear_four(scenario):
    for i, alpha_id in enumerate(("A", "B", "C", "D"), start=1):
        scenario.gateway.add(alpha_id, 100 * i)
    return scenario.clear()


@pytest.mark.parametrize(("outcome", "http_status", "code", "retry"), [
    ("RATE_LIMITED", 429, "RATE_LIMITED", 17),
    ("AUTH", 401, "AUTH_REQUIRED", None),
    ("CAPTCHA", 403, "CAPTCHA_REQUIRED", None),
])
def test_sc006_rejection_stops_and_leaves_pending_receipts(scenario, outcome, http_status, code, retry):
    g = scenario.gateway
    plan = clear_four(scenario)
    reply = {"outcome": outcome, "http_status": http_status}
    if retry:
        reply["retry_after"] = str(retry)
    g.patch_failures["B"] = (reply, False)
    job = scenario.confirm(plan)
    assert job["status"] == "PARTIAL_APPLIED" and job["holds_scope_lock"] is True
    assert job["error_code"] == code
    readback = job["readback_state_json"]
    assert readback["complete"] is True and readback["mismatched_ids"] == ["B", "C", "D"]
    assert readback["points_by_id"] == {"A": None, "B": 200, "C": 300, "D": 400}
    assert job["reconciled_at"]
    a, b, c, d = job["receipts"]
    assert [(row["alpha_id"], row["status"]) for row in (a, b, c, d)] == [
        ("A", "CONFIRMED"), ("B", "FAILED"), ("C", "PENDING"), ("D", "PENDING"),
    ]
    assert all(row["sent_at"] and row["response_at"] and row["readback_at"] for row in (a, b))
    assert b["http_status"] == http_status and b["error_code"] == code and b["retry_after_seconds"] == retry
    assert all(row["sent_at"] is None and row["response_at"] is None and row["readback_at"] is None
               for row in (c, d))
    assert g.patches == [(OWNER, alpha_id, {"osmosisPoints": None}) for alpha_id in ("A", "B")]
    path = f"/jobs/{job['id']}"
    if retry:
        assert datetime.fromisoformat(job["retry_not_before"]) == NOW + timedelta(seconds=retry)
        resume = scenario.post(path + "/resume/preview")
        resp = scenario.request(
            "POST", f"/plans/{resume['id']}/confirm", status=503, code="RATE_LIMITED",
            json={**{key: resume[key] for key in HASHES}, "confirmation_id": str(uuid4())},
        )
        assert resp.headers["Retry-After"] == str(retry)
        assert len(g.patches) == 2
        assert scenario.get(path)["holds_scope_lock"] is True
    else:
        assert job["retry_not_before"] is None
    released = scenario.post(path + "/release-lock")
    assert released["status"] == "PARTIAL_APPLIED" and released["holds_scope_lock"] is False
    assert scenario.post(path + "/release-lock") == released
    assert len(g.patches) == 2


@pytest.mark.parametrize("applied_late", [True, False])
def test_sc006_ambiguous_write_reconciles_and_resumes_without_duplicates(scenario, applied_late):
    g = scenario.gateway
    plan = clear_four(scenario)
    ambiguous = requests.Timeout("unknown write result") if applied_late else {"outcome": "UNKNOWN"}
    g.patch_failures["B"] = (ambiguous, False)
    job = scenario.confirm(plan)
    path = f"/jobs/{job['id']}"
    assert job["status"] == "NEEDS_RECONCILE" and job["holds_scope_lock"] is True
    assert job["error_code"] == "AMBIGUOUS_WRITE"
    assert job["reconciled_at"] is None and job["readback_state_json"]["complete"] is True
    assert [row["status"] for row in job["receipts"]] == ["CONFIRMED", "AMBIGUOUS", "PENDING", "PENDING"]
    assert job["receipts"][1]["sent_at"] and job["receipts"][1]["response_at"] is None
    assert [a for _, a, _ in g.patches] == ["A", "B"]
    scenario.post(path + "/release-lock", status=409, code="RECONCILE_REQUIRED")
    scenario.confirm(scenario.clear(), status=409, code="SCOPE_LOCKED")
    if applied_late:
        g.update_points("B", None)
    reconciled = scenario.post(path + "/reconcile", {"assume_settled": True})
    assert reconciled["status"] == "PARTIAL_APPLIED" and reconciled["reconciled_at"]
    assert reconciled["holds_scope_lock"] is True
    receipt = reconciled["receipts"][1]
    assert receipt["status"] == ("CONFIRMED" if applied_late else "FAILED")
    assert receipt["readback_points"] == (None if applied_late else 200)
    assert receipt["error_code"] == (None if applied_late else "UNAPPLIED_AFTER_SETTLE")
    assert receipt["resolved_at"] and len(g.patches) == 2
    resume = scenario.post(path + "/resume/preview")
    remaining = ["C", "D"] if applied_late else ["B", "C", "D"]
    assert resume["action"] == "RESUME" and resume["status"] == "SEALED"
    assert [row["alpha_id"] for row in resume["allocation_json"]["changes"]] == remaining
    applied = scenario.confirm(resume)
    assert applied["parent_job_id"] == job["id"]
    assert applied["status"] == "APPLIED" and applied["holds_scope_lock"] is False
    assert scenario.get(path)["holds_scope_lock"] is False
    assert applied["readback_state_json"]["points_by_id"] == dict.fromkeys("ABCD")
    assert [a for _, a, _ in g.patches] == ["A", "B", *remaining]
    assert all(row["status"] == "CONFIRMED" for row in applied["receipts"])


@pytest.mark.parametrize("missing", [True, False])
def test_sc006_acknowledged_write_requires_complete_matching_readback(scenario, missing):
    g = scenario.gateway
    g.add("A", 42)
    plan = scenario.clear()
    if missing:
        g.hide_points_after = "A"
    else:
        g.patch_failures["A"] = ({"outcome": "2XX", "http_status": 200}, False)
    job = scenario.confirm(plan)
    assert job["status"] == "NEEDS_RECONCILE" and job["holds_scope_lock"] is True
    assert job["readback_state_json"]["complete"] is not missing
    assert job["readback_state_json"]["missing_ids"] == (["A"] if missing else [])
    assert job["readback_state_json"]["mismatched_ids"] == ([] if missing else ["A"])
    row, = job["receipts"]
    assert (row["status"], row["error_code"], row["http_status"]) == (
        "AMBIGUOUS", "READBACK_MISSING" if missing else "READBACK_MISMATCH", 200,
    )
    assert g.patches == [(OWNER, "A", {"osmosisPoints": None})]


def test_sc007_clear_patches_native_null_including_zero_and_respects_protection(scenario):
    g = scenario.gateway
    for alpha_id, points, fields in (
        ("positive", 300, {}), ("zero", 0, {}), ("native-null", None, {}),
        ("protected", 153, {}), ("unwritable", 70, {"writable": False}),
    ):
        g.add(alpha_id, points, **fields)
    scenario.policies(policy("PROTECT", "protected"))
    plan = scenario.clear()
    assert plan["action"] == "CLEAR" and plan["allocation_json"]["protected_ids"] == ["protected"]
    assert g.patches == []
    job = scenario.confirm(plan)
    assert job["status"] == "APPLIED"
    assert g.patches == [(OWNER, a, {"osmosisPoints": None}) for a in ("positive", "zero")]
    assert job["readback_state_json"]["points_by_id"] == {
        "positive": None, "zero": None, "native-null": None, "protected": 153, "unwritable": 70,
    }
    assert all(row["status"] == "MATCH" for row in job["diff"])
    assert [row["before_points"] for row in job["receipts"]] == [300, 0]
    assert all(row["status"] == "CONFIRMED" and row["readback_at"] for row in job["receipts"])


@pytest.mark.parametrize("partial", [True, False])
def test_sc007_rollback_restores_exact_before_after_apply(scenario, partial):
    g = scenario.gateway
    seed_pool(g, held=True)
    g.update_points("A", None)
    before = g.current_points()
    plan = scenario.preview(scenario.capture(), step=1)
    changes = [row["alpha_id"] for row in plan["allocation_json"]["changes"]]
    assert changes == ["B", "C", "D", "E", "A", "S"] and plan["target_state_json"]["A"] > 0
    if partial:
        g.patch_failures["S"] = ({"outcome": "AUTH", "http_status": 401}, False)
    patch_markers = []
    g.before_patch = lambda: patch_markers.append((len(g.reads), sum(p or 0 for p in g.current_points().values())))

    def assert_reduction_readback(first_increase, plan):
        read_count, live_total = patch_markers[first_increase]
        reads = g.reads[patch_markers[first_increase - 1][0]:read_count]
        assert [key for _, name, key in reads if name == "scan"] == [(SCOPE, False), (SCOPE, True)]
        assert any(name == "rules" for _, name, _ in reads)
        assert live_total == plan["allocation_json"]["total_after_reductions"]

    job = scenario.confirm(plan)
    assert job["status"] == ("PARTIAL_APPLIED" if partial else "APPLIED")
    assert [a for _, a, _ in g.patches] == changes
    assert_reduction_readback(4, plan)
    changed = [a for a in changes if g.current_points()[a] != before[a]]
    assert changed == (changes[:-1] if partial else changes)
    assert "A" in changed and any(before[a] > 0 for a in changed if a != "A")
    patch_count = len(g.patches)
    rollback = scenario.post(f"/jobs/{job['id']}/rollback/preview")
    assert rollback["action"] == "ROLLBACK" and rollback["target_state_json"] == before
    assert len(g.patches) == patch_count
    restored = scenario.confirm(rollback)
    assert restored["status"] == "APPLIED" and restored["holds_scope_lock"] is False
    assert restored["readback_state_json"]["points_by_id"] == g.current_points() == before
    rollback_order = ["A", *([] if partial else ["S"]), "B", "C", "D", "E"]
    assert g.patches[patch_count:] == [(OWNER, a, {"osmosisPoints": before[a]}) for a in rollback_order]
    assert_reduction_readback(patch_count + (1 if partial else 2), rollback)


def test_sc007_rollback_refuses_unverified_zero_write(scenario):
    g = scenario.gateway
    g.add("zero", 0)
    job = scenario.confirm(scenario.clear())
    assert job["status"] == "APPLIED"
    plan = scenario.post(f"/jobs/{job['id']}/rollback/preview")
    assert plan["status"] == "BLOCKED" and plan["target_state_json"] is None
    diagnostic, = plan["allocation_json"]["diagnostics"]
    assert (diagnostic["code"], diagnostic["alpha_id"], diagnostic["reason"]) == (
        "ROLLBACK_UNSUPPORTED", "zero", "ZERO_WRITE_UNVERIFIED",
    )
    scenario.confirm(plan, status=422, code="PLAN_BLOCKED")
    assert g.patches == [(OWNER, "zero", {"osmosisPoints": None})]


def test_sc008_keyset_exports_formula_escaping_and_account_matched_dossiers(scenario):
    g = scenario.gateway
    formulas = {prefix + token + "payload" for prefix in ("", "  ") for token in ("=", "+", "-", "@", "\t", "\r")}
    for alpha_id in sorted(formulas | {"a/verified", "foreign-only", "unverified"}):
        g.add(alpha_id, 0 if alpha_id == "a/verified" else 100)
    original = scenario.confirm(scenario.clear())
    assert original["status"] == "APPLIED"
    with scenario.sessions.begin() as db:
        for account, alpha_id, kind in (
            (OWNER, "a/verified", "ALPHA_BOUND"), (OTHER, "foreign-only", "ALPHA_BOUND"),
            (OWNER, "unverified", "DOSSIER_LINKED"),
        ):
            db.add(models.AlphaObservation(
                id=str(uuid4()), account_id=account, event_key=alpha_id, dossier_key=alpha_id,
                alpha_id=alpha_id, event=kind, source="fixture", is_slice="{}", evidence="{}",
                recorded_at=NOW.replace(tzinfo=None),
            ))
    scenario.clock.now += timedelta(seconds=1)
    g.add("pending-alpha", 5)
    g.add("failed-alpha", 4)
    g.patch_failures["failed-alpha"] = ({"outcome": "AUTH", "http_status": 401}, False)
    partial = scenario.confirm(scenario.clear())
    assert partial["status"] == "PARTIAL_APPLIED"
    # A distinct action supplies rows that must be excluded by the history filter.
    rollback = scenario.post(f"/jobs/{original['id']}/rollback/preview")
    assert rollback["action"] == "ROLLBACK"
    filters = {"scope_key": SCOPE, "action": "CLEAR", "date_from": NOW.isoformat()}
    page = scenario.get("/history", params={**filters, "limit": 3})
    first_cursor = page["next_cursor"]
    assert first_cursor
    scenario.get("/history", params={**filters, "status": "CONFIRMED", "cursor": first_cursor},
                 status=400, code="INVALID_REQUEST")
    rows = list(page["items"])
    while page["next_cursor"]:
        page = scenario.get("/history", params={**filters, "limit": 3, "cursor": page["next_cursor"]})
        assert page["items"]
        rows.extend(page["items"])
        assert len(rows) <= len(formulas) + 9, "Cursor returned duplicate rows"
    assert len(rows) == len(formulas) + 9
    assert len({row["id"] for row in rows}) == len(rows)
    assert len({row["created_at"] for row in rows}) == 2
    assert rows == sorted(rows, key=lambda row: (-datetime.fromisoformat(row["created_at"]).timestamp(), row["id"]))
    assert {row["plan_id"] for row in rows} == {original["plan_id"], partial["plan_id"]}
    exported = scenario.get("/history/export", params={**filters, "format": "json"})
    assert exported == {"items": rows}
    csv_response = scenario.request("GET", "/history/export", params={**filters, "format": "csv"})
    assert csv_response.content.startswith(b"\xef\xbb\xbf")
    assert csv_response.content.endswith(b"\r\n") and csv_response.content.count(b"\r\n") == len(rows) + 1
    csv_rows = list(csv.DictReader(io.StringIO(csv_response.content.decode("utf-8-sig"), newline="")))
    assert len(csv_rows) == len(rows)
    for actual, expected in zip(csv_rows, rows, strict=True):
        rendered = {key: "" if value is None else str(value) for key, value in expected.items()}
        if expected["alpha_id"] in formulas:
            rendered["alpha_id"] = "'" + rendered["alpha_id"]
        assert actual == rendered
    by_alpha = {row["alpha_id"]: row for row in rows if row["alpha_id"] is not None}
    verified = by_alpha["a/verified"]
    assert type(verified["before_points"]) is int and verified["before_points"] == 0 and verified["before_present"]
    assert verified["target_points"] is None and verified["target_present"] is True
    assert verified["readback_points"] is None and verified["readback_present"] is True
    pending = by_alpha["pending-alpha"]
    assert pending["status"] == "PENDING" and pending["readback_points"] is None and pending["readback_present"] is False
    assert verified["dossier_url"] == "/results?source=all&alpha=a%2Fverified"
    assert all(row["dossier_url"] is None for row in rows if row["id"] != verified["id"])

    scenario.select(OTHER)
    scenario.get("/history", params={**filters, "cursor": first_cursor}, status=400, code="INVALID_REQUEST")
    assert scenario.get("/history", params=filters)["items"] == []
    g.add("a/verified", 6)
    g.add("foreign-only", 5)
    assert scenario.confirm(scenario.clear())["status"] == "APPLIED"
    other_rows = scenario.get("/history", params=filters)["items"]
    assert {row["alpha_id"]: row["dossier_url"] for row in other_rows if row["alpha_id"]} == {
        "a/verified": None, "foreign-only": "/results?source=all&alpha=foreign-only",
    }
