"""T021 / US3: offline dossier, correlation queue, and watchlist contracts."""

import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic_settings import DotEnvSettingsSource
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

# App imports initialize settings. Keep local environment files out of collection.
with patch.object(DotEnvSettingsSource, "_read_env_files", return_value={}):
    from app.analytics import alpha_library
    from app.db import base, models as M
    from app.heuristics import dossier
    from app.modules.heuristics import router as heuristics_router
    from app.modules.memetic import router as memetic_router


API = "/api/heuristics"
LIBRARY = "/api/memetic/library"
OWNER = "fixture-owner"
OTHER = "fixture-other"
ALPHA = "AbCd1234"
BRAIN_URL = f"https://platform.worldquantbrain.com/alpha/{ALPHA}"
START = datetime(2025, 4, 1, tzinfo=timezone.utc)
PROFILE = {
    "instrument": "EQUITY", "region": "USA", "universe": "TOP3000",
    "delay": 1, "neutralization": "INDUSTRY", "settings": {},
}
PHASES = {"train": "TRAIN", "validation": "VALIDATION", "final_is": "FULL_IS"}
DATES = {
    phase: [f"2025-{month:02d}-{day:02d}" for day in range(1, 25)]
    for month, phase in enumerate(PHASES, start=1)
}
SELF, PROD = "SELF_CORRELATION", "PROD_CORRELATION"
CORRELATIONS = {SELF, PROD}
NON_CORRELATION_PASS = {name: {"result": "PASS"} for name in (
    "LOW_SHARPE", "LOW_FITNESS", "LOW_TURNOVER", "HIGH_TURNOVER",
    "CONCENTRATED_WEIGHT", "LOW_SUB_UNIVERSE_SHARPE",
)}
RECHECKABLE = {
    **NON_CORRELATION_PASS,
    "LOW_SHARPE": {"result": "WARNING", "value": 0},
    PROD: {"result": "ERROR"},
}
ALL_PASS = {**NON_CORRELATION_PASS, SELF: {"result": "PASS"}, PROD: {"result": "PASS"}}


@pytest.fixture
def offline(monkeypatch):
    # A named in-memory database gives overlapping requests independent connections.
    engine = create_engine(
        f"sqlite:///file:/dossier-{uuid4().hex}?vfs=memdb&uri=true",
        connect_args={"check_same_thread": False},
    )
    sessions = sessionmaker(engine, expire_on_commit=False)

    @contextmanager
    def db_session():
        with sessions() as db:
            try:
                yield db
                db.commit()
            except Exception:
                db.rollback()
                raise

    network = Mock(side_effect=AssertionError("Offline test attempted a BRAIN request"))
    monkeypatch.setattr(requests.Session, "request", network)
    monkeypatch.setattr(DotEnvSettingsSource, "_read_env_files", lambda self: {})
    monkeypatch.setattr(base, "db_session", db_session)
    monkeypatch.setattr(alpha_library, "SessionLocal", sessions)

    runtime = SimpleNamespace(scope=SimpleNamespace(account=OWNER), alpha_history=lambda: ())
    runtime.verify = lambda: runtime.verified
    runtime.verified = True
    app = FastAPI()
    app.state.memetic_runtime = runtime
    app.include_router(heuristics_router)
    app.include_router(memetic_router, prefix="/api/memetic")
    tables = (
        M.ResearchStudy, M.ResearchArm, M.ResearchCandidate, M.AlphaObservation,
        M.AlphaWatchlist, M.CorrelationRecheckJob, M.SimResult, M.SearchRun, M.SearchTrial,
    )
    try:
        with engine.connect() as keeper:
            base.Base.metadata.create_all(keeper, tables=[model.__table__ for model in tables])
            keeper.commit()
            with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
                yield SimpleNamespace(client=client, db=db_session, runtime=runtime, network=network)
        network.assert_not_called()
    finally:
        engine.dispose()


def seed_study(db, study_id="study", *, kind="REGULAR", profile=PROFILE):
    arm_id = f"{study_id}-arm"
    arm_input = {"arm_id": arm_id, "mode": "vns", "seed": 41}
    inputs = {
        "study_type": "single", "execution": "offline", "profile": profile,
        "schedule": {
            **{phase: {"start": days[0], "end": days[-1]} for phase, days in DATES.items()},
            "send_batches": [],
        },
        "arms": [arm_input], "catalog_snapshot_id": "fixture",
        "selection_rule": "validation_sharpe", "term_snapshot_id": "fixture",
        "term_ids": ["close"], "min_pnl_days": 5,
    }
    budget = {
        "local_eval_cap": 4, "shortlist_cap": 2, "shared_probe_cap": 0,
        "account_concurrency_cap": 1, "brain_sim_cap": 0, "batch_count": 0,
        "total_brain_sim_cap": 0,
    }
    preview = {
        "preview_id": study_id, "study_id": study_id, "digest": "fixture",
        "expires_at": START.isoformat(), "inputs": inputs, "budget": budget,
        "policies": {}, "source_terms": [], "exploratory": False, "warnings": [],
    }
    db.add(M.ResearchStudy(
        id=study_id, account_id=OWNER, kind=kind, design="single", execution_mode="offline",
        status="COMPLETED", is_phase="VALIDATION", profile=json.dumps(profile),
        profile_key=json.dumps(profile, sort_keys=True), catalog_version="fixture",
        catalog_hash="fixture", probe_terms="[]", train_dates=json.dumps(DATES["train"]),
        validation_dates=json.dumps(DATES["validation"]), final_dates=json.dumps(DATES["final_is"]),
        seed=41, protocol=json.dumps({"preview": preview}), budget=json.dumps(budget),
        exploratory=False, exploratory_reasons="[]", created_at=START, updated_at=START,
    ))
    db.add(M.ResearchArm(
        id=arm_id, account_id=OWNER, study_id=study_id, role="SINGLE", method="vns",
        config=json.dumps({"input": arm_input}), checkpoint="{}", shortlist="[]",
    ))


def seed_candidate(db, ref, *, study="study", profile=PROFILE, expression="rank(close)",
                   selection=None, combo=None, parents=()):
    db.add(M.ResearchCandidate(
        id=ref, account_id=OWNER, study_id=study, arm_id=f"{study}-arm", candidate_key=ref,
        dossier_key=f"dossier-{ref}", expression=expression, selection=selection, combo=combo,
        settings=json.dumps(profile), lineage=json.dumps({"parent_refs": list(parents)}),
        decision="SHORTLISTED", simulation_use="shortlist", simulation_state="COMPLETED",
        attempt_no=1, created_at=START, updated_at=START,
    ))


def observe(db, ref, label, *, study="study", phase="TRAIN", checks=None, pnl=None,
            metrics=None, at=START, key=None, **evidence):
    observation_id = f"{ref}-{label}"
    db.add(M.AlphaObservation(
        id=observation_id, account_id=OWNER, event_key=observation_id,
        dossier_key=key or f"dossier-{ref}", study_id=study, arm_id=f"{study}-arm",
        candidate_id=ref, event="SIMULATION_COMPLETED", source="brain", is_slice=phase,
        evidence=json.dumps({
            **evidence, "checks": checks or {}, "pnl": pnl or [], "metrics": metrics or {},
        }),
        observed_at=at, recorded_at=at,
    ))
    return observation_id


def bind(db, ref, alpha=ALPHA, *, study="study"):
    return dossier.bind_alpha_id(
        db, OWNER, f"dossier-{ref}", alpha, study_id=study,
        arm_id=f"{study}-arm", candidate_id=ref,
    )


def body(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def read_dossier(client, ref, **params):
    return body(client.get(f"{API}/alphas/{ref}", params=params))


def watch(client, ref, note):
    return body(client.put(f"{API}/watchlist/{ref}", json={"note": note}))


def watched_keys(client, **params):
    return {item["dossier_key"] for item in body(client.get(f"{API}/watchlist", params=params))["items"]}


def observed_ids(view):
    return {item["observation_id"] for item in view["observations"]}


def checks_by_name(view):
    return {item["name"]: item for item in view["checks"]}


def pnl_points(days, *, scale=1):
    return [{"date": day, "pnl": index * scale} for index, day in enumerate(days, start=1)]


def series(performance, kind="daily"):
    return next(item for item in performance["pnl"] if item["kind"] == kind)


def test_identity_binding_alias_merge_and_account_isolation(offline):
    client = offline.client
    with offline.db() as db:
        seed_study(db)
        seed_candidate(db, "original")
        first = observe(db, "original", "train", checks=RECHECKABLE)
        second = observe(db, "original", "validation", phase="VALIDATION")

    before = read_dossier(client, "original")
    assert before["overview"]["candidate_id"] == "original"
    assert before["overview"]["alpha_id"] is None
    assert before["overview"]["brain_url"] is None
    assert observed_ids(before) == {first, second}

    with offline.db() as db:
        key = bind(db, "original")

    assert key == before["dossier_key"]
    by_candidate = read_dossier(client, "original")
    by_alpha = read_dossier(client, ALPHA)
    assert by_candidate["dossier_key"] == by_alpha["dossier_key"] == key
    assert by_candidate["overview"]["brain_url"] == by_alpha["overview"]["brain_url"] == BRAIN_URL
    bound_ids = observed_ids(by_alpha)
    assert {first, second} <= bound_ids == observed_ids(by_candidate)

    with offline.db() as db:
        seed_candidate(db, "duplicate")
        third = observe(db, "duplicate", "train")
        fourth = observe(db, "duplicate", "validation", phase="VALIDATION")
    duplicate_ids = observed_ids(read_dossier(client, "duplicate"))
    assert duplicate_ids == {third, fourth}
    watch(client, "original", "old note")
    watch(client, "duplicate", "newest change")
    with offline.db() as db:
        watches = {row.dossier_key: row for row in db.scalars(select(M.AlphaWatchlist))}
        watches[key].changed_at = START
        watches["dossier-duplicate"].changed_at = START + timedelta(seconds=1)
        db.flush()
        assert bind(db, "duplicate") == key

    for ref in ("original", "duplicate", ALPHA):
        merged = read_dossier(client, ref)
        assert merged["dossier_key"] == key
        assert merged["overview"]["brain_url"] == BRAIN_URL
        assert bound_ids | duplicate_ids <= observed_ids(merged)
        assert merged["watchlist"]["watched"] is True
        assert merged["watchlist"]["note"] == "newest change"
    assert watched_keys(client) == {key}
    body(client.post(f"{API}/alphas/{ALPHA}/recheck-correlation"), 202)
    assert len(body(client.get(f"{API}/recheck-queue"))["items"]) == 2

    offline.runtime.scope.account = OTHER
    for ref in ("original", "duplicate", ALPHA):
        assert body(client.get(f"{API}/alphas/{ref}"), 404)["code"] == "DOSSIER_NOT_FOUND"
    assert body(client.post(f"{API}/alphas/{ALPHA}/recheck-correlation"), 404)
    assert body(client.get(f"{API}/watchlist"))["items"] == []
    assert body(client.get(f"{API}/recheck-queue"))["items"] == []

    offline.runtime.verified = False
    for path in (f"{API}/alphas/{ALPHA}", f"{API}/watchlist", f"{API}/recheck-queue"):
        assert body(client.get(path), 401)["code"] == "session_required"
    assert body(client.post(f"{API}/alphas/{ALPHA}/recheck-correlation"), 401)["code"] == "session_required"


def test_final_pnl_and_exact_phase_comparisons_after_shortlist_lock(offline):
    client = offline.client
    final_days = DATES["final_is"]
    final_present = final_days[:8] + final_days[9:]
    with offline.db() as db:
        seed_study(db)
        seed_study(db, "different", profile={**PROFILE, "universe": "TOP1000"})
        seed_study(db, "unlocked")
        for ref, study in (
            ("current", "study"), ("parent", "study"), ("peer", "study"),
            ("sparse", "study"), ("foreign", "different"),
        ):
            seed_candidate(
                db, ref, study=study, parents=("parent",) if ref == "current" else (),
                profile={**PROFILE, "universe": "TOP1000"} if ref == "foreign" else PROFILE,
            )
            for phase, token in PHASES.items():
                days = DATES[phase]
                samples = {
                    "current": final_present if phase == "final_is" else days,
                    "parent": days[2:],
                    "peer": days[:22],
                    "sparse": days[7:8],
                    "foreign": days,
                }[ref]
                observe(
                    db, ref, phase, study=study, phase=token,
                    pnl=pnl_points(samples, scale=1 if ref == "current" else 2),
                    metrics={"sharpe": 7.25 if phase == "final_is" else 2.0},
                )
        seed_candidate(db, "unlocked-alias", study="unlocked")
        leaked_id = observe(
            db, "unlocked-alias", "full", study="unlocked", phase="FULL_IS",
            key="dossier-current", pnl=pnl_points(final_days, scale=9999),
            metrics={"sharpe": 9999}, at=START + timedelta(days=1),
        )

    for params in ({"study_id": "study"}, {}):
        view = read_dossier(client, "current", **params)
        assert set(view["pnl_performance"]) == {"train", "validation"}
        assert all("final_is" not in item["performance"] for item in view["observations"])
    assert leaked_id in observed_ids(read_dossier(client, "current"))
    assert read_dossier(client, "current")["lineage"][0]["parent_refs"] == ["parent"]

    for ref, window in (("parent", slice(2, None)), ("peer", slice(None, 22))):
        before = read_dossier(client, "current", study_id="study", compare_to=ref)["comparison"]
        assert set(before["phases"]) == {"train", "validation"}
        for phase, comparison in before["phases"].items():
            assert_overlap(comparison, DATES[phase][window])

    lock = body(client.post(f"{API}/studies/study/lock-shortlist"))
    assert lock["shortlist_locked"] is True
    view = read_dossier(client, "current", study_id="study")
    final = view["pnl_performance"]["final_is"]
    daily = series(final)
    assert daily == {
        "source": "saved_pnl", "start": final_days[0], "end": final_days[-1],
        "observed_days": len(final_present), "missing_reason": "partial_pnl", "kind": "daily",
        "points": [{"date": p["date"], "value": p["pnl"]} for p in pnl_points(final_present)],
    }
    assert series(final, "cumulative")["source"] == "estimated"
    assert final["metrics"]["returns"]["value"] == sum(p["pnl"] for p in pnl_points(final_present))
    assert final["metrics"]["returns"]["source"] == "estimated"
    assert view["pnl_performance"]["train"]["metrics"]["sharpe"]["source"] == "brain"
    assert view["pnl_performance"]["train"]["metrics"]["sharpe"]["value"] == 2.0

    unscoped = read_dossier(client, "current")
    assert unscoped["pnl_performance"]["final_is"] == final
    assert "final_is" not in next(
        item["performance"] for item in unscoped["observations"] if item["observation_id"] == leaked_id
    )

    for ref, window in (("parent", slice(2, None)), ("peer", slice(None, 22))):
        after = read_dossier(client, "current", study_id="study", compare_to=ref)["comparison"]
        assert set(after["phases"]) == set(PHASES)
        for phase, comparison in after["phases"].items():
            exact_days = DATES[phase][window]
            if phase == "final_is":
                exact_days = [day for day in exact_days if day in final_present]
            assert_overlap(comparison, exact_days)

    for ref, reason, days in (("foreign", "profile_mismatch", 24), ("sparse", "insufficient_overlap", 1)):
        comparison = read_dossier(client, "current", study_id="study", compare_to=ref)["comparison"]
        for phase in ("train", "validation"):
            assert comparison["phases"][phase] == {
                "overlap_days": days, "missing_reason": reason, "current": None, "baseline": None,
            }


def assert_overlap(comparison, dates):
    assert comparison["missing_reason"] is None
    assert comparison["overlap_days"] == len(dates)
    for side in ("current", "baseline"):
        pnl = series(comparison[side])
        assert [p["date"] for p in pnl["points"]] == dates
        assert (pnl["start"], pnl["end"], pnl["observed_days"]) == (dates[0], dates[-1], len(dates))


def test_check_statuses_and_zero_values_round_trip(offline):
    requirements = {
        "LOW_SHARPE": ("WARNING", 0), "LOW_FITNESS": ("PASS", 0.0),
        "LOW_TURNOVER": ("FAIL", -0.1), "HIGH_TURNOVER": ("PENDING", None),
        "CONCENTRATED_WEIGHT": ("ERROR", None), "LOW_SUB_UNIVERSE_SHARPE": ("UNMEASURED", None),
    }
    with offline.db() as db:
        seed_study(db)
        seed_candidate(db, "normalized")
        observe(db, "normalized", "checks", checks={
            name: {"result": status, **({"value": value} if value is not None else {})}
            for name, (status, value) in requirements.items()
        })
    found = checks_by_name(read_dossier(offline.client, "normalized"))
    for name, result in requirements.items():
        assert (found[name]["status"], found[name]["value"]) == result
    assert (found[SELF]["status"], found[SELF]["value"]) == ("UNMEASURED", None)


def test_recheck_queues_each_check_once_across_aliases_and_concurrent_requests(offline):
    with offline.db() as db:
        seed_study(db)
        seed_candidate(db, "regular")
        observe(db, "regular", "checks", checks=RECHECKABLE)
        key = bind(db, "regular")

    client = offline.client
    pass_warning = checks_by_name(read_dossier(client, "regular"))
    assert pass_warning["LOW_SHARPE"]["status"] == "WARNING"
    assert pass_warning[PROD]["status"] == "ERROR"
    assert pass_warning[SELF]["status"] == "UNMEASURED"
    barrier = Barrier(2)

    def recheck(ref):
        barrier.wait(timeout=10)
        return body(client.post(f"{API}/alphas/{ref}/recheck-correlation"), 202)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(recheck, ("regular", ALPHA)))
    winner, reuse = sorted(results, key=lambda result: -len(result["queued_checks"]))
    assert set(winner["queued_checks"]) == CORRELATIONS
    assert winner["existing_checks"] == []
    assert reuse["queued_checks"] == []
    assert set(reuse["existing_checks"]) == CORRELATIONS
    job_ids = {item["queue_id"] for item in winner["items"]}
    assert len(job_ids) == 2
    for ref in ("regular", ALPHA):
        repeated = body(client.post(f"{API}/alphas/{ref}/recheck-correlation"), 202)
        assert repeated["queued_checks"] == []
        assert set(repeated["existing_checks"]) == CORRELATIONS
        assert {item["queue_id"] for item in repeated["items"]} == job_ids

    queued = body(client.get(f"{API}/recheck-queue"))["items"]
    assert {item["queue_id"] for item in queued} == job_ids
    assert {check for item in queued for check in item["requested_checks"]} == CORRELATIONS
    assert all(item["dossier_key"] == key and item["status"] == "queued" for item in queued)
    with offline.db() as db:
        rows = list(db.scalars(select(M.CorrelationRecheckJob)))
        assert Counter((row.check_type, row.status) for row in rows) == {
            ("SELF_CORR", "QUEUED"): 1, ("PROD_CORR", "QUEUED"): 1,
        }


@pytest.mark.parametrize(
    "non_correlation,verified,status,code",
    [
        ("FAIL", True, 422, "BLOCKING_NON_CORRELATION_CHECKS"),
        ("PENDING", True, 422, "MISSING_NON_CORRELATION_CHECKS"),
        (None, True, 422, "MISSING_NON_CORRELATION_CHECKS"),
        ("PASS", False, 409, "NO_VERIFIED_ALPHA_ID"),
    ],
)
def test_recheck_rejects_ineligible_candidates(offline, non_correlation, verified, status, code):
    checks = dict(RECHECKABLE)
    if non_correlation is None:
        checks.pop("LOW_FITNESS")
    else:
        checks["LOW_FITNESS"] = {"result": non_correlation}
    with offline.db() as db:
        seed_study(db)
        seed_candidate(db, "ineligible")
        observe(db, "ineligible", "checks", checks=checks)
        if verified:
            bind(db, "ineligible")
    response = offline.client.post(f"{API}/alphas/ineligible/recheck-correlation")
    assert body(response, status)["code"] == code
    assert body(offline.client.get(f"{API}/recheck-queue"))["items"] == []


def test_worker_auth_rate_limit_and_success_preserve_original_warning(offline):
    with offline.db() as db:
        seed_study(db)
        seed_candidate(db, "worker")
        observe(db, "worker", "checks", checks=RECHECKABLE)
        bind(db, "worker")
    client = offline.client
    original = checks_by_name(read_dossier(client, ALPHA))
    jobs = {
        item["requested_checks"][0]: item["queue_id"]
        for item in body(client.post(f"{API}/alphas/{ALPHA}/recheck-correlation"), 202)["items"]
    }
    auth = Mock(side_effect=PermissionError("offline session expired"))
    limited = requests.Response()
    limited.status_code = 429
    limited.headers["Retry-After"] = "17"
    rate = Mock(side_effect=requests.HTTPError("Too Many Requests", response=limited))

    with offline.db() as db:
        waiting = dossier.process_recheck_job(db, OWNER, jobs[SELF], auth)
        assert waiting["status"] == "waiting_auth"
    auth.assert_called_once_with(ALPHA, "SELF_CORR")
    with offline.db() as db:
        job = db.get(M.CorrelationRecheckJob, jobs[SELF])
        assert (job.status, job.retry_at) == ("WAITING_AUTH", None)

    with offline.db() as db:
        retry = dossier.process_recheck_job(db, OWNER, jobs[PROD], rate)
        assert retry["status"] == "waiting_brain"
    rate.assert_called_once_with(ALPHA, "PROD_CORR")
    with offline.db() as db:
        job = db.get(M.CorrelationRecheckJob, jobs[PROD])
        assert job.status == "RETRY_WAIT"
        assert datetime.fromisoformat(retry["next_retry_at"]).replace(tzinfo=None) == job.retry_at
        assert (job.retry_at - job.updated_at).total_seconds() == pytest.approx(17, abs=0.5)
        assert not list(db.scalars(select(M.AlphaObservation).filter_by(event="CHECK_UPDATED")))
        job.retry_at = START

    success = Mock(return_value={"result": "PASS", "value": 0.0})
    with offline.db() as db:
        complete = dossier.process_recheck_job(db, OWNER, jobs[PROD], success)
        assert (complete["status"], complete["attempts"]) == ("completed", 2)
    success.assert_called_once_with(ALPHA, "PROD_CORR")
    with offline.db() as db:
        assert db.get(M.CorrelationRecheckJob, jobs[PROD]).status == "SUCCEEDED"
        updated, = db.scalars(select(M.AlphaObservation).filter_by(event="CHECK_UPDATED"))
        assert updated.account_id == OWNER
        observation_id = updated.id
        recorded, = json.loads(updated.evidence)["checks"]
        assert (recorded["name"], recorded["status"], recorded["value"]) == (PROD, "PASS", 0.0)

    after = read_dossier(client, ALPHA)
    updated_view, = [item for item in after["observations"] if item["observation_id"] == observation_id]
    assert updated_view["event"] == "check_changed"
    assert [check["name"] for check in updated_view["checks"]] == [PROD]
    after_checks = checks_by_name(after)
    assert after_checks["LOW_SHARPE"] == original["LOW_SHARPE"]
    assert after_checks[SELF] == original[SELF]
    assert (after_checks[PROD]["status"], after_checks[PROD]["value"]) == ("PASS", 0.0)
    queue = {item["queue_id"]: item for item in body(client.get(f"{API}/recheck-queue"))["items"]}
    assert queue[jobs[SELF]]["status"] == "waiting_auth"
    assert queue[jobs[PROD]]["status"] == "completed"


def test_watchlist_filters_toggles_and_library_021_fields(offline, monkeypatch):
    worker = Mock(side_effect=AssertionError("Watchlist called the recheck worker"))
    monkeypatch.setattr(dossier, "process_recheck_job", worker)
    client = offline.client
    with offline.db() as db:
        seed_study(db)
        seed_study(db, "super-study", kind="SUPER")
        seed_candidate(db, "regular", expression="rank(unique_price)")
        observe(
            db, "regular", "checks", checks=RECHECKABLE, metrics={"sharpe": 2.5, "fitness": 1.25},
            profile=PROFILE,
        )
        regular = bind(db, "regular")
        seed_candidate(db, "super", study="super-study", expression=None, selection="rank(sharpe)", combo="1")
        super_key = bind(db, "super", "SuPeR123", study="super-study")

    initial_library = body(client.get(LIBRARY, params={"source": "heuristics"}))
    before = next(item for item in initial_library["items"] if item["alpha_id"] == ALPHA)
    assert before["watched"] is False
    pinned = watch(client, ALPHA, "first")
    assert pinned["watched"] is True
    assert watch(client, "SuPeR123", "super note")["watched"] is True
    updated = watch(client, "regular", "updated note")
    assert updated["pinned_at"] == pinned["pinned_at"]
    assert updated["note"] == "updated note"
    assert read_dossier(client, ALPHA)["watchlist"] == updated
    assert watched_keys(client, status="all") == {regular, super_key}
    assert watched_keys(client, status="corr_only") == {regular}
    assert watched_keys(client, status="pending") == {super_key}
    assert watched_keys(client, kind="REGULAR") == {regular}
    assert watched_keys(client, kind="SUPER") == {super_key}
    assert watched_keys(client, q="UNIQUE_PRICE") == {regular}
    assert watched_keys(client, q="super note") == {super_key}
    assert watched_keys(client, q="no match") == set()

    legacy_fields = {
        "alpha_id", "alpha_type", "source", "alpha_url", "expression", "selection", "combo",
        "region", "universe", "delay", "neutralization", "settings", "date", "status",
        "sharpe", "fitness", "turnover", "self_corr", "prod_corr", "sources", "records",
    }
    assert legacy_fields <= before.keys()
    assert before["alpha_type"] == "REGULAR"
    assert before["alpha_url"] == BRAIN_URL
    assert (before["expression"], before["sharpe"], before["fitness"]) == ("rank(unique_price)", 2.5, 1.25)
    assert any(record["phase"] == "train" and record["reference"] == "regular" for record in before["records"])
    for source in ("heuristics", "all"):
        rows = body(client.get(LIBRARY, params={"source": source}))["items"]
        watched = next(item for item in rows if item["alpha_id"] == ALPHA)
        assert watched == {**before, "dossier_key": regular, "watched": True}

    changed_at = datetime.fromisoformat(pinned["pinned_at"]) + timedelta(seconds=1)
    with offline.db() as db:
        observe(
            db, "regular", "failed", checks={**RECHECKABLE, "LOW_FITNESS": {"result": "FAIL"}},
            at=changed_at,
        )
    assert watched_keys(client, status="fail") == {regular}
    assert watched_keys(client, status="changed") == {regular}
    with offline.db() as db:
        observe(db, "regular", "passed", checks=ALL_PASS, at=changed_at + timedelta(seconds=1))
    assert watched_keys(client, status="pass") == {regular}
    assert watched_keys(client, status="fail") == set()

    for ref in ("super", "SuPeR123"):
        removed = client.delete(f"{API}/watchlist/{ref}")
        assert removed.status_code == 204
        assert removed.content == b""
    assert watched_keys(client) == {regular}
    assert read_dossier(client, "SuPeR123")["watchlist"]["watched"] is False
    assert body(client.get(f"{API}/recheck-queue"))["items"] == []
    with offline.db() as db:
        pinned_rows = {row.dossier_key: row for row in db.scalars(select(M.AlphaWatchlist))}
        assert pinned_rows[regular].is_watched is True
        assert pinned_rows[super_key].is_watched is False
        assert list(db.scalars(select(M.SimResult))) == []
        assert list(db.scalars(select(M.CorrelationRecheckJob))) == []
    worker.assert_not_called()


@pytest.mark.parametrize(
    "ids,state",
    [([], "missing"), (["A1", "A2"], "incomplete"), (["A1", "A2", "A3"], "verified")],
)
def test_super_dossier_component_evidence(offline, ids, state):
    with offline.db() as db:
        seed_study(db, kind="SUPER")
        seed_candidate(db, "super", expression=None, selection="rank(sharpe)", combo="1")
        observe(db, "super", "components", super_components={"expected_count": 3, "verified_ids": ids})
        bind(db, "super")
    view = read_dossier(offline.client, ALPHA)
    assert view["overview"]["kind"] == "SUPER"
    assert view["super_components"] == {
        "selection": "rank(sharpe)", "combo": "1", "expected_count": 3,
        "verified_count": len(ids), "verified_ids": ids, "state": state,
    }
