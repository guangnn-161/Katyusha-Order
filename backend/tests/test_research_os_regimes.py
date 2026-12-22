import json
import math
import pandas as pd

from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db import models as M
from app.experiment_core import regimes, robustness, planner
from app.portfolio import service as portfolio


def sessions(tmp_path, name="research-os-regimes.db"):
    engine=create_engine(f"sqlite:///{tmp_path / name}",poolclass=NullPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine,expire_on_commit=False)


def benchmark_rows(n=420):
    start=pd.Timestamp("2024-01-01")
    rows=[]; level=100.0
    for i in range(n):
        # deterministic alternation creates trend/volatility variety without randomness
        if i < 140: ret=0.001 + (0.0003 if i%2 else -0.0002)
        elif i < 280: ret=-0.0012 + (0.004 if i%2 else -0.004)
        else: ret=0.0001 + (0.001 if i%3==0 else -0.0004)
        level *= 1.0 + ret
        rows.append({"date":str((start+pd.Timedelta(days=i)).date()),"close":level,"liquidity_stress":float(i%37)})
    return rows


def patch(monkeypatch, Session):
    monkeypatch.setattr(regimes,"SessionLocal",Session)
    monkeypatch.setattr(robustness,"SessionLocal",Session)
    monkeypatch.setattr(planner,"SessionLocal",Session)
    monkeypatch.setattr(portfolio,"SessionLocal",Session)


def test_imported_benchmark_creates_causal_independent_regimes(monkeypatch,tmp_path):
    Session=sessions(tmp_path);patch(monkeypatch,Session)
    out=regimes.import_series(region="USA",benchmark_id="SPY_TEST",rows=benchmark_rows(),source_name="test benchmark")
    assert out["active"] is True
    assert out["methodology_version"]==regimes.REGIME_METHOD_VERSION
    assert out["point_count"]>300
    assert sum(out["regime_counts"].values())==out["point_count"]
    assert any(k!="unclassified" for k in out["regime_counts"])
    active=regimes.active_series(region="USA")
    assert active["fingerprint"]==out["fingerprint"]
    with Session() as db:
        first_classified=db.query(M.MarketRegimePoint).filter(M.MarketRegimePoint.regime_label!="unclassified").order_by(M.MarketRegimePoint.date).first()
        assert first_classified is not None
        assert first_classified.realized_volatility is not None


def test_market_regime_analysis_aligns_alpha_only_after_market_labels(monkeypatch,tmp_path):
    Session=sessions(tmp_path,"analysis.db");patch(monkeypatch,Session)
    source=regimes.import_series(region="USA",benchmark_id="BENCH",rows=benchmark_rows())
    dates=pd.date_range("2024-01-01",periods=420,freq="D")
    # cumulative alpha pnl; service will difference it after independent market labels exist
    cumulative=[]; x=0.0
    for i,_ in enumerate(dates):
        x += 1.0 if i<140 else (-0.3 if i<280 else 0.2)
        cumulative.append(x)
    pivot=pd.DataFrame({"A1":cumulative},index=dates)
    monkeypatch.setattr("app.analytics.service._load_pnl_pivot",lambda ids,years=10,progress=None:(pivot,[]))
    out=regimes.analyze_alpha("A1",region="USA",series_id=source["id"])
    assert out["status"]=="available"
    assert out["overlap_observations"]>100
    assert out["by_regime"]
    assert "Market labels never use alpha PnL" in out["methodology"]


def seed_candidate(Session):
    with Session() as db:
        expr="rank(field_a)"
        db.add(M.FieldConcept(field_id="field_a",dataset_id="d1",description="field",type="MATRIX"))
        db.add(M.Candidate(fingerprint="cand",grammar="regular-v1",canonical_expression=expr,expression=expr))
        db.add(M.Configuration(fingerprint="cfg",payload_json=json.dumps({"instrument":"EQUITY","region":"USA","delay":1,"universe":"TOP3000","neutralization":"INDUSTRY"})))
        db.add(M.Trial(fingerprint="trial",candidate_fingerprint="cand",configuration_fingerprint="cfg",status="done",alpha_id="A1",result_json=json.dumps({"alpha_id":"A1","fitness":1.1,"sharpe":1.2,"passed":True})))
        db.commit()


def test_evidence_debt_adds_independent_regime_only_when_source_exists(monkeypatch,tmp_path):
    Session=sessions(tmp_path,"debt.db");patch(monkeypatch,Session);seed_candidate(Session)
    monkeypatch.setattr(planner,"candidate_dossier",lambda fp:{"trials":[{"status":"done"}],"evidence":[]})
    before={x["kind"] for x in planner.evidence_debt("cand")}
    assert "market_regime_analysis" not in before
    regimes.import_series(region="USA",benchmark_id="BENCH",rows=benchmark_rows())
    after={x["kind"] for x in planner.evidence_debt("cand")}
    assert "market_regime_analysis" in after


def test_portfolio_regime_complementarity_requires_three_common_regimes():
    rows=[
        {"alpha_id":"a","fitness":1.0,"sharpe":1.0,"turnover":.2,"datasets":["d1"],"dna_vector":[0,1],"robustness_evidence_fraction":1.0,"robustness_evidence_debt":0,"passed_gate":True,"provenance_complete":True,"market_regime_profile":{"r1":1,"r2":-1,"r3":1}},
        {"alpha_id":"b","fitness":1.0,"sharpe":1.0,"turnover":.2,"datasets":["d2"],"dna_vector":[1,0],"robustness_evidence_fraction":1.0,"robustness_evidence_debt":0,"passed_gate":True,"provenance_complete":True,"market_regime_profile":{"r1":-1,"r2":1,"r3":-1}},
    ]
    genome={"members":["a","b"],"weights":[.5,.5]}
    out=portfolio._objectives(genome,{x["alpha_id"]:x for x in rows},{("a","b"):0.1,("b","a"):0.1})
    assert out["market_regime_complementarity"] is not None
    assert out["market_regime_complementarity"]>0.9
