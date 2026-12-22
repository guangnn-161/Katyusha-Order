"""No network or shared database. Exercise Results read and write projections."""
import json
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.analytics import service
from app.db import models as M
from app.db.base import Base
from app.experiment_core import repository
from app.experiment_core.identity import candidate_fingerprint, configuration_fingerprint, trial_fingerprint
from app.simulation import service as simulation


@pytest.fixture
def ledger(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    for module in (repository, simulation, service):
        monkeypatch.setattr(module, "SessionLocal", sessions)
    monkeypatch.setattr(service.engine, "cached_user_profile", lambda: {"user_id": "owner"})
    monkeypatch.setattr(service.engine, "get_session_generation", lambda: "session1")
    monkeypatch.setattr(service.engine, "alpha_correlations", Mock(side_effect=AssertionError("network")))
    expr = "rank(close)"
    market = dict(region="TWN", delay=1, universe="TOP500", neutralization="INDUSTRY")
    settings = dict(**market, decay=8, truncation=.08, pasteurization="ON", visualization=False)
    config = dict(**settings, instrument="EQUITY", unit_handling="VERIFY", nan_handling="OFF",
                  max_trade="OFF", test_period="P2Y0M0D", simulation_version="ace-sim-v2")
    wire = dict(**settings, instrumentType="EQUITY", unitHandling="VERIFY", nanHandling="OFF",
                maxTrade="OFF", testPeriod="P2Y0M0D", language="FASTEXPR")
    trial_result = dict(**market, expr=expr, alpha_id="Alpha1", test_period="P2Y0M0D",
                        train={"sharpe": 2}, test={"sharpe": 1.4})
    fp, cfg = candidate_fingerprint(expr), configuration_fingerprint(config)
    with sessions.begin() as db:
        db.add(M.Candidate(fingerprint=fp, expression=expr, canonical_expression=expr))
        db.add(M.Configuration(fingerprint=cfg, payload_json=json.dumps(config)))
        db.add(M.Trial(fingerprint=trial_fingerprint(expr, config), alpha_id="Alpha1",
                       candidate_fingerprint=fp, configuration_fingerprint=cfg,
                       result_json=json.dumps(trial_result), status="done"))
        db.add(M.SimResult(alpha_id="Alpha1", alpha_owner="owner", expression=expr, **market,
                           test_period="P2Y0M0D", configuration_json=json.dumps(wire),
                           self_corr=0, prod_corr=.3,
                           evidence_json=json.dumps({"train": {"sharpe": 3}, "submission_tests": [],
                                                     "pnl_cache": {"points": [1, 2]}})))
    yield sessions, fp
    engine.dispose()


def test_recovery_and_projection_do_not_write_or_replace_existing_fields(ledger):
    sessions, fp = ledger
    result = simulation.list_results()["results"][0]["evidence"]
    assert result["train"]["sharpe"] == 3 and result["test"]["sharpe"] == 1.4
    assert result["recovered_from_trial"]["fields"] == ["test"]
    assert repository.candidate_dossier(fp)["evidence"][0]["value"]["self_corr"] == 0
    with sessions() as db:
        assert "test" not in json.loads(db.get(M.SimResult, 1).evidence_json)
        assert db.scalar(select(M.Evidence)) is None


@pytest.mark.parametrize("mismatch", ["settings", "fingerprint", "owner", "alpha_id"])
def test_recovery_refuses_mismatches(ledger, mismatch):
    sessions, fp = ledger
    with sessions.begin() as db:
        row = db.get(M.SimResult, 1)
        trial = db.get(M.Trial, 1)
        if mismatch == "settings":
            row.configuration_json = json.dumps({**json.loads(row.configuration_json), "decay": 7})
        elif mismatch == "fingerprint":
            trial.fingerprint = "wrong"
        else:
            key = "alpha_owner" if mismatch == "owner" else "alpha_id"
            trial.result_json = json.dumps({**json.loads(trial.result_json), key: "other"})
    assert "test" not in simulation.list_results()["results"][0]["evidence"]
    assert not repository.candidate_dossier(fp)["evidence"]


def test_success_error_reload_keeps_measurements_and_reports_each_check(ledger, monkeypatch):
    sessions, fp = ledger
    mock = Mock(side_effect=[
        {"alpha_id": "Alpha1", "self": {"max": 0}, "production": {"max": .74},
         "submission_tests": [{"name": "SELF_CORRELATION", "result": "PASS", "value": 0},
                              {"name": "PROD_CORRELATION", "result": "FAIL", "value": .74},
                              {"name": "TURNOVER", "result": "WARNING"}]},
        {"alpha_id": "Alpha1", "self": {"max": None, "error": "failed"}, "production": {},
         "submission_tests": [{"name": "SELF_CORRELATION", "result": "ERROR"},
                              {"name": "PROD_CORRELATION", "result": "PENDING"}]},
    ])
    monkeypatch.setattr(service.engine, "alpha_correlations", mock)
    first = service.evidence_check(["Alpha1", "Alpha1"])
    assert first["summary"]["checks"] == {"PASS": 1, "FAIL": 1, "WARNING": 1, "PENDING": 0, "ERROR": 0}
    second = service.evidence_check(["Alpha1"])
    assert second["summary"]["checks"] == {"PASS": 0, "FAIL": 0, "WARNING": 0, "PENDING": 1, "ERROR": 1}
    assert second["summary"]["unresolved"][0]["alpha_id"] == "Alpha1"
    assert mock.call_count == 2
    row = simulation.list_results()["results"][0]
    ev = row["evidence"]
    assert row["self_corr"] == 0 and row["prod_corr"] == .74
    assert ev["train"]["sharpe"] == 3 and ev["test"]["sharpe"] == 1.4 and ev["pnl_cache"]["points"] == [1, 2]
    assert ev["last_success"]["SELF_CORRELATION"]["value"] == 0
    assert ev["latest_attempt"]["self"] == "ERROR"
    with sessions() as db:
        assert len(list(db.scalars(select(M.AuditEvent)))) == 2
        evidence = db.scalar(select(M.Evidence).filter_by(subject_fingerprint=fp))
        assert evidence.status == "available"
        assert json.loads(evidence.value_json)["prod_corr"] == .74


def test_cross_account_refresh_is_refused_before_fetch(ledger, monkeypatch):
    sessions, _ = ledger
    monkeypatch.setattr(service.engine, "cached_user_profile", lambda: {"user_id": "other"})
    result = service.evidence_check(["Alpha1"])
    service.engine.alpha_correlations.assert_not_called()
    assert result["summary"]["checks"]["ERROR"] == 1
    with sessions() as db:
        assert db.scalar(select(M.AuditEvent)) is None


def test_partial_signed_measurement_is_linked_once_and_invalidated_after_new_trial(ledger, monkeypatch):
    sessions, fp = ledger
    with sessions.begin() as db:
        row = db.get(M.SimResult, 1)
        row.sharpe, row.prod_corr = -1.2, None
    monkeypatch.setattr(service.engine, "alpha_correlations", lambda *_: {
        "self": {"max": .3, "min": -.65}, "production": {"error": "unavailable"}, "submission_tests": []})
    service.evidence_check(["Alpha1"])
    observed = repository.candidate_dossier(fp)["evidence"]
    assert len(observed) == 1 and observed[0]["status"] == "partial"
    assert observed[0]["value"]["self_corr"] == -.65
    with sessions.begin() as db:
        db.get(M.Trial, 1).alpha_id = "other"
    assert repository.candidate_dossier(fp)["evidence"] == []
