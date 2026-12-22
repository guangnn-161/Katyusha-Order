import json

from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db import models as M
from app.experiment_core import robustness, diagnostics, repository


def sessions(tmp_path, name="research-os-p6.db"):
    engine=create_engine(f"sqlite:///{tmp_path / name}",poolclass=NullPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine,expire_on_commit=False)


def seed(Session, expression="group_neutralize(ts_rank(field_a, 20), industry)"):
    with Session() as db:
        db.add(M.FieldConcept(field_id="field_a",dataset_id="d1",description="field",type="MATRIX",nature="test"))
        for name,sig in [("group_neutralize","group_neutralize(x, group)"),("ts_rank","ts_rank(x, d)"),("rank","rank(x)")]:
            params=[]
            if name=="group_neutralize":params=[{"name":"x","kind":"positional","required":True},{"name":"group","kind":"positional","required":True}]
            elif name=="ts_rank":params=[{"name":"x","kind":"positional","required":True},{"name":"d","kind":"positional","required":True}]
            else:params=[{"name":"x","kind":"positional","required":True}]
            db.add(M.OperatorRef(name=name,scope="REGULAR",signature=sig,params_json=json.dumps(params)))
        fp,_=repository.upsert_candidate(expression) if False else ("cand",None)
        db.add(M.Candidate(fingerprint="cand",grammar="regular-v1",canonical_expression=expression,expression=expression))
        db.add(M.Configuration(fingerprint="cfg",payload_json=json.dumps({"instrument":"EQUITY","region":"USA","delay":1,"universe":"TOP3000","neutralization":"INDUSTRY","decay":4,"truncation":.08})))
        db.add(M.Trial(fingerprint="trial",candidate_fingerprint="cand",configuration_fingerprint="cfg",status="done",alpha_id="A1",result_json=json.dumps({"alpha_id":"A1","fitness":1.2,"sharpe":1.5,"turnover":.2,"returns":.1,"passed":True,"passed_gate":True})))
        db.add(M.SimResult(alpha_id="A1",expression=expression,region="USA",delay=1,universe="TOP3000",neutralization="INDUSTRY",fitness=1.2,sharpe=1.5,turnover=.2,returns=.1,evidence_json="{}"))
        db.commit()


def patch_sessions(monkeypatch, Session):
    monkeypatch.setattr(robustness,"SessionLocal",Session)
    monkeypatch.setattr(diagnostics,"SessionLocal",Session)
    monkeypatch.setattr(repository,"SessionLocal",Session)


def test_expression_debugger_returns_typed_tree(monkeypatch,tmp_path):
    Session=sessions(tmp_path);patch_sessions(monkeypatch,Session);seed(Session)
    out=diagnostics.expression_structure("cand")
    assert out["status"]=="available"
    assert out["nodes"][0]["path_text"]=="root"
    assert any(x["operator"]=="ts_rank" and x["is_evaluable_subexpression"] for x in out["nodes"])
    assert "hidden intermediate" in out["methodology"]


def test_sensitivity_matrix_is_local_and_budgeted(monkeypatch,tmp_path):
    Session=sessions(tmp_path);patch_sessions(monkeypatch,Session);seed(Session)
    monkeypatch.setattr(robustness,"evidence_debt",lambda fp:[])
    monkeypatch.setattr(robustness.engine,"valid_universes",lambda *a:["TOP3000","TOP1000"])
    monkeypatch.setattr(robustness.engine,"valid_neutralizations",lambda *a:{"INDUSTRY","SECTOR"})
    calls=[]
    def fake_run(expr,cfg,**kwargs):
        ov=kwargs.get("overrides") or {};calls.append((expr,ov))
        fit=1.0 + .01*len(calls)
        return {"fresh_calls":1,"cache_hits":0,"results":[{"alpha_id":f"X{len(calls)}","fitness":fit,"sharpe":1.1,"turnover":.2,"returns":.05,"passed":True}]}
    monkeypatch.setattr(robustness,"_run",fake_run)
    out=robustness.execute_action("cand","sensitivity_matrix",max_fresh=5)
    assert out["fresh_calls"]==5
    assert len(calls)==5
    assert out["value"]["axes"]["baseline"][0]["fitness"]==1.2
    assert "decay_truncation" in out["value"]["axes"]
    with Session() as db:
        ev=db.query(M.Evidence).filter_by(subject_fingerprint="cand",kind="sensitivity_matrix").one()
        assert ev.status=="available"


def test_regime_analysis_never_invents_market_regime(monkeypatch,tmp_path):
    Session=sessions(tmp_path);patch_sessions(monkeypatch,Session);seed(Session)
    yearly=[{"year":2022,"sharpe":1.2,"returns":.08},{"year":2023,"sharpe":-.2,"returns":-.01},{"year":2024,"sharpe":1.8,"returns":.12}]
    with Session() as db:
        row=db.query(M.SimResult).filter_by(alpha_id="A1").one();row.evidence_json=json.dumps({"pnl_cache":{"yearly":yearly}});db.commit()
    monkeypatch.setattr(robustness.engine,"alpha_yearly",lambda *_: (_ for _ in ()).throw(AssertionError("should use local cache")))
    out=robustness.execute_action("cand","regime_analysis",max_fresh=1)
    assert out["fresh_calls"]==0 and out["cache_hits"]==1
    value=out["value"]
    assert value["year_count"]==3
    assert value["market_regime"]["status"]=="unavailable"
    assert "not market regime labels" in value["methodology"]


def test_debugger_node_evaluations_are_labeled_standalone(monkeypatch,tmp_path):
    Session=sessions(tmp_path);patch_sessions(monkeypatch,Session);seed(Session)
    def fake_run(expr,cfg,**kwargs):
        return {"fresh_calls":1,"cache_hits":0,"results":[{"fitness":.9,"sharpe":1.0,"turnover":.2,"returns":.03,"passed":False}]}
    monkeypatch.setattr(robustness,"_run",fake_run)
    out=robustness.execute_action("cand","expression_debugger",max_fresh=2)
    assert 1 <= out["fresh_calls"] <= 2
    assert any(x["source"]=="subexpression_simulation" for x in out["value"]["evaluations"])
    assert "not direct observations" in out["value"]["methodology"]


def test_failure_analyzer_separates_brain_runtime_and_derived():
    summary={
        "explicit_gate_failures":["LOW_SHARPE","HIGH_TURNOVER","WEIGHT_CONCENTRATION","PROD_CORRELATION"],
        "runtime_failures":[{"error_class":"Timeout"}],
        "observations":[{"kind":"parameter_sensitivity","retention_mean":.72},{"kind":"correlation","prod_corr":.5}],
        "baseline":{"result":{}},"missing_evidence":["region_transfer"],
    }
    out=diagnostics.failure_analysis(summary)
    cats={x["category"] for x in out["explicit_brain_gate_categories"]}
    assert {"performance","turnover","concentration","correlation"}.issubset(cats)
    assert out["runtime_failures"][0]["error_class"]=="Timeout"
    assert any(x["kind"]=="parameter_stability" for x in out["derived_measurements"])
    assert out["evidence_gaps"]==["region_transfer"]
