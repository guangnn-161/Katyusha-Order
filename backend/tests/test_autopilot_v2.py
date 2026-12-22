import copy
import json
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.db.base import Base
from app.forge import checkpoints, service as s


@pytest.fixture
def experiment(tmp_path,monkeypatch):
    engine=create_engine(f"sqlite:///{tmp_path/'forge.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(checkpoints,"SessionLocal",sessionmaker(engine,expire_on_commit=False))
    fields=[{"id":"x","type":"MATRIX"},{"id":"y","type":"VECTOR"}]
    expressions=[f"ts_mean(x, {i+2})" for i in range(40)]
    monkeypatch.setattr(s.catalog,"local_fields",lambda *a,**k:fields)
    monkeypatch.setattr(s,"_context_policy",lambda *a,**k:{"universes":["U1","U2"],"neutralizations":["N1","N2"],"primary_universe":"U1"})
    monkeypatch.setattr(s,"_proposal_pool",lambda *a,**k:(expressions,{e:"typed_grammar" for e in expressions},{"typed_grammar":40}))
    monkeypatch.setattr(s.generation,"validate_expressions",lambda es,*a,**k:{"results":[{"expr":e,"ok":True} for e in es]})
    monkeypatch.setattr(s.generation,"_regular_operator_catalog",lambda:[])
    calls=[]
    def simulate(**kw):
        calls.append(copy.deepcopy(kw["explicit_configs"]))
        return {"results":[dict(c,sharpe=2.,fitness=1.3,passed=True,test={"sharpe":1.8} if kw["test_period"]!="P0Y0M0D" else None) for c in kw["explicit_configs"]]}
    monkeypatch.setattr(s.simulation,"run_simulation",simulate)
    request=dict(dataset_ids=["test"],region="USA",delay=1,universe="U1",candidate_budget=40,seed=12)
    yield request,calls
    engine.dispose()


def test_zero_metrics_and_missing_corr_are_distinct():
    zero={"sharpe":0,"fitness":0,"expr":"rank(x)"}
    assert s._row_score(zero)>s._row_score({})
    assert s._row_score(dict(zero,prod_corr=0))>s._row_score(zero)
    assert s._number(float("nan")) is None


def test_http_start_poll_and_ledger(experiment, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.modules import forge
    request, _ = experiment
    saved = {}
    def submit(kind, task, **kwargs):
        result = task(lambda **_: None, lambda: False)
        saved.update(id="test-job", status="done", result=result,
                     run_id=kwargs["checkpoint"]["run_id"])
        return "test-job"
    monkeypatch.setattr(forge.jobs, "submit", submit)
    monkeypatch.setattr(forge.jobs, "get", lambda _: dict(saved))
    monkeypatch.setattr(forge.jobs, "is_active", lambda _: False)
    app = FastAPI()
    app.include_router(forge.router, prefix="/api/forge")
    with TestClient(app) as client:
        started = client.post("/api/forge/run", json=request)
        assert started.status_code == 200, started.text
        run_id = started.json()["run_id"]
        status = client.get("/api/forge/jobs/test-job")
        assert status.status_code == 200, status.text
        assert status.json()["status"] == "done"
        ledger = client.get(f"/api/forge/runs/{run_id}/ledger")
        assert ledger.status_code == 200, ledger.text
        assert ledger.json()["total"] == 40


def test_unique_contexts_and_holdout_never_change_selection_score():
    row=dict(expr="rank(x)",sharpe=2,fitness=1.2,universe="U1",neutralization="N1")
    baseline=s._aggregate([row])[0]
    duplicate=s._aggregate([row,row,dict(row,stage="holdout",sharpe=90,test_period="P1Y")])[0]
    assert duplicate["contexts"]==1
    assert duplicate["robust_score"]==baseline["robust_score"]
    assert len(duplicate["holdout"])==1


def test_budget_and_saved_completed_run(experiment):
    request,calls=experiment
    result=s.run(**request,configuration_budget=45)
    assert sum(map(len,calls))<=45
    frozen=checkpoints.load(result["run_id"])
    count=len(calls)
    assert s.run(**request,run_id=result["run_id"])==result
    assert len(calls)==count
    assert frozen["operator_contracts"]==[]
    assert len(result["ledger"])==40


def test_resume_uses_frozen_proposals_and_does_not_repeat_completed_batch(experiment,monkeypatch):
    request,calls=experiment
    def progress(**kw):
        if kw.get("message","").startswith("Baseline · 30/"):
            raise RuntimeError("synthetic process interruption")
    with pytest.raises(RuntimeError,match="synthetic"):
        s.run(**request,progress=progress)
    identity=checkpoints.recent()[0]["id"]
    state=checkpoints.load(identity)
    assert state["stages"]["baseline"]["next"]==30
    monkeypatch.setattr(s,"_proposal_pool",lambda *a,**k:pytest.fail("Resume regenerated candidates"))
    first=copy.deepcopy(calls[0])
    result=s.run(**request,run_id=identity)
    assert calls.count(first)==1
    assert result["configurations_reserved"]<=80


def test_negative_is_resimulated_before_promotion(experiment,monkeypatch):
    request,calls=experiment
    def simulate(**kw):
        calls.append(copy.deepcopy(kw["explicit_configs"]))
        return {"results":[dict(c,sharpe=2. if c["expr"].startswith("-(") else -2.,fitness=1.3,passed=False) for c in kw["explicit_configs"]]}
    monkeypatch.setattr(s.simulation,"run_simulation",simulate)
    out=s.run(**request)
    state=checkpoints.load(out["run_id"])
    assert state["promoted"]
    assert all(e.startswith("-(") for e in state["promoted"])
    assert all(any(r["expr"]==e and r["stage"]=="inversion" for r in state["rows"]) for e in state["promoted"])


def test_priors_are_scoped(experiment):
    request,_=experiment
    result=s.run(**request)
    scope=checkpoints.load(result["run_id"])["scope"]
    assert checkpoints.priors(["typed_grammar"],scope)["typed_grammar"]["success"]>1
    assert checkpoints.priors(["typed_grammar"],"EQUITY:EUR:D1:U1")["typed_grammar"]["success"]==1


def test_weak_population_does_not_force_promotions(experiment,monkeypatch):
    request,_=experiment
    monkeypatch.setattr(s.simulation,"run_simulation",lambda **kw:{"results":[dict(c,sharpe=0,fitness=0) for c in kw["explicit_configs"]]})
    result=s.run(**request)
    assert result["stage1_survivors"]==0
    assert result["configurations_reserved"]==40


def test_fetched_history_saves_zero_and_orders_dates():
    import pandas as pd
    from app.simulation.history import fetched_history
    history=fetched_history({"pnl":pd.DataFrame([{"date":"2020-01-02","pnl":4},{"date":"2020-01-01","pnl":0}]),
                             "stats":pd.DataFrame([{"year":2020,"pnl":4}])})
    assert history["pnl"]["points"][0]["pnl"]==0
    assert history["yearly"][0]["year"]==2020
    indexed=fetched_history({"pnl":pd.DataFrame([{"date":"2020-01-01","pnl":0},{"date":"2020-01-02","pnl":4}]).set_index("date"),
                             "stats":pd.DataFrame([{"year":2020,"pnl":4}])})
    assert indexed==history


def test_ai_review_requires_complete_ids_and_reuses_exact_audit(experiment,monkeypatch):
    from types import SimpleNamespace
    from app.forge import review
    import llm_providers as L
    import keys
    monkeypatch.setattr(review,"SessionLocal",checkpoints.SessionLocal)
    monkeypatch.setattr(keys,"get_preferred",lambda:"test")
    monkeypatch.setattr(L,"default_chain",lambda _: [SimpleNamespace(name="test",model="mock")])
    calls=[]
    class MockLLM:
        def __init__(self,chain): pass
        def generate_list(self,prompt,**kw):
            calls.append(prompt)
            return SimpleNamespace(expressions=["0|||Economic mechanism needs a falsification test."],provider="test",model="mock")
    monkeypatch.setattr(L,"MultiLLM",MockLLM)
    rows=[{"expression":"rank(x)","mean_sharpe":2}]
    first=review.review(rows,"test",lambda:False)
    assert review.review(rows,"test",lambda:False)==first
    assert len(calls)==1
    with pytest.raises(ValueError,match="incomplete"):
        review.review(rows+[dict(rows[0],expression="zscore(x)")],"test",lambda:False)


def test_requested_test_period_reaches_finalist_simulation_and_checkpoint(experiment,monkeypatch):
    request,_=experiment
    periods=[]
    def simulate(**kw):
        periods.append(kw['test_period'])
        return {'results':[dict(c,sharpe=2.,fitness=1.3,test={'sharpe':1.8} if kw['test_period']=='P6Y0M0D' else None) for c in kw['explicit_configs']]}
    monkeypatch.setattr(s.simulation,'run_simulation',simulate)
    result=s.run(**{**request,'holdout_years':6})
    assert 'P0Y0M0D' in periods and 'P6Y0M0D' in periods
    saved=checkpoints.load(result['run_id'])
    assert saved['stages']['holdout']['test_period']=='P6Y0M0D'
    assert result['test_period_configurations']>0 and result['test_period_status']=='recorded'
    assert all(r['test_period']=='P6Y0M0D' for r in saved['rows'] if r['stage']=='holdout')


def test_no_silent_test_period_skip_with_insufficient_budget(experiment):
    request,_=experiment
    with pytest.raises(ValueError,match='finalist validation'):
        s.run(**{**request,'configuration_budget':40,'holdout_years':2})


def test_new_api_requests_have_fresh_seeds_and_explicit_seed_replays():
    from app.modules.forge import ForgeReq
    seeds={ForgeReq(dataset_ids=['test']).seed for _ in range(20)}
    assert len(seeds)==20
    assert ForgeReq(dataset_ids=['test'],seed=42).seed==42
