"""T036 / US6 / FR-012 / SC-006: controlled SuperAlpha benchmarks."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic_settings import DotEnvSettingsSource
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# Importing the BRAIN adapter initializes settings. Keep dotenv disabled in tests.
with patch.object(DotEnvSettingsSource, "_read_env_files", return_value={}):
    from app.db import base, models as M
    from app.heuristics import service
    from app.heuristics.catalog_guard import profile_fingerprint
    from app.heuristics.super_benchmark import (
        SuperControlConfig, build_tpe_map_elites_trials, summarize_super_comparison,
    )
    from app.modules.heuristics import router
    from app.super import adaptive

API = "/api/heuristics"
OWNER = "super-benchmark-fixture"
SNAPSHOT = "fixture-catalog"
PROFILE = {
    "instrument": "EQUITY", "region": "USA", "universe": "TOP3000",
    "delay": 1, "neutralization": "INDUSTRY", "settings": {"decay": 5},
}
COHORT = ["regular-a", "regular-b"]
POOL = [*COHORT, "regular-c"]
ARMS = [
    {"arm_id": "grid", "mode": "super_grid", "seed": 41},
    {"arm_id": "adaptive", "mode": "super_adaptive", "seed": 41},
]
DATES = {
    name: [f"2025-{month:02d}-{day:02d}" for day in range(1, 9)]
    for month, name in enumerate(("train", "validation", "final_is"), 1)
}
TABLES = (
    M.ResearchStudy, M.ResearchArm, M.ResearchCandidate, M.AlphaObservation,
    M.AlphaWatchlist, M.CorrelationRecheckJob, M.SimResult, M.SearchRun, M.SearchTrial,
)


@pytest.fixture
def harness(monkeypatch):
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False},
    )
    base.Base.metadata.create_all(engine, tables=[model.__table__ for model in TABLES])
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(base, "SessionLocal", sessions)
    app = FastAPI()
    app.include_router(router)
    app.state.memetic_runtime = SimpleNamespace(
        verify=lambda: None, scope=SimpleNamespace(account=OWNER),
    )
    app.state.heuristics_fixture_probes = []
    with patch.object(DotEnvSettingsSource, "_read_env_files", return_value={}):
        with TestClient(app) as client:
            yield SimpleNamespace(app=app, client=client, sessions=sessions)
    engine.dispose()


def control(factor):
    return {
        "factor": factor,
        "fixed_expression": "fitness" if factor == "combo" else "1",
        "component_scope_id": "locked-fixture",
        "expected_component_count": 2,
        "expected_component_ids": COHORT if factor == "combo" else None,
        "eligible_component_ids": POOL,
        "cohort_rule": "exact" if factor == "combo" else "eligible_pool",
        "trial_cap": 2,
        "candidate_values": (
            ["1", "2", "3"] if factor == "combo" else ["fitness", "sharpe", "turnover"]
        ),
    }


def with_schedule(payload):
    windows = {
        name: {"start": days[0], "end": days[-1]} for name, days in DATES.items()
    }
    return {
        **payload, "catalog_snapshot_id": SNAPSHOT,
        "schedule": {**windows, "send_batches": []},
    }


def study_payload(factor):
    return with_schedule({
        "study_type": "super_ab", "execution": "offline", "profile": deepcopy(PROFILE),
        "arms": ARMS, "baseline_arm_id": "grid", "comparison_factor": factor,
        "selection_rule": "validation_sharpe", "local_eval_cap": 4, "shortlist_cap": 2,
        "super_control": control(factor),
    })


def preview_study(harness, payload):
    harness.app.state.heuristics_catalog = {
        "version": SNAPSHOT, "profile": payload["profile"], "fields": {},
    }
    return harness.client.post(f"{API}/studies/preview", json=payload)


def confirm_study(harness, payload):
    response = preview_study(harness, payload)
    assert response.status_code == 201, response.text
    preview = response.json()
    confirmation = {key: preview[key] for key in ("preview_id", "digest")}
    if payload["execution"] == "live":
        confirmation["confirmed_live"] = True
    response = harness.client.post(f"{API}/studies", json=confirmation)
    assert response.status_code == (202 if payload["execution"] == "live" else 201), response.text
    study = response.json()
    assert study["preview"]["digest"] == preview["digest"]
    for key in ("profile", "arms", "super_control"):
        assert study["preview"]["inputs"][key] == preview["inputs"][key]
    return study


def evaluate_locally(*, dates, **_kwargs):
    return {"pnl": [
        {"date": day, "pnl": value}
        for day, value in zip(dates, (2, 1, 3, 2, 4, 1, 2, 3), strict=True)
    ]}


@pytest.mark.parametrize("factor", ["combo", "selection"])
def test_preview_and_confirm_one_factor_benchmark(harness, factor):
    harness.app.state.heuristics_offline_evaluator = evaluate_locally
    payload = study_payload(factor)
    study = confirm_study(harness, payload)
    locked = study["preview"]["inputs"]
    assert locked["profile"] == PROFILE
    cfg = locked["super_control"]
    assert {**cfg, "expected_component_ids": cfg.get("expected_component_ids")} == payload["super_control"]
    assert locked["arms"] == ARMS
    varied = cfg["candidate_values"]
    fixed = "selection" if factor == "combo" else "combo"
    candidates = {row["candidate_id"]: row for row in study["candidates"]}
    assert len(candidates) == study["ledger"]["local_evals"] == 2 * cfg["trial_cap"]
    locked_settings = {
        **PROFILE["settings"], **PROFILE, "instrumentType": PROFILE["instrument"],
    }
    for arm, expected_arm in zip(study["arms"], ARMS, strict=True):
        assert arm["mode"] == expected_arm["mode"]
        trials = [candidates[key] for key in arm["candidate_ids"]]
        assert len(trials) == arm["local_evals"] == cfg["trial_cap"]
        assert all(trial["status"] != "excluded" for trial in trials)
        assert {trial[fixed] for trial in trials} == {cfg["fixed_expression"]}
        assert len({trial[factor] for trial in trials}) == cfg["trial_cap"]
        assert {trial[factor] for trial in trials} <= set(varied)
        assert all(trial["settings"] == locked_settings for trial in trials)
        if arm["mode"] == "super_grid":
            assert [trial[factor] for trial in trials] == varied[:cfg["trial_cap"]]


@pytest.mark.parametrize(
    ("invalid", "message"),
    [
        ({"expected_component_ids": None}, "expected_component_ids are required"),
        ({"expected_component_count": 3}, "expected_component_count must match"),
    ],
)
def test_preview_rejects_invalid_combo_control(harness, invalid, message):
    payload = study_payload("combo")
    payload["super_control"].update(invalid)
    response = preview_study(harness, payload)
    assert response.status_code == 422, response.text
    assert message in response.json()["reason"]
    with harness.sessions() as db:
        assert db.scalar(select(M.ResearchStudy)) is None


def component_history(db, candidate_id):
    rows = db.scalars(
        select(M.AlphaObservation)
        .where(
            M.AlphaObservation.candidate_id == candidate_id,
            M.AlphaObservation.event == "COMPONENT_VERIFIED",
        )
        .order_by(M.AlphaObservation.observed_at, M.AlphaObservation.recorded_at)
    )
    return [(row.id, row.event_key, json.loads(row.evidence)["super_trial"]) for row in rows]


def component_proof(ids):
    return {
        "verified_component_count": len(ids),
        "verified_component_ids": ids,
        "source_ref": "fixture-component-report",
    }


@pytest.fixture
def accepted_study(harness):
    def create(factor="combo", *, wrong_profile=False):
        payload = study_payload(factor)
        payload.update(execution="live", brain_sim_cap=2)
        cfg = payload["super_control"]
        # These domains keep the seeded adaptive proposals distinct from the grid fixtures.
        cfg["candidate_values"] += (
            ["4", "5", "6"] if factor == "combo" else ["returns", "margin", "long_count"]
        )
        first, missing, mismatched, fourth = cfg["candidate_values"][:4]
        nonmatching_ids = [COHORT[0], POOL[-1] if factor == "combo" else "out-of-pool"]
        mismatch = (
            {**component_proof(COHORT), "observed_profile_key": profile_fingerprint({**PROFILE, "delay": 0})}
            if wrong_profile else component_proof(nonmatching_ids)
        )
        proofs = {
            first: component_proof(COHORT),
            missing: {},
            mismatched: mismatch,
            fourth: component_proof(COHORT[::-1] if factor == "combo" else POOL),
        }

        def submit(candidate):
            value = candidate[factor]
            return {
                "status": "completed", "receipt_id": f"receipt-{value}",
                "alpha_id": f"alpha-{value}", **proofs[value],
            }

        runtime = harness.app.state.memetic_runtime
        runtime.account_id = OWNER
        runtime.brain_session_verified = True
        harness.app.state.heuristics_offline_evaluator = evaluate_locally
        harness.app.state.heuristics_brain_provider = SimpleNamespace(submit=submit)
        confirmed = confirm_study(harness, payload)
        response = harness.client.get(f"{API}/studies/{confirmed['study_id']}")
        assert response.status_code == 200, response.text
        return response.json()

    return create


@pytest.mark.parametrize(
    ("factor", "wrong_profile", "mismatch_state", "reason"),
    [
        ("combo", False, "cohort_mismatch", "component_identity_mismatch"),
        ("combo", True, "context_mismatch", "profile_mismatch"),
        ("selection", False, "cohort_mismatch", "ineligible_component_ids"),
    ],
)
def test_component_evidence_and_accepted_budget(
    harness, accepted_study, factor, wrong_profile, mismatch_state, reason,
):
    study = accepted_study(factor, wrong_profile=wrong_profile)
    cfg = study["preview"]["inputs"]["super_control"]
    first, missing, mismatched, fourth = cfg["candidate_values"][:4]
    expected = {
        first: ("VERIFIED", "matched", None),
        missing: ("INCOMPLETE", "missing_components", "missing_component_identity_or_count"),
        mismatched: ("CONTEXT_MISMATCH", mismatch_state, reason),
        fourth: ("VERIFIED", "matched", None),
    }
    assert study["status"] == "completed"
    assert study["ledger"]["alpha_slots_allocated"] == study["ledger"]["fresh_received"] == 4
    entries = {entry["candidate_id"]: entry for entry in study["ledger"]["entries"]}
    assert len(entries) == 4

    by_arm = {arm["arm_id"]: [] for arm in ARMS}
    assert {trial[factor] for trial in study["candidates"]} == set(expected)
    with harness.sessions() as db:
        for trial in study["candidates"]:
            candidate_id = trial["candidate_id"]
            expected_status, expected_state, expected_reason = expected[trial[factor]]
            api_evidence = trial["super_trial"]
            stored = component_history(db, candidate_id)[-1][2]
            assert stored["profile_key"] == profile_fingerprint(PROFILE)
            assert stored["eligible_component_ids"] == POOL
            assert stored["expected_component_ids"] == (COHORT if factor == "combo" else None)
            assert stored["evidence_status"] == expected_status
            assert api_evidence["evidence_state"] == expected_state
            assert api_evidence["reason"] == expected_reason
            assert api_evidence["expected_component_count"] == 2
            assert api_evidence["verified_component_count"] == len(api_evidence["verified_component_ids"])
            if expected_state == "matched":
                ids = set(api_evidence["verified_component_ids"])
                if factor == "combo":
                    assert ids == set(cfg["expected_component_ids"])
                else:
                    assert ids <= set(cfg["eligible_component_ids"])
            entry = entries[candidate_id]
            assert entry["receipt_id"] == f"receipt-{trial[factor]}"
            assert entry["state"] == "received"
            (arm_id,) = entry["arm_ids"]
            assert entry["fresh_credit_by_arm"] == {arm_id: 1.0}
            by_arm[arm_id].append({**stored, "brain_accepted": entry["state"] == "received"})

    comparison = summarize_super_comparison(
        by_arm["grid"], by_arm["adaptive"], trial_cap=cfg["trial_cap"],
    )
    assert comparison["super_grid"]["accepted_count"] == cfg["trial_cap"]
    assert comparison["super_adaptive"]["accepted_count"] == cfg["trial_cap"]
    assert comparison["super_grid"]["matched_count"] == 1
    assert comparison["super_adaptive"]["matched_count"] == 1
    assert comparison["super_grid"]["incomplete_count"] == 1
    assert comparison["super_adaptive"]["mismatch_count"] == 1
    assert any("incomplete component evidence" in item for item in comparison["caveats"])
    assert any("context or cohort mismatch" in item for item in comparison["caveats"])


def get_dossier(harness, ref):
    response = harness.client.get(f"{API}/alphas/{ref}")
    assert response.status_code == 200, response.text
    return response.json()


def test_updated_component_evidence_appends_to_the_dossier(harness, accepted_study):
    study = accepted_study()
    (trial,) = (
        row for row in study["candidates"]
        if row["super_trial"]["evidence_state"] == "missing_components"
    )
    candidate_id = trial["candidate_id"]
    ref = trial["alpha_id"]
    before = get_dossier(harness, ref)
    assert before["super_components"] == {
        "selection": trial["selection"], "combo": trial["combo"],
        "expected_count": 2, "verified_count": 0, "verified_ids": [], "state": "missing",
    }
    with harness.sessions.begin() as db:
        history = component_history(db, candidate_id)
        assert history and all(row[2]["evidence_status"] == "INCOMPLETE" for row in history)
        candidate = db.get(M.ResearchCandidate, candidate_id)
        stored_study = db.get(M.ResearchStudy, candidate.study_id)
        service._record_super(db, stored_study, candidate, component_proof(COHORT), phase="VALIDATION")

    with harness.sessions() as db:
        updated = component_history(db, candidate_id)
    assert updated[:-1] == history
    assert updated[-1][0] not in {row[0] for row in history}
    assert updated[-1][1] not in {row[1] for row in history}
    assert updated[-1][2]["evidence_status"] == "VERIFIED"

    after = get_dossier(harness, ref)
    assert after["dossier_key"] == before["dossier_key"]
    assert after["super_components"] == {
        **before["super_components"], "verified_count": 2, "verified_ids": COHORT, "state": "verified",
    }
    observations = {event["observation_id"]: event for event in after["observations"]}
    assert all(observations[event["observation_id"]] == event for event in before["observations"])
    assert observations[updated[-1][0]]["observed_at"] > observations[history[-1][0]]["observed_at"]


@pytest.mark.parametrize("factor", ["combo", "selection"])
def test_native_adaptive_protocol_builds_compatible_benchmark_seed(harness, factor):
    cfg = control(factor)
    native = {
        "instrument": "EQUITY", "region": "USA", "delay": 1,
        "selections": cfg["candidate_values"] if factor == "selection" else ["fitness"],
        "combos": cfg["candidate_values"] if factor == "combo" else ["1"],
        "universes": ["TOP3000", "TOP1000"], "neutralizations": ["INDUSTRY"],
        "decays": [5, 10], "truncations": [0.08], "test_period": "P0Y0M",
        "selection_limit": 20, "selection_handling": "POSITIVE",
        "check_submission": True, "budget": 2, "random_seed": 41,
    }
    preview = adaptive.preview(OWNER, deepcopy(native), duplicates=0)
    assert preview["combinations"] == 12
    assert preview["reusable"] == preview["pending"] == 0
    assert preview["new_cap"] == native["budget"]
    locked = deepcopy(preview["protocol"])

    seed = adaptive.build_super_benchmark_seed(preview["protocol"])
    assert preview["protocol"] == locked
    assert seed["execution"] == "offline"
    assert seed["comparison_factor"] == factor
    assert seed["arms"] == ARMS
    assert seed["local_eval_cap"] == 2 * native["budget"]
    assert seed["shortlist_cap"] == native["budget"]
    assert seed["super_control"] == {
        key: cfg[key] for key in ("factor", "fixed_expression", "candidate_values", "trial_cap")
    }

    params = {key: values[0] for key, values in adaptive.space(locked).items()}
    native_settings = adaptive.settings(locked, params)
    assert native_settings["check_submission"] is True
    assert seed["profile"]["settings"] == {
        key: value for key, value in native_settings.items() if key != "check_submission"
    }

    with harness.sessions.begin() as db:
        run, approved = adaptive.approved(db, OWNER, preview["preview_id"], preview["digest"])
        assert approved == locked
        run.status = "running"
        run.job_id = "fixture-job"
        run_id = run.run_id
    trial, source = adaptive.reserve(OWNER, run_id, "fixture-job", params, "tpe", 0, 1)
    assert source == "brain"
    pending = json.loads(trial.data_json)
    assert pending["settings"] == native_settings
    assert trial.status == "sending" and trial.ordinal == 1
    assert adaptive.trial_dossier_key({**pending, "fingerprint": trial.fingerprint}) == trial.fingerprint
    adaptive.update(trial, "done", receipt="native-receipt", alpha_id="native-alpha")
    recorded = json.loads(trial.data_json)
    assert recorded["settings"] == native_settings
    assert trial.receipt == "native-receipt"
    assert adaptive.trial_dossier_key({**recorded, "fingerprint": trial.fingerprint}) == "native-alpha"

    harness.app.state.heuristics_offline_evaluator = evaluate_locally
    seed["super_control"] = {**cfg, **seed["super_control"]}
    study = confirm_study(harness, with_schedule(seed))
    assert study["status"] == "completed"
    assert all(row["status"] != "excluded" for row in study["candidates"])
    assert all(len(arm["candidate_ids"]) == native["budget"] for arm in study["arms"])


def test_adaptive_archive_keeps_top_scoring_trial_in_shared_cell():
    cfg = SuperControlConfig(**{**control("combo"), "factor": "COMBO"})

    def score(trial):
        return {"score": float(trial["combo"]), "descriptor": (0.5, 0.5)}

    trials = build_tpe_map_elites_trials(
        cfg, profile=PROFILE, base_settings={}, seed=41, evaluator=score,
    )
    assert len({trial["combo"] for trial in trials}) == len(trials) == cfg.trial_cap
    assert [trial for trial in trials if trial["is_elite"]] == [max(trials, key=lambda trial: trial["score"])]
