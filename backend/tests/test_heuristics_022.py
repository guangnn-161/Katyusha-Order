import csv
import io
import json
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import base, models as M
from app.heuristics import service
from app.modules.heuristics import router

API = "/api/heuristics"
OWNER = "fixture-owner"
OTHER = "fixture-other"
PROFILE = {
    "instrument": "EQUITY", "region": "USA", "universe": "TOP3000",
    "delay": 1, "neutralization": "INDUSTRY", "settings": {},
}
TRAIN, VALIDATION, FINAL = [
    [f"2025-{month:02d}-{day:02d}" for day in range(1, 9)]
    for month in (1, 2, 3)
]
TABLES = (
    M.ResearchStudy, M.ResearchArm, M.ResearchCandidate, M.AlphaObservation,
    M.AlphaWatchlist, M.CorrelationRecheckJob, M.SimResult, M.SearchRun, M.SearchTrial,
)
FIELDS = {
    "close": {"field_type": "MATRIX", "dataset": "prices"},
    "volume": {"field_type": "MATRIX", "dataset": "prices"},
    "open": {"field_type": "MATRIX", "dataset": "prices"},
    "foreign_field": {"field_type": "MATRIX", "dataset": "foreign"},
    "vector_field": {"field_type": "VECTOR", "dataset": "prices"},
}
PASS_CHECKS = {name: {"result": "PASS"} for name in (
    "LOW_SHARPE", "LOW_FITNESS", "LOW_TURNOVER", "HIGH_TURNOVER",
    "CONCENTRATED_WEIGHT", "LOW_SUB_UNIVERSE_SHARPE", "PROD_CORRELATION", "SELF_CORRELATION",
)}


def points(dates, values=(2, 1, 3, 2, 4, 1, 2, 3)):
    return [{"date": day, "pnl": value} for day, value in zip(dates, values, strict=True)]


def probe(term_id, expression, field, *, profile=PROFILE, dataset="prices",
          label="CLEAN", dates=TRAIN, values=(2, 1, 3, 2, 4, 1, 2, 3)):
    return {
        "account_id": OWNER, "term_id": term_id, "expression": expression,
        "profile": profile, "dataset": dataset, "field": field, "pnl": points(dates, values),
        "provenance": {
            "source": "memetic", "generation": 1, "label": label,
            "source_run_id": "generation-one", "source_ref": f"alpha-{term_id}",
            "evidence_window": {"start": TRAIN[0], "end": TRAIN[-1]},
        },
    }


def arm(arm_id, mode, **kwargs):
    return {"arm_id": arm_id, "mode": mode, "seed": 41, **kwargs}


def json_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def assert_final_absent(value):
    if isinstance(value, dict):
        assert "final_is" not in value
        for child in value.values():
            assert_final_absent(child)
    elif isinstance(value, list):
        for child in value:
            assert_final_absent(child)


def body(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


class Evaluator:
    def __init__(self, score=None, *, no_final=(), final_shift=0, feedback=True):
        self.score = score or (lambda expression: 1.0)
        self.no_final = set(no_final)
        self.final_shift = final_shift
        self.feedback = feedback
        self.calls = []

    def evaluate(self, expression, settings, phase, dates):
        assert phase in {"train", "validation"}
        assert dates == (TRAIN if phase == "train" else VALIDATION)
        self.calls.append((expression, phase))
        score = self.score(expression)
        aggregate = {"sharpe": 100 + self.final_shift, "fitness": 90 + self.final_shift}
        result = {"full_is": aggregate, "metrics": aggregate}
        if self.feedback and score is not None:
            result[phase] = {"pnl": points(dates), "score": score, "fitness": score}
        if expression not in self.no_final:
            covered = FINAL[:3] if self.final_shift else FINAL
            result["final_is"] = {
                "pnl": points(covered, tuple(self.final_shift + i for i in range(len(covered)))),
                "coverage": {"start": covered[0], "end": covered[-1], "days": len(covered)},
            }
        return result


class Brain:
    def __init__(self, *, ambiguous=(), pending=(), failed=(), final_values=None):
        self.ambiguous = set(ambiguous)
        self.pending = set(pending)
        self.failed = set(failed)
        self.final_values = final_values or {}
        self.sent = []
        self.polled = []

    def complete(self, request):
        expression = request["expression"]
        checks = {**PASS_CHECKS}
        if expression in self.pending:
            checks["PROD_CORRELATION"] = {"result": "PENDING"}
        if expression in self.failed:
            checks["PROD_CORRELATION"] = {"result": "FAIL"}
        reply = {
            "candidate_id": request["candidate_id"], "child_index": request["child_index"],
            "state": "COMPLETE", "verified": True,
            "alpha_id": f"alpha-{request['candidate_id']}",
            "child_id": f"child-{request['candidate_id']}",
            "validation": {"checks": checks},
        }
        if expression in self.final_values:
            reply["final_is"] = {"pnl": points(FINAL, self.final_values[expression])}
        return reply

    def submit_batch(self, requests):
        self.sent.extend(requests)
        return {"children": [
            {"candidate_id": req["candidate_id"], "headers": {"Retry-After": "30"}}
            if req["expression"] in self.ambiguous else self.complete(req)
            for req in requests
        ]}

    def reconcile(self, request):
        self.polled.append(request)
        return self.complete(request)


class Harness:
    def __init__(self, client, app, sessions, clock):
        self.client = client
        self.app = app
        self.sessions = sessions
        self.clock = clock

    def setup(self, probes, *, evaluator=None, brain=None, evolution=None, profile=PROFILE):
        self.app.state.heuristics_fixture_probes = probes
        self.app.state.heuristics_catalog = service.guard.default_catalog_snapshot(profile, fields=FIELDS)
        self.catalog_version = self.app.state.heuristics_catalog.version
        self.app.state.heuristics_offline_evaluator = evaluator or Evaluator()
        self.app.state.heuristics_brain_provider = brain or Brain()
        self.app.state.memetic_runtime.run_evolution = evolution
        return self.app.state.heuristics_offline_evaluator, self.app.state.heuristics_brain_provider

    def preview(self, probes, arms, *, live=False, profile=PROFILE, status=201, **kwargs):
        listing = body(self.client.get(f"{API}/probes", params={
            key: profile[key] for key in service.PROFILE_KEYS
        }))
        schedule = {
            phase: {"start": dates[0], "end": dates[-1]}
            for phase, dates in (("train", TRAIN), ("validation", VALIDATION), ("final_is", FINAL))
        }
        schedule["send_batches"] = []
        payload = {
            "study_type": "ab" if len(arms) == 2 else "single",
            "execution": "live" if live else "offline", "profile": profile, "arms": arms,
            "catalog_snapshot_id": listing["catalog_snapshot_id"],
            "term_snapshot_id": listing["term_snapshot_id"], "term_ids": [p["term_id"] for p in probes],
            "selection_rule": "validation_sharpe", "schedule": schedule, "min_pnl_days": 4,
            "local_eval_cap": 24, "shortlist_cap": 12,
        }
        if len(arms) == 2:
            payload.update(baseline_arm_id=arms[0]["arm_id"], comparison_factor="SEARCH_METHOD")
        payload.update(kwargs)
        return body(self.client.post(f"{API}/studies/preview", json=payload), status)

    def confirm(self, preview, *, live=False, status=None, **kwargs):
        return body(self.client.post(f"{API}/studies", json={
            "preview_id": preview["preview_id"], "digest": preview["digest"],
            "confirmed_live": live, **kwargs,
        }), status or (202 if live else 201))

    def get(self, study, action="", **params):
        return body(self.client.get(f"{API}/studies/{study['study_id']}{action}", params=params))

    def post(self, study, action):
        return body(self.client.post(f"{API}/studies/{study['study_id']}/{action}"))

    @contextmanager
    def fresh_database(self):
        current = self.sessions.kw["bind"]
        engine = sqlite_engine()
        self.sessions.configure(bind=engine)
        try:
            yield
        finally:
            self.sessions.configure(bind=current)
            engine.dispose()

    def records(self, model, study):
        with self.sessions() as db:
            return list(db.scalars(select(model).filter_by(study_id=study["study_id"])
                                   .order_by(model.id)))


def sqlite_engine():
    engine = create_engine("sqlite://", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    M.ResearchStudy.metadata.create_all(engine, tables=[model.__table__ for model in TABLES])
    return engine


@pytest.fixture
def lab(monkeypatch):
    engine = sqlite_engine()
    sessions = sessionmaker(bind=engine, expire_on_commit=False)

    @contextmanager
    def db_session():
        with sessions() as session:
            yield session

    clock = SimpleNamespace(now=datetime(2026, 12, 16, 2, 0))
    ids = iter(range(1, 100_000))
    monkeypatch.setattr(base, "db_session", db_session)
    monkeypatch.setattr(service, "_now", lambda: clock.now)
    monkeypatch.setattr(service, "uuid4", lambda: UUID(int=next(ids)))
    app = FastAPI()
    app.include_router(router)
    runtime = SimpleNamespace(scope=SimpleNamespace(account=OWNER, windows_user="fixture-operator"),
                              verified=True, brain_session_verified=True)
    runtime.verify = lambda: runtime.verified
    app.state.memetic_runtime = runtime
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield Harness(client, app, sessions, clock)
    engine.dispose()


@pytest.fixture
def vns_probes():
    return [
        probe("close-seed", "ts_mean(close, 5)", "close"),
        probe("volume-seed", "ts_mean(volume, 5)", "volume"),
    ]


def vns_score(expression):
    if expression.startswith("ts_mean(close,") and expression != "ts_mean(close, 5)":
        return 8.0
    return 1.0


def candidate_by_expression(study):
    return {candidate["expression"]: candidate for candidate in study["candidates"]}


def decisions_by_arm(study):
    return {info["arm_id"]: info for info in study["arms"]}


def test_t008_probe_profile_preview_and_account_isolation(lab, vns_probes):
    exposed = probe("exposed", "ts_mean(open, 5)", "open", label="FINAL_EXPOSED")
    wrong = probe("wrong", "ts_mean(open, 5)", "open", profile={**PROFILE, "instrument": "FUTURES"})
    old = probe("old", "ts_mean(open, 5)", "open")
    old["provenance"]["generation"] = 2
    another_owner = {**vns_probes[0], "term_id": "other-account", "account_id": OTHER}
    evaluator, brain = lab.setup([*vns_probes, exposed, wrong, old, another_owner])
    query = {key: value for key, value in PROFILE.items() if key != "settings"}
    query.update(dataset="prices", min_pnl_days=4)
    runtime = lab.app.state.memetic_runtime
    runtime.verified = False
    denied = body(lab.client.get(f"{API}/probes", params=query), 401)
    assert denied["code"] == "session_required"
    runtime.verified = True

    probes = body(lab.client.get(f"{API}/probes", params=query))
    assert {item["term_id"] for item in probes["items"]} == {"close-seed", "volume-seed", "exposed"}
    assert all(item["profile"] == PROFILE for item in probes["items"])
    assert any("single-family" in warning.lower() for warning in probes["warnings"])
    assert any("exposed" in warning.lower() and "final" in warning.lower() for warning in probes["warnings"])

    lab.app.state.heuristics_catalog = None
    preview = lab.preview(vns_probes, [arm("vns", "vns")])
    assert len(bytes.fromhex(preview["digest"])) == 32
    assert preview["budget"]["brain_sim_cap"] == preview["budget"]["total_brain_sim_cap"] == 0
    policy = preview["policies"]["vns"]
    assert policy["neighborhood_order"][0] == "numeric_parameter"
    assert "term_replace" in policy["neighborhood_order"]
    assert all(policy["group_caps"][group] > 0 for group in policy["neighborhood_order"])
    assert policy["switch_criterion"] and policy["restart_rule"]
    assert not evaluator.calls and not brain.sent
    assert lab.confirm(preview, digest="0" * 64, status=409)["code"] == "DIGEST_MISMATCH"

    runtime.scope.account = OTHER
    url = f"{API}/studies/{preview['study_id']}"
    assert body(lab.client.get(url), 404)["code"] == "STUDY_NOT_FOUND"
    assert body(lab.client.get(f"{url}/export", params={"format": "json"}), 404)["code"] == "STUDY_NOT_FOUND"
    assert not evaluator.calls and not brain.sent


def test_t008_vns_switches_groups_and_filters_invalid_proposals(lab, vns_probes, monkeypatch):
    invalid = {
        "rank(vector_field)": {},
        "unknown_test_operator(close)": {},
        "rank(close)": {"region": "KOR"},
    }
    real_vns = service._run_vns

    def with_invalid_proposals(*args):
        result = real_vns(*args)
        result.candidates.extend(
            {"expression": expression, "settings": settings, "origin_term_ids": ["close-seed"],
             "direction": "test-invalid"}
            for expression, settings in invalid.items()
        )
        return result

    monkeypatch.setattr(service, "_run_vns", with_invalid_proposals)
    evaluator, brain = lab.setup(vns_probes, evaluator=Evaluator(vns_score))
    study = lab.confirm(lab.preview(vns_probes, [arm("vns", "vns")]))
    by_expr = candidate_by_expression(study)
    assert {expression for expression, _ in evaluator.calls}.isdisjoint(invalid)
    assert not brain.sent
    assert all(by_expr[expression]["status"] == "excluded" for expression in invalid)
    assert by_expr["rank(close)"]["reason"] == "PROFILE_MISMATCH"
    assert len({by_expr[expression]["reason"] for expression in invalid}) == 3

    rows = lab.records(M.ResearchCandidate, study)
    lineage = {row.expression: json.loads(row.lineage) for row in rows if row.decision == "ELIGIBLE"}
    assert any(vns_score(expr) == 8.0 for expr in lineage)
    assert any("volume-seed" in item.get("origin_term_ids", []) and item.get("group") == "term_replace"
               for item in lineage.values())
    locked = lab.post(study, "lock-shortlist")
    selected = [item for info in locked["arms"] for item in info["shortlist"]]
    assert selected
    for item in selected:
        candidate = next(row for row in locked["candidates"] if row["candidate_id"] == item["candidate_id"])
        origin = lineage[candidate["expression"]]
        assert set(origin["origin_term_ids"]) <= {p["term_id"] for p in vns_probes}
        assert origin["origin_term_ids"]
        if origin["group"] == "seed":
            assert not origin["changes"]
            assert any(probe["expression"] == candidate["expression"] for probe in vns_probes)
        else:
            assert origin["changes"]


def proposals(expressions, terms):
    return [
        {"expression": expression, "origin_term_ids": [terms[0]["term_id"]],
         "parent_refs": [terms[0]["source_probe_id"]]}
        for expression in expressions
    ]


def stub_ab(lab, monkeypatch, probes, *, control, treatment, evaluator=None, brain=None):
    def vns(terms, *_args):
        return SimpleNamespace(candidates=proposals(control, terms), checkpoint={}, decisions=[])

    monkeypatch.setattr(service, "_run_vns", vns)
    return lab.setup(probes, evaluator=evaluator, brain=brain, profile=probes[0]["profile"],
                     evolution=lambda probe_terms: proposals(treatment, probe_terms))


def initiate_ab(lab, probes, *, live=False, **kwargs):
    return lab.confirm(lab.preview(
        probes, [arm("control", "vns"), arm("treatment", "evolution")],
        live=live, profile=probes[0]["profile"], **kwargs,
    ), live=live)


def assert_caps(study):
    ledger = study["ledger"]
    assert ledger["alpha_slots_allocated"] <= ledger["caps"]["total_brain_sim_cap"]
    for info in study["arms"]:
        assert info["brain_slots_allocated"] <= ledger["caps"]["brain_sim_cap"]


def test_t014_ab_ledger_retry_resume_and_exports(lab, vns_probes, monkeypatch):
    shared = "rank(close)"
    reused = "rank(volume)"
    ambiguous = "ts_rank(close, 7)"
    pending = "ts_delta(close, 9)"

    lab.setup(vns_probes, evolution=lambda probe_terms: proposals([reused], probe_terms))
    prior = lab.confirm(lab.preview(vns_probes, [arm("prior", "evolution")],
                                    live=True, brain_sim_cap=1), live=True)
    assert prior["ledger"]["fresh_received"] == 1
    old_alpha = candidate_by_expression(prior)[reused]["alpha_id"]
    assert old_alpha

    evaluator, brain = stub_ab(
        lab, monkeypatch, vns_probes, control=[shared, ambiguous],
        treatment=[shared, reused, pending, "=SUM(A1)", "+expr"],
        evaluator=Evaluator(no_final={ambiguous, pending}),
        brain=Brain(ambiguous={ambiguous}, pending={pending}),
    )
    study = initiate_ab(lab, vns_probes, live=True, brain_sim_cap=2)
    assert study["status"] == "reconciling"
    assert not study["exploratory"]
    assert Counter(req["expression"] for req in brain.sent) == {shared: 1, ambiguous: 1, pending: 1}
    assert {expr for expr, _ in evaluator.calls}.isdisjoint({"=SUM(A1)", "+expr"})
    assert_final_absent(lab.get(study))
    assert_final_absent(lab.get(study, "/export", format="json"))
    pre_csv = lab.client.get(f"{API}/studies/{study['study_id']}/export", params={"format": "csv"})
    assert pre_csv.status_code == 200
    assert b"final_is" not in pre_csv.content

    sent = list(brain.sent)
    lab.post(study, "pause")
    assert lab.post(study, "reconcile")["ledger"]["reconciling"] == 1
    assert not brain.polled
    assert lab.post(study, "resume")["status"] == "reconciling"
    assert brain.sent == sent

    locked = lab.post(study, "lock-shortlist")
    assert locked["shortlist_locked"]
    ledger = locked["ledger"]
    assert {key: ledger[key] for key in (
        "fresh_received", "shared", "reused", "pending", "reconciling", "alpha_slots_allocated", "batches_sent",
    )} == dict(fresh_received=2, shared=1, reused=1, pending=1, reconciling=1,
                alpha_slots_allocated=3, batches_sent=2)
    assert locked["provisional"] and locked["comparison"]["provisional"]
    assert locked["comparison"]["fresh_received_total"] == 2
    with lab.sessions() as db:
        assert db.get(M.ResearchStudy, study["study_id"]).design == "CONTROLLED_AB"
    assert locked["pilot_gate"]["decision"] == "insufficient_data"
    candidates = candidate_by_expression(locked)
    shared_id = candidates[shared]["candidate_id"]
    assert candidates[shared]["status"] == "pass"
    assert candidates[reused]["alpha_id"] == old_alpha
    assert candidates[pending]["status"] == "pending"
    assert candidates[ambiguous]["status"] == "reconciling"
    for expression in (ambiguous, pending):
        final = candidates[expression]["metrics"]["final_is"]
        assert final["coverage"]["days"] == 0 and final["sharpe"] is None
    assert candidates[shared]["metrics"]["final_is"]["coverage"]["days"] == len(FINAL)
    for info in locked["arms"]:
        assert shared_id in {item["candidate_id"] for item in info["shortlist"]}
    entries = {entry["candidate_id"]: entry for entry in ledger["entries"]}
    assert sum(entry["candidate_id"] == shared_id for entry in ledger["entries"]) == 1
    assert entries[shared_id]["fresh_credit_by_arm"] == {"control": 0.5, "treatment": 0.5}
    assert entries[shared_id]["fresh_pass_credit_by_arm"] == {"control": 0.5, "treatment": 0.5}
    reuse_entry = entries[candidates[reused]["candidate_id"]]
    assert reuse_entry["reused_from_study_id"] == prior["study_id"]
    assert all(credit == 0 for credit in reuse_entry["fresh_credit_by_arm"].values())
    assert_caps(locked)

    response = lab.client.get(f"{API}/studies/{study['study_id']}/export", params={"format": "csv"})
    assert response.status_code == 200
    assert response.content.startswith(b"\xef\xbb\xbf")
    rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert {row["expression"] for row in rows} >= {"'=SUM(A1)", "'+expr"}
    assert {(row["arm_id"], row["fresh_credit"], row["fresh_pass_credit"])
            for row in rows if row["candidate_id"] == shared_id} == {
                ("control", "0.5", "0.5"), ("treatment", "0.5", "0.5"),
            }
    filtered = lab.get(study, "/export", format="json", arm_id="treatment",
                       status="pass", kind="REGULAR", q="rank(close)")
    assert filtered == {"study_id": study["study_id"], "rows": [
        {"arm_id": "treatment", "candidate": candidates[shared], "accounting": [entries[shared_id]]},
    ]}

    assert lab.post(study, "pause")["paused"]
    lab.clock.now += timedelta(seconds=29)
    waiting = lab.post(study, "reconcile")
    assert waiting["ledger"]["reconciling"] == 1 and not brain.polled
    lab.clock.now += timedelta(seconds=1)
    reconciled = lab.post(study, "reconcile")
    assert [req["expression"] for req in brain.polled] == [ambiguous]
    assert reconciled["paused"] and reconciled["ledger"]["reconciling"] == 0
    assert reconciled["ledger"]["fresh_received"] == 3
    resumed = lab.post(study, "resume")
    assert not resumed["paused"]
    assert brain.sent == sent
    assert resumed["ledger"] == reconciled["ledger"]
    assert_caps(resumed)


def development_snapshot(lab, study):
    arms = lab.records(M.ResearchArm, study)
    pool = lab.records(M.ResearchCandidate, study)
    candidates = {row.id: row.expression for row in pool}
    checkpoints = [json.loads(row.checkpoint) for row in arms]
    for checkpoint in checkpoints:
        checkpoint.get("generator", {}).pop("local_eval_ms", None)
    lineage = [json.loads(row.lineage) for row in pool]
    for evidence in lineage:
        evidence.pop("provider_child_id", None)
    return json_bytes({
        "pool": [(row.expression, row.candidate_key, row.settings, evidence, row.decision)
                 for row, evidence in zip(pool, lineage, strict=True)],
        "allocation": checkpoints,
        "shortlist": [[(entry["rank"], candidates[entry["candidate_id"]])
                       for entry in json.loads(row.shortlist)] for row in arms],
        "shortlist_hashes": [row.shortlist_hash for row in arms],
        "submittable_expressions": sorted(
            (candidate["arm_ids"], candidate["expression"])
            for candidate in study["candidates"] if candidate["status"] == "pass"
        ),
    })


@pytest.mark.parametrize("label", ["FINAL_EXPOSED", "UNVERIFIED"])
def test_t014_exposed_or_unverified_provenance_is_exploratory(lab, vns_probes, label):
    contaminated = [{**vns_probes[0], "provenance": {**vns_probes[0]["provenance"], "label": label}},
                    vns_probes[1]]
    lab.setup(contaminated)
    preview = lab.preview(contaminated, [arm("vns", "vns")])
    assert preview["exploratory"] is True
    assert any(label in warning for warning in preview["warnings"])
    assert preview["source_terms"][0]["term_id"] == contaminated[0]["term_id"]


def test_t014_final_mutations_leave_development_and_submissions_byte_identical(lab, vns_probes):
    snapshots, coverage, sharpe = [], [], []
    for shift in (0, 500):
        with lab.fresh_database():
            _, brain = lab.setup(vns_probes, evaluator=Evaluator(vns_score, final_shift=shift))
            study = initiate_ab(lab, vns_probes, live=True, brain_sim_cap=3, shortlist_cap=2)
            assert_final_absent(lab.get(study))
            assert_final_absent(lab.get(study, "/export", format="json"))
            locked = lab.post(study, "lock-shortlist")
            sent_expressions = [request["expression"] for request in brain.sent]
            snapshots.append((development_snapshot(lab, locked), json_bytes(sent_expressions)))
            passed = [candidate for candidate in locked["candidates"] if candidate["status"] == "pass"]
            assert sent_expressions and passed
            coverage.append({candidate["metrics"]["final_is"]["coverage"]["days"] for candidate in passed})
            sharpe.append({candidate["metrics"]["final_is"]["sharpe"] for candidate in passed})
    assert coverage == [{len(FINAL)}, {3}]
    assert sharpe[0] != sharpe[1]
    first, second = (json.loads(snapshot[0]) for snapshot in snapshots)
    for key in first:
        assert first[key] == second[key], key
    assert snapshots[0] == snapshots[1]


def test_t014_zero_fresh_denominator_is_null(lab, vns_probes):
    lab.setup(vns_probes)
    study = lab.post(initiate_ab(lab, vns_probes), "lock-shortlist")
    assert not study["ledger"]["fresh_received"]
    assert all(row["pass_per_100_fresh"] is None for row in study["comparison"]["rows"])
    assert study["pilot_gate"]["decision"] == "not_run"


@pytest.mark.parametrize("second_scope", ["improved", "pending", "worse_final", "unequal", "no_uplift"])
def test_t014_pilot_requires_two_verified_improving_equal_budget_scopes(
    lab, vns_probes, monkeypatch, second_scope,
):
    control = ["rank(close)", "rank(volume)"]
    treatment = ["ts_rank(close, 7)", "ts_rank(volume, 7)"]
    normal = (2, 1, 3, 2, 4, 1, 2, 3)
    lower = (-2, -1, -3, -2, -4, -1, -2, -3)

    def run_scope(probes, case):
        finals = {expression: normal for expression in control + treatment}
        failed = {control[-1]}
        if case == "worse_final":
            finals.update(dict.fromkeys(treatment, lower))
        if case == "no_uplift":
            failed.add(treatment[-1])
        brain = Brain(pending={treatment[-1]} if case == "pending" else (),
                      failed=failed, final_values=finals)
        stub_ab(lab, monkeypatch, probes, control=control, treatment=treatment,
                evaluator=Evaluator(no_final=control + treatment), brain=brain)
        kwargs = {}
        if case == "unequal":
            send_batches = [
                {"arm_id": "control", "batch": 1, "max_alphas": 2},
                {"arm_id": "treatment", "batch": 1, "max_alphas": 1},
            ]
            kwargs["schedule"] = {
                "train": {"start": TRAIN[0], "end": TRAIN[-1]},
                "validation": {"start": VALIDATION[0], "end": VALIDATION[-1]},
                "final_is": {"start": FINAL[0], "end": FINAL[-1]},
                "send_batches": send_batches,
            }
        return lab.post(initiate_ab(lab, probes, live=True, brain_sim_cap=2,
                                    pilot_sharpe_tolerance=0.05, **kwargs), "lock-shortlist")

    first = run_scope(vns_probes, "improved")
    assert first["pilot_gate"]["decision"] == "insufficient_data"
    assert not first["provisional"]

    second_probes = [
        {**term, "term_id": f"second-{term['term_id']}", "expression": expression, "field": field}
        for term, expression, field in zip(vns_probes, ("rank(open)", "rank(volume)"), ("open", "volume"))
    ]
    # A different locked profile creates a second verified scope without reusing receipts.
    second_market = {**PROFILE, "universe": "TOP1000"}
    second_probes = [{**term, "profile": second_market} for term in second_probes]
    second = run_scope(second_probes, second_scope)
    gate = second["pilot_gate"]
    if second_scope == "improved":
        assert gate["decision"] == "recommend_change", gate
        assert set(gate["scope_ids"]) == {first["study_id"], second["study_id"]}
        assert gate["pending_checks"] == 0
    elif second_scope == "pending":
        assert gate["decision"] == "insufficient_data", gate
        assert second["provisional"]
    else:
        assert gate["decision"] in {"keep_default", "insufficient_data"}, gate


@pytest.fixture
def relinking_probes():
    return [
        probe("left", "ts_mean(rank(close), 5)", "close"),
        probe("right", "ts_rank(rank(volume), 20)", "volume",
              values=(4, 3, 2, 7, 0, 5, 1, 4)),
    ]


def test_t028_path_relinking_steps_and_library_save(lab, relinking_probes, monkeypatch):
    real_steps = service.paths.generate_path_steps
    invalid = "unknown_test_operator(rank(volume), 20)"

    def with_invalid_step(*args, **kwargs):
        steps = real_steps(*args, **kwargs)
        return [*steps, {**steps[-1], "expression": invalid, "step_index": steps[-1]["step_index"] + 1}]

    monkeypatch.setattr(service.paths, "generate_path_steps", with_invalid_step)
    evaluator, brain = lab.setup(relinking_probes)
    study = lab.confirm(lab.preview(relinking_probes, [arm("path", "path_relinking")]))
    rows = lab.records(M.ResearchCandidate, study)
    valid = [(row, json.loads(row.lineage)) for row in rows if row.decision == "ELIGIBLE"]
    assert len(valid) >= 2
    previous = relinking_probes[0]["expression"]
    for row, lineage in sorted(valid, key=lambda item: item[1]["step"]):
        (change,) = lineage["changes"]
        assert previous.count(change["before"]) == 1
        assert previous.replace(change["before"], change["after"], 1) == row.expression
        assert lineage["origin_term_ids"] == ["left", "right"]
        assert 0 < lineage["structural_novelty"] <= 1
        assert -1 <= lineage["pnl_correlation"] < 0
        assert lineage["pair_overlap_days"] == len(TRAIN)
        previous = row.expression
    decisions = study["arms"][0]["decisions"]
    assert any(decision["reason"] == "duplicate_candidate" and decision["excluded"] for decision in decisions)
    assert any("operator" in decision["reason"].lower() and decision["excluded"] for decision in decisions)
    assert invalid not in {expr for expr, _ in evaluator.calls}
    assert not brain.sent

    candidate, _ = valid[0]
    saved = lab.post(study, f"candidates/{candidate.id}/save")
    assert saved == {"candidate_id": candidate.id, "dossier_key": candidate.dossier_key, "saved": True}
    observations = lab.records(M.AlphaObservation, study)
    assert any(event.candidate_id == candidate.id and event.dossier_key == candidate.dossier_key
               and json.loads(event.evidence).get("saved_to_library") is True for event in observations)


def test_gen1_snapshots_scope_and_path_preflight(lab, relinking_probes):
    rows = [*relinking_probes, {**relinking_probes[0], "term_id": "no_pnl", "pnl": []},
            {**relinking_probes[0], "term_id": "later", "provenance": {"source": "memetic", "generation": 2}},
            {**relinking_probes[0], "term_id": "other", "profile": {**PROFILE, "delay": 0}}]
    evaluator, brain = lab.setup(rows)
    query = {key: PROFILE[key] for key in service.PROFILE_KEYS}
    listing = body(lab.client.get(f"{API}/probes", params=query))
    assert [p["term_id"] for p in listing["items"]] == ["left", "right"]
    assert listing["excluded"] == {"missing_pnl": 1, "not_gen1": 1, "profile_mismatch": 1}
    path = [arm("path", "path_relinking")]
    assert lab.preview(rows[:1], path, status=422)["code"] == "PATH_ENDPOINTS_REQUIRED"
    assert lab.preview(rows[:2], path, catalog_snapshot_id="forged", status=422)["code"] == "INVALID_CATALOG_SNAPSHOT"
    rows[0]["pnl"][0]["pnl"] += 1
    stale = lab.preview(rows[:2], path, term_snapshot_id=listing["term_snapshot_id"], status=422)
    assert stale["code"] == "INVALID_PROBE_SNAPSHOT"
    preview = lab.preview(rows[:2], path)
    assert preview["budget"]["total_brain_sim_cap"] == 0
    assert not evaluator.calls and not brain.sent
    saved = lab.confirm(preview)
    assert body(lab.client.get(f"{API}/studies"))["items"][0]["study_id"] == saved["study_id"]
    assert not brain.sent


def test_missing_022_provider_and_unverified_session_block_live_before_materialization(lab, vns_probes):
    evaluator, brain = lab.setup(vns_probes)
    preview = lab.preview(vns_probes, [arm("vns", "vns")], live=True)
    lab.app.state.heuristics_brain_provider = None
    assert lab.confirm(preview, live=True, status=409)["code"] == "BRAIN_PROVIDER_REQUIRED"
    lab.app.state.memetic_runtime.brain_session_verified = False
    assert lab.confirm(preview, live=True, status=401)["code"] == "BRAIN_SESSION_REQUIRED"
    assert not brain.sent and not evaluator.calls


def test_native_memetic_probes_reach_offline_path_without_full_is(lab, tmp_path):
    import numpy as np
    from app.memetic.runtime import Runtime
    from history_020 import ACCOUNT, FakeBrain, historical, historical_probes

    historical_probes(tmp_path, historical(tmp_path))
    client = FakeBrain(ACCOUNT)
    runtime = Runtime(SimpleNamespace(account=ACCOUNT, session_epoch=1), tmp_path, client,
                      enabled=False, offline=True)
    lab.app.state.memetic_runtime = runtime
    query = {key: PROFILE[key] for key in service.PROFILE_KEYS}
    # One native alpha has a different path and genuinely different Train PnL.
    file = next(tmp_path.glob(f"*/pnl_probe{ACCOUNT[-1]}2.npy"))
    np.save(file, np.array([["2026-07-30", "2026-07-31", "2026-09-01"], ["-0.1", "0.3", "800"]]))
    data = body(lab.client.get(f"{API}/probes", params={**query, "min_pnl_days": 2}))
    assert data["excluded"]["missing_pnl"] == 1 and data["excluded"]["flat_pnl"] == 1
    assert data["live_blockers"] and len(data["items"]) == 7
    selected = [next(row for row in data["items"] if row["provenance"]["source_ref"] == f"probe{ACCOUNT[-1]}{i}")
                for i in (1, 2)]
    schedule = {"train": {"start": "2026-07-30", "end": "2026-07-31"},
                "validation": {"start": "2026-08-01", "end": "2026-08-31"},
                "final_is": {"start": "2026-09-01", "end": "2026-09-30"}, "send_batches": []}
    args = dict(profile=selected[0]["profile"], schedule=schedule, min_pnl_days=2)
    path = [arm("path", "path_relinking")]
    assert lab.preview(selected, path, **{**args, "min_pnl_days": 3}, status=422)["code"] == "INSUFFICIENT_TRAIN_PNL"
    similar = next(row for row in data["items"] if row["provenance"]["source_ref"] == f"probe{ACCOUNT[-1]}0")
    rejected = lab.preview([selected[0], similar], path, **args, status=422)
    assert rejected["code"] == "NO_ELIGIBLE_PATH" and rejected["details"]["same_family_similar_pnl"] == 1
    preview = lab.preview(selected, path, **args)
    assert preview["budget"]["total_brain_sim_cap"] == 0
    assert all(row["coverage"]["days"] == 2 for row in preview["source_terms"])
    assert not preview["exploratory"]
    assert lab.confirm(preview)["arms"][0]["decisions"][0]["reason"] == "eligible"
    assert not client.posts


def test_t028_same_family_with_near_identical_pnl_is_rejected(lab, relinking_probes):
    pair = [relinking_probes[0], probe("similar", "ts_mean(rank(open), 5)", "open",
                                      values=(2, 1, 3, 2, 4, 1, 2, 3.01))]
    evaluator, _ = lab.setup(pair)
    study = lab.confirm(lab.preview(pair, [arm("path", "path_relinking")]))
    decision = study["arms"][0]["decisions"][0]
    assert decision["reason"] == "same_family_similar_pnl"
    assert 0.99 < decision["pnl_correlation"] < 1
    assert decision["structural_novelty"] == 0
    assert not study["candidates"] and not evaluator.calls


@pytest.mark.parametrize("cross_dataset, enough_overlap", [(False, True), (True, True), (True, False)])
def test_t028_cross_dataset_pair_requires_opt_in_and_train_overlap(
    lab, relinking_probes, cross_dataset, enough_overlap,
):
    pair = [relinking_probes[0], probe(
        "foreign", "ts_rank(rank(foreign_field), 20)", "foreign_field", dataset="foreign",
        dates=TRAIN if enough_overlap else TRAIN[:2] + VALIDATION[:6],
        values=(4, 3, 2, 7, 0, 5, 1, 4),
    )]
    evaluator, _ = lab.setup(pair)
    arms = [arm("path", "path_relinking")]
    if not cross_dataset:
        error = lab.preview(pair, arms, cross_dataset=False, status=422)
        assert error["code"] == "CROSS_DATASET_DISABLED"
    else:
        study = lab.confirm(lab.preview(pair, arms, cross_dataset=True))
        decision = study["arms"][0]["decisions"][0]
        assert decision["reason"] == ("eligible" if enough_overlap else "insufficient_pnl_overlap")
        assert decision["pair_overlap_days"] == (len(TRAIN) if enough_overlap else 2)
        assert bool(study["candidates"]) is enough_overlap
    assert bool(evaluator.calls) is (cross_dataset and enough_overlap)


def test_t028_wrong_profile_pair_is_rejected(lab, relinking_probes, monkeypatch):
    evaluator, _ = lab.setup(relinking_probes)
    preview = lab.preview(relinking_probes, [arm("path", "path_relinking")])
    original = service._development_terms

    def wrong_profile(study):
        left, right = original(study)
        profile = {**PROFILE, "delay": 0}
        return [left, {**right, "profile": profile, "profile_key": service.guard.profile_fingerprint(profile),
                       "settings": {**right["settings"], "delay": 0}}]

    monkeypatch.setattr(service, "_development_terms", wrong_profile)
    study = lab.confirm(preview)
    assert not study["candidates"] and not evaluator.calls
    assert study["arms"][0]["decisions"][0]["reason"] == "profile_mismatch"


def test_t032_adaptive_allocates_from_development_feedback_and_persists_checkpoint(
    lab, vns_probes, monkeypatch,
):
    directions = service.vns.DEFAULT_NEIGHBORHOOD_ORDER
    preferred, weak = directions[:2]
    operators = ("ts_mean", "ts_rank", "ts_delta")
    trace = []

    def generate(terms, profile, catalog, evaluate, config, *, settings, train_dates, checkpoint, max_steps):
        quotas = dict(config.group_caps)
        prior = checkpoint["slots"] if checkpoint else 0
        trace.append((prior, quotas))
        candidates = []
        for direction_index, direction in enumerate(directions):
            for index in range(quotas[direction]):
                window = 10 + prior + index
                expression = f"{operators[direction_index]}(open, {window})"
                candidate = {
                    "expression": expression, "group": direction, "settings": settings,
                    "origin_term_ids": [terms[0]["term_id"]],
                    "train": evaluate(expression, settings, "train"),
                    "validation": evaluate(expression, settings, "validation"),
                }
                candidates.append(candidate)
        assert len(candidates) == max_steps
        return SimpleNamespace(candidates=candidates, checkpoint={"slots": prior + max_steps})

    monkeypatch.setattr(service.vns, "run_vns", generate)

    def score(expression):
        return 5.0 if expression.startswith("ts_mean") else -5.0

    def run(shift, feedback, live=False):
        cursor = len(trace)
        evaluator, brain = lab.setup(
            vns_probes, evaluator=Evaluator(score, final_shift=shift, feedback=feedback),
            brain=Brain(ambiguous={"ts_mean(open, 10)"}),
        )
        arms = [arm("fixed", "vns", allocation="fixed"), arm("adaptive", "vns", allocation="adaptive")]
        preview = lab.preview(vns_probes, arms, live=live, comparison_factor="ALLOCATION_POLICY",
                              local_eval_cap=36, brain_sim_cap=2 if live else 0)
        study = lab.confirm(preview, live=live)
        runs = []
        for prior, quotas in trace[cursor:]:
            if prior == 0:
                runs.append([])
            runs[-1].append(quotas)
        fixed, adaptive = runs
        return study, preview, fixed, adaptive, evaluator, brain

    study, preview, fixed, adaptive, evaluator, brain = run(0, True, live=True)
    policy = preview["policies"]["adaptive_allocation"]
    assert len(fixed) > 1 and len(adaptive) > 1
    assert adaptive[0] == fixed[0]
    assert adaptive[0][preferred] >= policy["min_observations"]
    assert sum(item[preferred] for item in adaptive[1:]) > sum(item[weak] for item in adaptive[1:])
    assert sum(item[preferred] for item in adaptive) > sum(item[preferred] for item in fixed)

    for rounds in (fixed, adaptive):
        assert sum(sum(quotas.values()) for quotas in rounds) == preview["budget"]["local_eval_cap"]
        for direction, cap in policy["direction_caps"].items():
            assert sum(quotas[direction] for quotas in rounds) <= cap

    before = [row.checkpoint for row in lab.records(M.ResearchArm, study)]
    allocators = [json.loads(checkpoint)["allocator"] for checkpoint in before]
    assert all(item["config"]["exploration_share"] == policy["exploration_share"] for item in allocators)
    adaptive_history = allocators[1]["history"]
    first_adaptive = next(item for item in adaptive_history if item["mode_used"] == "adaptive")
    assert all(item["valid_observations"] >= policy["min_observations"]
               for item in first_adaptive["observations"].values())
    assert sum(item["exploration_slots"] for item in adaptive_history) > 0
    assert study["ledger"]["reconciling"] == 1
    sends, calls = list(brain.sent), list(evaluator.calls)
    lab.post(study, "pause")
    resumed = lab.post(study, "resume")
    assert [row.checkpoint for row in lab.records(M.ResearchArm, study)] == before
    assert brain.sent == sends and evaluator.calls == calls
    assert_caps(resumed)

    _, _, fixed_final, adaptive_final, _, _ = run(500, True)
    assert json_bytes([fixed, adaptive]) == json_bytes([fixed_final, adaptive_final])
    missing, _, fixed_missing, adaptive_missing, _, _ = run(0, False)
    assert fixed_missing == adaptive_missing
    adaptive_arm = lab.records(M.ResearchArm, missing)[1]
    history = json.loads(adaptive_arm.checkpoint)["allocator"]["history"]
    assert history[0]["mode_used"] == "fixed_warmup"
    assert {item["mode_used"] for item in history[1:]} == {"fixed_fallback_missing_feedback"}
    assert all(not observed["valid_observations"] for item in history
               for observed in item["observations"].values())
