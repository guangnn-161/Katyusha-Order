import json
import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db import models as M
from app.experiment_core import regimes, regime_providers, planner


def sessions(tmp_path, name="regime-providers.db"):
    engine=create_engine(f"sqlite:///{tmp_path / name}",poolclass=NullPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine,expire_on_commit=False)


class FakeResponse:
    def __init__(self, observations): self._payload={"observations":observations}
    def raise_for_status(self): return None
    def json(self): return self._payload


def test_fred_provider_uses_backward_only_aux_alignment(monkeypatch):
    data={
        "BENCH":[{"date":f"2025-01-0{i}","value":str(100+i)} for i in range(1,6)],
        "VIX":[{"date":"2025-01-01","value":"10"},{"date":"2025-01-03","value":"30"}],
    }
    def fake_get(url,params,timeout): return FakeResponse(data[params["series_id"]])
    monkeypatch.setattr(regime_providers.requests,"get",fake_get)
    out=regime_providers.fetch_fred(benchmark_series_id="BENCH",auxiliary={"volatility_proxy":"VIX"},api_key="x"*32,max_staleness_days=10)
    rows={r["date"]:r for r in out["rows"]}
    assert rows["2025-01-02"]["volatility_proxy"]==10.0
    assert rows["2025-01-03"]["volatility_proxy"]==30.0
    assert out["metadata"]["alignment"]=="backward_asof"


def test_macro_context_is_classified_without_alpha_input(monkeypatch,tmp_path):
    Session=sessions(tmp_path);monkeypatch.setattr(regimes,"SessionLocal",Session)
    rows=[];level=100.0;start=pd.Timestamp("2024-01-01")
    for i in range(450):
        ret=.0004 if i<220 else (-.0003 if i<330 else .0001)
        level*=1+ret
        rows.append({"date":str((start+pd.Timedelta(days=i)).date()),"level":level,
                     "volatility_proxy":10+(i%5) if i<300 else 45+(i%7),
                     "credit_spread":2+(i%3)*.05 if i<300 else 8+(i%4)*.2})
    out=regimes.import_series(region="USA",benchmark_id="MACRO_TEST",rows=rows)
    assert out["methodology_version"]=="independent-benchmark-v2"
    detail=regimes.series_detail(out["id"],include_points=True)
    macro=[p for p in detail["points"] if p.get("macro_state")=="macro_stress"]
    assert macro
    assert any("macro_stress" in p["regime_label"] for p in macro if p["regime_label"]!="crisis")


def test_regime_research_priors_are_source_scoped_and_descriptive(monkeypatch,tmp_path):
    Session=sessions(tmp_path,"priors.db");monkeypatch.setattr(regimes,"SessionLocal",Session)
    source={"id":"src","fingerprint":"active-fp","benchmark_id":"B","methodology_version":"v2","regime_counts":{"bear_high_vol":100}}
    monkeypatch.setattr(regimes,"active_series",lambda **k:source)
    with Session() as db:
        db.add(M.FieldConcept(field_id="f1",dataset_id="d1",description="x",type="MATRIX"))
        db.add(M.CandidateFeature(candidate_fingerprint="c1",version="alpha-dna-v1",payload_json=json.dumps({"family_fingerprint":"fam1","fields":["f1"]}),vector_json="[]"))
        db.add(M.CandidateFeature(candidate_fingerprint="c2",version="alpha-dna-v1",payload_json=json.dumps({"family_fingerprint":"fam1","fields":["f1"]}),vector_json="[]"))
        for c,val in (("c1",1.2),("c2",.8)):
            db.add(M.Evidence(subject_fingerprint=c,kind="market_regime_analysis",status="available",context_fingerprint=c,
                value_json=json.dumps({"series":{"fingerprint":"active-fp"},"by_regime":{"bear_high_vol":{"observations":20,"pnl_implied_sharpe":val}}}),
                assumptions_json=json.dumps({"series_fingerprint":"active-fp"}),uncertainty_json="{}"))
        db.add(M.Evidence(subject_fingerprint="old",kind="market_regime_analysis",status="available",context_fingerprint="old",
            value_json=json.dumps({"series":{"fingerprint":"old-fp"},"by_regime":{"bear_high_vol":{"observations":20,"pnl_implied_sharpe":9}}}),
            assumptions_json=json.dumps({"series_fingerprint":"old-fp"}),uncertainty_json="{}"))
        db.commit()
    out=regimes.research_priors(region="USA")
    cell=out["fields"]["f1"]["bear_high_vol"]
    assert cell["measured_candidates"]==2
    assert abs(cell["mean_conditional_metric"]-1.0)<1e-9
    prior=planner._regime_conditioned_prior(out,fields=["f1"],datasets=["d1"],regimes=["bear_high_vol"])
    assert prior["score"]>0
    assert prior["supporting_cells"]>=2
