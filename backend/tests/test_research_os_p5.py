import json

from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db import models as M
from app.research import studio
from app.experiment_core import robustness


def sessions(tmp_path, name="research-os-p5.db"):
    engine=create_engine(f"sqlite:///{tmp_path / name}",poolclass=NullPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine,expire_on_commit=False)


def seed_field(db):
    db.add(M.FieldConcept(field_id="loan_rate",dataset_id="short_sale",description="weighted average loan rate",type="VECTOR",nature="loan rate"))
    db.add(M.FieldConcept(field_id="estimate_rev",dataset_id="analyst",description="analyst estimate revision",type="MATRIX",nature="estimate"))
    for name in ["vec_avg","vec_sum","rank","zscore","ts_delta","ts_mean","ts_rank","ts_zscore","ts_decay_linear","group_neutralize","group_rank","subtract","add"]:
        db.add(M.OperatorRef(name=name,scope="REGULAR",signature=f"{name}(x)",params_json="[]"))


def test_metadata_suggestions_are_explicitly_speculative(monkeypatch,tmp_path):
    Session=sessions(tmp_path)
    monkeypatch.setattr(studio,"SessionLocal",Session)
    with Session() as db:
        seed_field(db);db.commit()
    rows=studio.suggest_hypotheses([{"id":"loan_rate"}],{"region":"USA","delay":1},limit=5)
    assert rows
    assert all(x["evidence_status"]=="speculative_metadata_only" for x in rows)
    assert all("loan_rate" in x["source_fields"] for x in rows)
    assert any("dispersion" in x["idea"].lower() for x in rows)


def test_hypothesis_revision_persists_families_evidence_and_notebook(monkeypatch,tmp_path):
    Session=sessions(tmp_path)
    monkeypatch.setattr(studio,"SessionLocal",Session)
    with Session() as db:
        seed_field(db)
        h=M.SavedHypothesis(fingerprint="h1",title="Loan rate changes",payload_json=json.dumps({"idea":"Loan rate changes predict returns","mechanism":"borrow stress","horizon":"20"}),context_json="{}")
        db.add(h)
        db.add(M.SimResult(expression="rank(vec_avg(loan_rate))",region="USA",delay=1,universe="TOP3000",passed_gate=True,fitness=1.1,sharpe=1.5))
        db.commit();db.refresh(h);hid=h.id
    out=studio.create_revision(hid,{"idea":"Loan rate changes predict returns","mechanism":"borrow stress","horizon":"20","falsification":"fail nearby windows"},
                               {"region":"USA","delay":1,"fields":[{"id":"loan_rate","type":"VECTOR","dataset_id":"short_sale"}]},status="active")
    assert out["revision"]==1
    assert out["implementation_families"]
    assert all(x["status"]=="speculative" for x in out["implementation_families"])
    assert out["evidence"]["matched_trials"]==1
    assert out["evidence"]["explicit_passes"]==1
    notes=studio.list_notebook(hypothesis_id=hid)
    assert notes and notes[0]["hypothesis_revision_id"]==out["id"]
    second=studio.create_revision(hid,{"idea":"Loan rate acceleration predicts returns","mechanism":"new borrow stress","horizon":"10"},
                                  {"region":"USA","delay":1,"fields":[{"id":"loan_rate","type":"VECTOR","dataset_id":"short_sale"}]},note="narrowed horizon")
    assert second["revision"]==2
    assert second["hypothesis"]["horizon"]=="10"
    assert all(x["hypothesis_revision_id"]==second["id"] for x in second["implementation_families"])
    assert len(studio.list_revisions(hid))==2
    assert studio.studio_snapshot(hid)["hypothesis"]["idea"]=="Loan rate acceleration predicts returns"


def test_notebook_filters_links(monkeypatch,tmp_path):
    Session=sessions(tmp_path)
    monkeypatch.setattr(studio,"SessionLocal",Session)
    one=studio.create_notebook_entry({"title":"Decision","body":"Keep testing decay sensitivity","hypothesis_id":7,"experiment_id":"exp_1","tags":["decision"]})
    studio.create_notebook_entry({"title":"Other","body":"Different project","hypothesis_id":8})
    assert studio.list_notebook(hypothesis_id=7)[0]["id"]==one["id"]
    assert studio.list_notebook(experiment_id="exp_1")[0]["title"]=="Decision"


def test_diagnostics_keep_missing_and_runtime_failures_distinct(monkeypatch,tmp_path):
    Session=sessions(tmp_path)
    monkeypatch.setattr(robustness,"SessionLocal",Session)
    monkeypatch.setattr(robustness,"evidence_debt",lambda fp:[{"kind":"temporal_holdout"}])
    with Session() as db:
        c=M.Candidate(fingerprint="cand",grammar="regular-v1",canonical_expression="rank(field_a)",expression="rank(field_a)")
        db.add(c)
        db.add(M.Configuration(fingerprint="cfg",payload_json=json.dumps({"region":"USA","delay":1,"universe":"TOP3000","neutralization":"INDUSTRY"})))
        db.add(M.Trial(fingerprint="done",candidate_fingerprint="cand",configuration_fingerprint="cfg",status="done",result_json=json.dumps({"fitness":1.2,"passed_gate":False,"gate_reasons":["LOW_SHARPE"]})))
        db.add(M.Trial(fingerprint="err",candidate_fingerprint="cand",configuration_fingerprint="cfg",status="error",error_class="Timeout",error="poll timeout",result_json="{}"))
        db.add(M.Evidence(subject_fingerprint="cand",kind="settings_sensitivity",status="available",context_fingerprint="x",value_json=json.dumps({"baseline_fitness":1.2,"fitness_min":.8,"fitness_mean":1.0,"fitness_max":1.25,"retention_mean":.84})))
        db.commit()
    out=robustness.diagnostic_summary("cand")
    assert out["explicit_gate_failures"]==["LOW_SHARPE"]
    assert out["runtime_failures"][0]["error_class"]=="Timeout"
    assert "temporal_holdout" in out["missing_evidence"]
    assert out["interpretation_policy"].startswith("decomposed evidence")


def test_legacy_save_hypothesis_auto_creates_initial_revision(monkeypatch,tmp_path):
    from app.research import service
    Session=sessions(tmp_path,"legacy-save.db")
    monkeypatch.setattr(studio,"SessionLocal",Session)
    # service imports SessionLocal inside the function, so patch its source module symbol.
    import app.db.base as base
    monkeypatch.setattr(base,"SessionLocal",Session)
    with Session() as db:
        seed_field(db);db.commit()
    out=service.save_hypothesis({"idea":"Loan rate level predicts returns","mechanism":"borrow pressure","horizon":"20"},
                                {"region":"USA","delay":1,"field_ids":["loan_rate"],"datasets":["short_sale"]})
    assert out["revision"]==1
    assert studio.list_revisions(out["id"])[0]["source_fields"]==["loan_rate"]
