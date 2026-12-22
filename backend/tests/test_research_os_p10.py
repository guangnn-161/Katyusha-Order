import json
import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db import models as M
from app.analytics import service as analytics
from app.experiment_core import planner
from app.portfolio import service as portfolio


def sessions(tmp_path, name="research-os-p10.db"):
    engine = create_engine(f"sqlite:///{tmp_path / name}", poolclass=NullPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def test_combined_portfolio_backtest_uses_aligned_daily_pnl(monkeypatch):
    idx = pd.to_datetime(["2026-01-01","2026-01-02","2026-01-03","2026-01-04"])
    pivot = pd.DataFrame({"a":[0,1,3,2],"b":[0,2,1,5]}, index=idx)
    monkeypatch.setattr(analytics, "_load_pnl_pivot", lambda ids, years=4, progress=None: (pivot[list(ids)], []))
    out = analytics.portfolio_backtest(["a","b"],[.25,.75],years=4)
    assert out["available"] is True
    # daily a=[1,2,-1], b=[2,-1,4] => weighted=[1.75,-.25,2.75]
    assert abs(out["combined_cumulative_pnl"] - 4.25) < 1e-12
    assert out["observations"] == 3
    assert out["component_contributions"]["a"]["weight"] == .25
    assert "not an average" in out["note"]


def test_portfolio_objectives_include_dataset_and_robustness_without_hiding_constraints():
    rows=[]
    for aid, datasets, robust, vec, fit in [
        ("a",["ds1"],1.0,[0,0],1.5),("b",["ds2"],.8,[2,0],1.2),("c",["ds1"],.2,[0,2],.9)
    ]:
        rows.append({"alpha_id":aid,"fitness":fit,"sharpe":fit+.3,"turnover":.1,"passed_gate":True,
                     "provenance_complete":True,"datasets":datasets,"robustness_evidence_fraction":robust,
                     "robustness_evidence_debt":1,"dna_vector":vec})
    corr={"alpha_ids":["a","b","c"],"matrix":[[1,.1,.2],[.1,1,.3],[.2,.3,1]],"days":500}
    out=portfolio.evolve_sets(rows,corr,max_members=2,population=12,generations=2,seed=3,
                              min_robustness_evidence=.5,min_unique_datasets=2)
    assert out["frontier"]
    assert all(g["feasible"] for g in out["frontier"])
    assert all(g["objectives"]["unique_datasets"] >= 2 for g in out["frontier"])
    assert {x["name"] for x in out["dimensions"]} >= {"dataset_diversity","robustness_evidence_fraction"}


def test_strategy_allocation_is_reproducible_and_keeps_exploration_floor(monkeypatch):
    prior={a:{"success":2.0,"failure":2.0,"proposals":4,"simulated":2,"passed":1} for a in planner.AUTONOMOUS_STRATEGIES}
    prior["typed_grammar"]["success"]=20.0
    monkeypatch.setattr(planner,"proposal_strategy_state",lambda **k: prior)
    a=planner.strategy_allocation(21,seed=71,exploration_floor=1)
    b=planner.strategy_allocation(21,seed=71,exploration_floor=1)
    assert a["allocation"] == b["allocation"]
    assert all(a["allocation"][arm] >= 1 for arm in planner.AUTONOMOUS_STRATEGIES)
    assert sum(a["allocation"].values()) == 21


def test_autonomous_plan_is_deterministic_from_frozen_snapshot(monkeypatch):
    snapshot={
        "fingerprint":"frozen-123","scope":{"region":"USA","delay":1},
        "priorities":{"evidence":1.0,"coverage":1.0,"novelty":1.0,"failure_avoidance":1.0,"user":1.0},
        "coverage":{"family_concentration":.7,"catalog_field_coverage":{"coverage_debt":.5,"underexplored_fields":[{"field":"field_b","dataset":"ds2","trial_presence":0}]},"top_cells":[{"family_fingerprint":"fam-a","trials":10}]},
        "failure_index":{"fam-a":{"risk":.6}},
        "candidate_actions":[{"candidate_fingerprint":"ca","fitness":1.5,"kind":"settings_sensitivity","cost":3,"priority":20,"reason":"test"},
                             {"candidate_fingerprint":"cb","fitness":1.2,"kind":"correlation","cost":1,"priority":18,"reason":"test2"}],
        "strategy_allocation":{"allocation":{"typed_grammar":3}},
    }
    monkeypatch.setattr(planner,"autonomous_snapshot",lambda **k: snapshot)
    monkeypatch.setattr(planner,"_candidate_family_and_fields",lambda:{"ca":{"family":"fam-a","fields":["field_a"]},"cb":{"family":"fam-b","fields":["field_b"]}})
    a=planner.build_autonomous_plan(fresh_budget=8,action_limit=2,region="USA",delay=1,seed=9,user_fields=["field_b"])
    b=planner.build_autonomous_plan(fresh_budget=8,action_limit=2,region="USA",delay=1,seed=9,user_fields=["field_b"])
    assert a == b
    assert a["snapshot_fingerprint"] == "frozen-123"
    assert a["actions"][0]["candidate_fingerprint"] == "cb"
    assert a["coverage_directives"][0]["executable"] is False


def test_autonomous_run_persists_pause_and_resumes_same_plan(monkeypatch, tmp_path):
    Session=sessions(tmp_path)
    monkeypatch.setattr(planner,"SessionLocal",Session)
    monkeypatch.setattr("app.experiment_core.repository.SessionLocal",Session)
    plan={"version":planner.AUTONOMOUS_CONTROLLER_VERSION,"snapshot_fingerprint":"snap","seed":4,"scope":{"region":"USA","delay":1},
          "fresh_budget":5,"action_limit":2,"priorities":{},"strategy_allocation":{"allocation":{}},
          "actions":[{"candidate_fingerprint":"a","kind":"correlation","score":10,"basis":{}},
                     {"candidate_fingerprint":"b","kind":"pnl_statistics","score":9,"basis":{}}],"coverage_directives":[]}
    monkeypatch.setattr(planner,"build_autonomous_plan",lambda **k: plan)
    created=planner.create_autonomous_run(fresh_budget=5,action_limit=2,seed=4)
    calls=[]
    def fake_action(fp,kind,**kwargs):
        calls.append((fp,kind)); return {"status":"available","fresh_calls":1}
    monkeypatch.setattr("app.experiment_core.robustness.execute_action",fake_action)
    checks=[False,True]
    def cancel_once(): return checks.pop(0) if checks else True
    first=planner.execute_autonomous_run(created["run_id"],progress=lambda **k:None,should_cancel=cancel_once)
    assert first["status"] == "paused"
    assert first["next_index"] == 1
    assert calls == [("a","correlation")]
    second=planner.execute_autonomous_run(created["run_id"],progress=lambda **k:None,should_cancel=lambda:False)
    assert second["status"] == "done"
    assert second["next_index"] == 2
    assert calls == [("a","correlation"),("b","pnl_statistics")]
    assert second["plan"]["snapshot_fingerprint"] == "snap"
