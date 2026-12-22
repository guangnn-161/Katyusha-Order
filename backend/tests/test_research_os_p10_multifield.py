import json
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db import models as M
from app.experiment_core import planner
from app.research import studio


def sessions(tmp_path, name="research-os-p10-multifield.db"):
    engine = create_engine(f"sqlite:///{tmp_path / name}", poolclass=NullPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def seed_pair(Session, *, second_universe="TOP3000"):
    with Session() as db:
        db.add_all([
            M.FieldConcept(field_id="f_a", dataset_id="ds_a", description="Analyst revisions", type="MATRIX"),
            M.FieldConcept(field_id="f_b", dataset_id="ds_b", description="Short borrow pressure", type="MATRIX"),
            M.FieldAvailability(field_id="f_a", instrument="EQUITY", region="USA", delay=1, universe="TOP3000", coverage=.9, date_coverage=.9, available=True),
            M.FieldAvailability(field_id="f_b", instrument="EQUITY", region="USA", delay=1, universe=second_universe, coverage=.8, date_coverage=.85, available=True),
            M.DatasetAvailability(dataset_id="ds_a", instrument="EQUITY", region="USA", delay=1, universe="TOP3000", coverage=.9, available=True),
            M.DatasetAvailability(dataset_id="ds_b", instrument="EQUITY", region="USA", delay=1, universe=second_universe, coverage=.8, available=True),
        ])
        db.commit()


def account_options():
    return [{"instrument":"EQUITY","region":"USA","delay":1,"universes":["TOP3000","TOP1000"],"neutralizations":["SUBINDUSTRY","INDUSTRY"]}]


def test_shared_pair_context_requires_exact_common_universe(monkeypatch, tmp_path):
    Session=sessions(tmp_path)
    seed_pair(Session)
    monkeypatch.setattr(planner,"SessionLocal",Session)
    monkeypatch.setattr("app.catalog.service.account_options",account_options)
    out=planner._shared_field_context(["f_a","f_b"],region="USA",delay=1,require_cross_dataset=True)
    assert out["available"] is True
    assert [x["id"] for x in out["fields"]] == ["f_a","f_b"]
    assert out["datasets"] == ["ds_a","ds_b"]
    assert out["market"]["universe"] == "TOP3000"
    assert out["market"]["neutralization"] == "SUBINDUSTRY"


def test_shared_pair_context_refuses_universe_substitution(monkeypatch, tmp_path):
    Session=sessions(tmp_path,"research-os-p10-multifield-bad.db")
    seed_pair(Session,second_universe="TOP1000")
    monkeypatch.setattr(planner,"SessionLocal",Session)
    monkeypatch.setattr("app.catalog.service.account_options",account_options)
    out=planner._shared_field_context(["f_a","f_b"],region="USA",delay=1,require_cross_dataset=True)
    assert out["available"] is False
    assert "shared synchronized" in out["reason"] or "refusing" in out["reason"]


def test_closed_loop_plan_creates_cross_dataset_pair_action(monkeypatch, tmp_path):
    Session=sessions(tmp_path,"research-os-p10-multifield-plan.db")
    seed_pair(Session)
    monkeypatch.setattr(planner,"SessionLocal",Session)
    monkeypatch.setattr("app.experiment_core.intelligence.SessionLocal",Session)
    monkeypatch.setattr("app.catalog.service.account_options",account_options)
    monkeypatch.setattr(planner,"_candidate_family_and_fields",lambda:{})
    monkeypatch.setattr(planner,"autonomous_snapshot",lambda **k:{
        "fingerprint":"pair-snap","scope":{"region":"USA","delay":1},
        "priorities":{"evidence":1.0,"coverage":1.0,"novelty":1.0,"failure_avoidance":1.0,"user":1.0},
        "coverage":{"family_concentration":.1,"catalog_field_coverage":{"coverage_debt":1.0,"underexplored_fields":[
            {"field":"f_a","dataset":"ds_a","trial_presence":0},{"field":"f_b","dataset":"ds_b","trial_presence":0}
        ]},"top_cells":[]},
        "failure_index":{},"candidate_actions":[],"strategy_allocation":{"allocation":{}},
        "controller_learning":{"actions":{"evidence":{"posterior_mean":.5},"hypothesis_research":{"posterior_mean":.6}}},
        "hypothesis_family_state":{}
    })
    out=planner.build_autonomous_plan(fresh_budget=6,action_limit=5,region="USA",delay=1,autonomy_mode="closed_loop",
                                      hypothesis_limit=0,multi_field_hypothesis_limit=1,pair_scope="cross_dataset",candidates_per_hypothesis=4)
    pair=[x for x in out["actions"] if x.get("kind")=="cross_dataset_hypothesis"]
    assert len(pair)==1
    action=pair[0]
    assert action["fields"] == ["f_a","f_b"]
    assert action["datasets"] == ["ds_a","ds_b"]
    assert action["market"]["universe"] == "TOP3000"
    assert action["cross_dataset"] is True
    assert out["pair_scope"] == "cross_dataset"
    assert len(out["multi_field_directives"]) >= 1


def test_studio_generates_genuine_cross_dataset_hypotheses_and_families(monkeypatch, tmp_path):
    Session=sessions(tmp_path,"research-os-p10-multifield-studio.db")
    with Session() as db:
        db.add_all([
            M.FieldConcept(field_id="f_a",dataset_id="ds_a",description="Analyst revisions",type="MATRIX"),
            M.FieldConcept(field_id="f_b",dataset_id="ds_b",description="Short borrow pressure",type="MATRIX"),
        ]);db.commit()
    monkeypatch.setattr(studio,"SessionLocal",Session)
    hypotheses=studio.suggest_hypotheses([
        {"id":"f_a","dataset_id":"ds_a","type":"MATRIX","description":"Analyst revisions"},
        {"id":"f_b","dataset_id":"ds_b","type":"MATRIX","description":"Short borrow pressure"},
    ],{"region":"USA","delay":1},limit=10)
    pair=[h for h in hypotheses if len(h.get("source_fields") or [])==2]
    assert pair
    assert pair[0]["hypothesis_kind"].startswith("cross_dataset")
    fam=studio.implementation_families(pair[0],{"fields":[
        {"id":"f_a","dataset_id":"ds_a","type":"MATRIX"},
        {"id":"f_b","dataset_id":"ds_b","type":"MATRIX"},
    ]})
    multi=[x for x in fam if len(x.get("field_slots") or [])==2]
    assert {x["family"] for x in multi} >= {"interaction","joint_state","relative_change","co_extreme"}


def test_candidate_selection_can_be_forced_to_use_both_fields(monkeypatch):
    revision={"id":7,"implementation_families":[
        {"family":"level","field_slots":[{"field_id":"f_a","type":"MATRIX"}],"skeleton":"rank({f_a})"},
        {"family":"interaction","field_slots":[{"field_id":"f_a","type":"MATRIX"},{"field_id":"f_b","type":"MATRIX"}],"skeleton":"subtract(rank({f_a}), rank({f_b}))"},
        {"family":"joint_state","field_slots":[{"field_id":"f_a","type":"MATRIX"},{"field_id":"f_b","type":"MATRIX"}],"skeleton":"rank(add(rank({f_a}), rank({f_b})))"},
    ]}
    monkeypatch.setattr(planner,"hypothesis_family_state",lambda **k:{"interaction":{"success":1,"failure":1},"joint_state":{"success":1,"failure":1}})
    monkeypatch.setattr("app.generation.service.validate_expressions",lambda exprs,*a,**k:{"results":[{"expr":x,"ok":True} for x in exprs]})
    monkeypatch.setattr("app.experiment_core.repository.proposal",lambda *a,**k:None)
    out=planner._select_hypothesis_candidates(revision,max_candidates=3,region="USA",delay=1,seed=4,experiment_id="e",require_multi_field=True)
    assert out["expressions"]
    assert all("f_a" in x and "f_b" in x for x in out["expressions"])
    assert all(x["family"]!="level" for x in out["selected"])

def test_pair_selection_avoids_field_reuse_until_needed(monkeypatch):
    under=[
        {"field":"a1","dataset":"A","trial_presence":0},{"field":"a2","dataset":"A","trial_presence":0},
        {"field":"b1","dataset":"B","trial_presence":0},{"field":"b2","dataset":"B","trial_presence":0},
    ]
    graph={"edges":[{"source":"A","target":"B","coavailable_contexts":3,"paired_trials":0}]}
    def ctx(ids,**kwargs):
        return {"available":True,"fields":[{"id":x,"dataset_id":"A" if x.startswith("a") else "B","type":"MATRIX"} for x in ids],
                "datasets":["A","B"],"market":{"instrument":"EQUITY","region":"USA","delay":1,"universe":"TOP3000","neutralization":"INDUSTRY"},
                "coverage":1.0,"date_coverage":1.0}
    monkeypatch.setattr(planner,"_shared_field_context",ctx)
    _d, actions=planner._multi_field_closed_actions(under=under,region="USA",delay=1,pair_limit=2,pair_scope="cross_dataset",
        candidates_per_hypothesis=2,user_fields=set(),user_datasets=set(),priorities={"coverage":1,"novelty":1,"user":1},
        multi_hypothesis_prior=.5,cross_hypothesis_prior=.5,snapshot_fingerprint="s",relationship_graph=graph)
    assert len(actions)==2
    assert set(actions[0]["fields"]).isdisjoint(set(actions[1]["fields"]))


def test_controller_learning_tracks_cross_dataset_yield_separately(monkeypatch,tmp_path):
    Session=sessions(tmp_path,"research-os-p10-mode-learning.db")
    monkeypatch.setattr(planner,"SessionLocal",Session)
    with Session() as db:
        state={"plan":{"scope":{"region":"USA","delay":1}},"history":[
            {"action_type":"hypothesis_research","kind":"cross_dataset_hypothesis","fields":["f_a","f_b"],"fresh_spent":2,
             "result":{"status":"available","fields":["f_a","f_b"],"cross_dataset":True,"simulation":{"completed_results":2,"passed":1}}},
            {"action_type":"hypothesis_research","kind":"coverage_hypothesis","field":"f_c","fresh_spent":1,
             "result":{"status":"available","fields":["f_c"],"cross_dataset":False,"simulation":{"completed_results":1,"passed":0}}},
        ]}
        db.add(M.OptimizerRun(public_id="learn_pair",experiment_id="",strategy="autonomous-controller",version="x",seed=1,budget=3,spent=3,status="done",state_json=json.dumps(state)))
        db.commit()
    learned=planner.controller_learning_state(region="USA",delay=1)
    assert learned["version"] == "controller-yield-v2"
    assert learned["hypothesis_modes"]["cross_dataset"]["actions"] == 1
    assert learned["hypothesis_modes"]["single_field"]["actions"] == 1
    assert learned["hypothesis_modes"]["cross_dataset"]["posterior_mean"] > learned["hypothesis_modes"]["single_field"]["posterior_mean"]

def test_controller_capacity_promotes_only_after_healthy_history(monkeypatch,tmp_path):
    Session=sessions(tmp_path,"research-os-p10-capacity.db")
    monkeypatch.setattr(planner,"SessionLocal",Session)
    with Session() as db:
        for i,tp in enumerate((15.0,18.0,20.0)):
            state={"plan":{"scope":{"region":"USA","delay":1}},"history":[{
                "action_type":"hypothesis_research","fresh_spent":2,"result":{"status":"available","simulation":{"orchestration":{
                    "throughput_per_min":tp,"final_concurrency":2,"final_batch_size":4,"throttle_events":0,"retried_configs":0,"recovered_configs":0
                }}}
            }]}
            db.add(M.OptimizerRun(public_id=f"cap_{i}",experiment_id="",strategy="autonomous-controller",version="x",seed=i,budget=2,spent=2,status="done",state_json=json.dumps(state)))
        db.commit()
    state=planner.controller_capacity_state(region="USA",delay=1)
    assert state["observations"] == 3
    assert state["recommended_profile"] == "balanced"
    assert state["median_throughput_per_min"] == 18.0


def test_controller_capacity_stays_conservative_with_throttling(monkeypatch,tmp_path):
    Session=sessions(tmp_path,"research-os-p10-capacity-throttle.db")
    monkeypatch.setattr(planner,"SessionLocal",Session)
    with Session() as db:
        for i in range(4):
            state={"plan":{"scope":{"region":"USA","delay":1}},"history":[{
                "action_type":"hypothesis_research","fresh_spent":2,"result":{"status":"available","simulation":{"orchestration":{
                    "throughput_per_min":30.0,"final_concurrency":3,"final_batch_size":6,"throttle_events":1 if i==0 else 0
                }}}
            }]}
            db.add(M.OptimizerRun(public_id=f"th_{i}",experiment_id="",strategy="autonomous-controller",version="x",seed=i,budget=2,spent=2,status="done",state_json=json.dumps(state)))
        db.commit()
    state=planner.controller_capacity_state(region="USA",delay=1)
    assert state["throttle_rate"] == .25
    assert state["recommended_profile"] == "economy"
