import json
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db import models as M
from app.experiment_core import regimes, planner
from app.evolution import service as evolution


def sessions(tmp_path, name="regime-selection.db"):
    engine = create_engine(f"sqlite:///{tmp_path / name}", poolclass=NullPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def test_candidate_profile_reuses_only_active_source_evidence(monkeypatch, tmp_path):
    Session = sessions(tmp_path)
    monkeypatch.setattr(regimes, "SessionLocal", Session)
    source = {"id":"src-active","fingerprint":"fp-active","benchmark_id":"B","methodology_version":"v1","regime_counts":{"r1":20,"r2":20,"r3":20}}
    monkeypatch.setattr(regimes, "active_series", lambda **k: source)
    with Session() as db:
        db.add(M.Evidence(subject_fingerprint="cand",kind="market_regime_analysis",status="available",context_fingerprint="old",
                          value_json=json.dumps({"series":{"fingerprint":"fp-old"},"by_regime":{"r1":{"observations":10,"pnl_implied_sharpe":9}}}),
                          assumptions_json=json.dumps({"series_fingerprint":"fp-old"}),uncertainty_json="{}"))
        db.add(M.Evidence(subject_fingerprint="cand",kind="market_regime_analysis",status="available",context_fingerprint="new",
                          value_json=json.dumps({"series":{"fingerprint":"fp-active"},"overlap_observations":40,
                                                 "by_regime":{"r1":{"observations":10,"pnl_implied_sharpe":1},
                                                              "r2":{"observations":10,"pnl_implied_sharpe":-1},
                                                              "r3":{"observations":10,"pnl_implied_sharpe":.5}}}),
                          assumptions_json=json.dumps({"series_fingerprint":"fp-active"}),uncertainty_json="{}"))
        db.commit()
    out = regimes.candidate_profile("cand", region="USA")
    assert out["status"] == "available"
    assert out["profile"] == {"r1":1.0,"r2":-1.0,"r3":.5}
    assert out["source"]["fingerprint"] == "fp-active"


def test_regime_evidence_coverage_reports_candidate_debt_and_cells(monkeypatch, tmp_path):
    Session = sessions(tmp_path, "coverage.db")
    monkeypatch.setattr(regimes, "SessionLocal", Session)
    source = {"id":"src","fingerprint":"fp","benchmark_id":"B","methodology_version":"v1",
              "regime_counts":{"r1":100,"r2":80,"r3":60,"unclassified":20}}
    monkeypatch.setattr(regimes, "active_series", lambda **k: source)
    with Session() as db:
        for fp, cells in [("a", {"r1":1,"r2":2,"r3":3}), ("b", {"r1":1,"r2":2})]:
            by = {k:{"observations":10,"pnl_implied_sharpe":v} for k,v in cells.items()}
            db.add(M.Evidence(subject_fingerprint=fp,kind="market_regime_analysis",status="available",context_fingerprint=fp,
                              value_json=json.dumps({"series":{"fingerprint":"fp"},"by_regime":by}),
                              assumptions_json=json.dumps({"series_fingerprint":"fp"}),uncertainty_json="{}"))
        db.commit()
    out = regimes.evidence_coverage(region="USA", missing_candidate_analyses=2)
    assert out["status"] == "available"
    assert out["measured_candidates"] == 2
    assert out["missing_candidate_analyses"] == 2
    assert out["candidate_coverage_rate"] == .5
    assert out["coverage_debt"] == .5
    assert out["regime_measurements"]["r3"] == 1
    assert out["undermeasured_regimes"][0]["regime"] == "r3"


def test_regime_preserving_parent_selection_uses_measured_complementarity_only():
    rows = [
        {"expression":"rank(a)","_research_quality":1.0,"market_regime_profile":{"r1":1,"r2":1,"r3":1}},
        {"expression":"rank(b)","_research_quality":.9,"market_regime_profile":{"r1":-1,"r2":-1,"r3":-1}},
        {"expression":"rank(c)","_research_quality":.8,"market_regime_profile":{"r1":.9,"r2":.8,"r3":1}},
        {"expression":"rank(d)","_research_quality":.95,"market_regime_profile":{}},
    ]
    base = [rows[0], rows[3], rows[2]]
    picked, meta = evolution._regime_preserving_selection(rows, base, 3,
        {"regime_policy":"complementary","regime_pressure":.8},
        {"id":"src","fingerprint":"fp","regime_counts":{"r1":20,"r2":20,"r3":20}})
    exprs = [x["expression"] for x in picked]
    assert "rank(a)" in exprs and "rank(b)" in exprs
    assert meta["regime_preserved"] >= 2
    assert meta["measured_candidates"] == 3
    # Unknown evidence remains eligible through the ordinary base selector and is not assigned a zero profile.
    assert meta["unknown_candidates"] == 1


def test_controller_prioritizes_missing_regime_evidence_when_coverage_debt_is_high(monkeypatch):
    snapshot = {
        "fingerprint":"snap-regime","scope":{"region":"USA","delay":1},
        "priorities":{"evidence":1.0,"coverage":0.0,"novelty":0.0,"regime":1.0,"failure_avoidance":0.0,"user":0.0},
        "coverage":{"family_concentration":0.0,"catalog_field_coverage":{"coverage_debt":0.0,"underexplored_fields":[]},"top_cells":[]},
        "failure_index":{},
        "candidate_actions":[
            {"candidate_fingerprint":"a","fitness":1.0,"kind":"correlation","cost":1,"priority":20,"reason":"corr"},
            {"candidate_fingerprint":"b","fitness":1.0,"kind":"market_regime_analysis","cost":1,"priority":18,"reason":"regime"},
        ],
        "strategy_allocation":{"allocation":{}},
        "controller_learning":{"actions":{}},"controller_capacity":{},"hypothesis_family_state":{},
        "market_regime":{"status":"available","source":{"id":"src"},"coverage":{"status":"available","coverage_debt":.9,"undermeasured_regimes":[{"regime":"bear_high_vol"}]}},
        "dataset_relationships":{"edges":[],"nodes":[]},
    }
    monkeypatch.setattr(planner, "autonomous_snapshot", lambda **k: snapshot)
    monkeypatch.setattr(planner, "_candidate_family_and_fields", lambda:{"a":{"family":"fa","fields":[]},"b":{"family":"fb","fields":[]}})
    out = planner.build_autonomous_plan(fresh_budget=3, action_limit=2, region="USA", delay=1)
    assert out["actions"][0]["kind"] == "market_regime_analysis"
    assert out["actions"][0]["basis"]["regime_priority_bonus"] > 0
    assert out["regime_coverage_debt"] == .9
