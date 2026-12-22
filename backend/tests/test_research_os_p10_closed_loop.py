import json
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db import models as M
from app.experiment_core import planner


def sessions(tmp_path, name="research-os-p10-closed.db"):
    engine = create_engine(f"sqlite:///{tmp_path / name}", poolclass=NullPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def frozen_snapshot():
    return {
        "fingerprint":"snap-closed","scope":{"region":"USA","delay":1},
        "priorities":{"evidence":1.0,"coverage":1.0,"novelty":1.0,"failure_avoidance":1.0,"user":1.0},
        "coverage":{"family_concentration":.2,"catalog_field_coverage":{"coverage_debt":1.0,"underexplored_fields":[{"field":"f_new","dataset":"ds_new","trial_presence":0}]},"top_cells":[]},
        "failure_index":{},"candidate_actions":[],"strategy_allocation":{"allocation":{"typed_grammar":1}},
        "controller_learning":{"version":"controller-yield-v1","actions":{"evidence":{"posterior_mean":.5},"hypothesis_research":{"posterior_mean":.6}}},
        "hypothesis_family_state":{"level":{"success":1,"failure":1}},
    }


def test_closed_loop_plan_turns_real_coverage_debt_into_explicit_action(monkeypatch):
    monkeypatch.setattr(planner,"autonomous_snapshot",lambda **k:frozen_snapshot())
    monkeypatch.setattr(planner,"_candidate_family_and_fields",lambda:{})
    monkeypatch.setattr(planner,"_coverage_field_context",lambda *a,**k:{"available":True,"field":{"id":"f_new","dataset_id":"ds_new","type":"MATRIX","description":"new field"},"market":{"instrument":"EQUITY","region":"USA","delay":1,"universe":"TOP3000","neutralization":"INDUSTRY"},"coverage":.8,"date_coverage":.9})
    closed=planner.build_autonomous_plan(fresh_budget=4,action_limit=4,region="USA",delay=1,seed=4,autonomy_mode="closed_loop",hypothesis_limit=1,candidates_per_hypothesis=3)
    assert closed["autonomy_mode"] == "closed_loop"
    assert closed["actions"][0]["action_type"] == "hypothesis_research"
    assert closed["actions"][0]["field"] == "f_new"
    assert closed["actions"][0]["max_candidates"] == 3
    assert closed["coverage_directives"][0]["executable"] is True

    evidence=planner.build_autonomous_plan(fresh_budget=4,action_limit=4,region="USA",delay=1,seed=4,autonomy_mode="evidence_only")
    assert evidence["coverage_directives"][0]["executable"] is False
    assert not any(x.get("action_type")=="hypothesis_research" for x in evidence["actions"])


def test_closed_loop_execution_persists_reallocation_and_resume_state(monkeypatch,tmp_path):
    Session=sessions(tmp_path)
    monkeypatch.setattr(planner,"SessionLocal",Session)
    monkeypatch.setattr("app.experiment_core.repository.SessionLocal",Session)
    plan={"version":planner.AUTONOMOUS_CONTROLLER_VERSION,"snapshot_fingerprint":"closed-snap","seed":7,"scope":{"region":"USA","delay":1},
          "autonomy_mode":"closed_loop","fresh_budget":5,"action_limit":1,"priorities":{},"strategy_allocation":{"allocation":{}},"controller_learning":{},
          "actions":[{"action_type":"hypothesis_research","kind":"coverage_hypothesis","field":"f_new","dataset":"ds_new","field_meta":{"id":"f_new"},
                      "market":{"region":"USA","delay":1,"universe":"TOP3000","neutralization":"INDUSTRY"},"score":50,"basis":{},"max_candidates":2}],"coverage_directives":[]}
    monkeypatch.setattr(planner,"build_autonomous_plan",lambda **k:plan)
    created=planner.create_autonomous_run(fresh_budget=5,action_limit=1,seed=7,autonomy_mode="closed_loop")
    monkeypatch.setattr(planner,"_execute_hypothesis_research",lambda *a,**k:{"status":"available","fresh_calls":2,"hypothesis_id":3,"hypothesis_revision_id":4,"generated_candidates":2,"strategy_model_run_id":"m1","strategy_state_after":{"level":{"success":3}}})
    out=planner.execute_autonomous_run(created["run_id"],progress=lambda **k:None,should_cancel=lambda:False)
    assert out["status"] == "done"
    assert out["fresh_spent"] == 2
    assert out["history"][0]["action_type"] == "hypothesis_research"
    assert out["history"][0]["result"]["hypothesis_revision_id"] == 4
    assert len(out["strategy_reallocations"]) == 1
    assert out["strategy_reallocations"][0]["model_run_id"] == "m1"


def test_controller_learning_does_not_turn_runtime_failure_into_research_failure(monkeypatch,tmp_path):
    Session=sessions(tmp_path)
    monkeypatch.setattr(planner,"SessionLocal",Session)
    with Session() as db:
        state={"plan":{"scope":{"region":"USA","delay":1}},"history":[
            {"action_type":"hypothesis_research","fresh_spent":0,"result":{"status":"runtime_error","error":"network"}},
            {"action_type":"hypothesis_research","fresh_spent":2,"result":{"status":"available","simulation":{"completed_results":2,"passed":1}}},
        ]}
        db.add(M.OptimizerRun(public_id="auto_hist",experiment_id="",strategy="autonomous-controller",version="x",seed=1,budget=2,spent=2,status="done",state_json=json.dumps(state)))
        db.commit()
    learned=planner.controller_learning_state(region="USA",delay=1)["actions"]["hypothesis_research"]
    assert learned["actions"] == 2
    assert learned["operational_failures"] == 1
    assert learned["success"] > 1.0
    assert learned["failure"] == 1.0


def test_hypothesis_research_creates_revision_notebook_and_measured_result(monkeypatch,tmp_path):
    Session=sessions(tmp_path,"research-os-p10-hypothesis.db")
    monkeypatch.setattr(planner,"SessionLocal",Session)
    monkeypatch.setattr("app.experiment_core.repository.SessionLocal",Session)
    monkeypatch.setattr("app.research.studio.SessionLocal",Session)
    monkeypatch.setattr("app.db.base.SessionLocal",Session)
    monkeypatch.setattr(planner,"_select_hypothesis_candidates",lambda revision,**k:{"expressions":["rank(f_new)"],"selected":[],"state":{"level":{"success":1,"failure":1}}})
    monkeypatch.setattr("app.simulation.service.run_simulation",lambda **k:{"fresh_calls":1,"completed_results":1,"passed":1,"results":[{"expression":"rank(f_new)","passed":True,"fitness":1.1}]})
    action={"field":"f_new","dataset":"ds_new","field_meta":{"id":"f_new","field_id":"f_new","dataset_id":"ds_new","type":"MATRIX","description":"new input"},
            "market":{"instrument":"EQUITY","region":"USA","delay":1,"universe":"TOP3000","neutralization":"INDUSTRY"},"max_candidates":1,"snapshot_fingerprint":"s"}
    out=planner._execute_hypothesis_research(action,experiment_id="exp_test",remaining=2,seed=11,progress=lambda **k:None,should_cancel=lambda:False)
    assert out["status"] == "available" and out["fresh_calls"] == 1
    assert out["hypothesis_id"] > 0 and out["hypothesis_revision_id"] > 0
    assert out["notebook_entry_id"] > 0
    with Session() as db:
        assert db.query(M.SavedHypothesis).count() == 1
        assert db.query(M.HypothesisRevision).count() == 1
        assert db.query(M.NotebookEntry).filter(M.NotebookEntry.kind=="autonomous_evidence").count() == 1
        assert db.query(M.ModelRun).filter(M.ModelRun.kind=="autonomous-hypothesis-family-allocation").count() == 1


def test_closed_loop_refuses_silent_universe_substitution(monkeypatch,tmp_path):
    Session=sessions(tmp_path,"research-os-p10-market.db")
    monkeypatch.setattr(planner,"SessionLocal",Session)
    with Session() as db:
        db.add(M.FieldConcept(field_id="f_market",dataset_id="ds",description="x",type="MATRIX"))
        db.add(M.FieldAvailability(field_id="f_market",instrument="EQUITY",region="USA",delay=1,universe="TOP3000",coverage=.9,date_coverage=.8,available=True))
        db.commit()
    monkeypatch.setattr("app.catalog.service.account_options",lambda:[{"instrument":"EQUITY","region":"USA","delay":1,"universes":["TOP1000"],"neutralizations":["INDUSTRY"]}])
    bad=planner._coverage_field_context("f_market",region="USA",delay=1)
    assert bad["available"] is False
    assert "refusing silent universe substitution" in bad["reason"]
    monkeypatch.setattr("app.catalog.service.account_options",lambda:[{"instrument":"EQUITY","region":"USA","delay":1,"universes":["TOP3000"],"neutralizations":["SUBINDUSTRY","INDUSTRY"]}])
    good=planner._coverage_field_context("f_market",region="USA",delay=1)
    assert good["available"] is True
    assert good["market"]["universe"] == "TOP3000"
    assert good["market"]["neutralization"] == "SUBINDUSTRY"
