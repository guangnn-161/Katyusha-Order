import json

from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db import models as M
from app.experiment_core.dna import DNA_VERSION, build_alpha_dna
from app.experiment_core import intelligence


def sessions(tmp_path, name="research-os-p4.db"):
    engine = create_engine(f"sqlite:///{tmp_path / name}", poolclass=NullPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def add_candidate(db, expression: str):
    dna, vec = build_alpha_dna(expression)
    fp = dna["candidate_fingerprint"]
    db.add(M.Candidate(fingerprint=fp, grammar="regular-v1", canonical_expression=expression, expression=expression))
    db.add(M.CandidateFeature(candidate_fingerprint=fp, version=DNA_VERSION,
                              payload_json=json.dumps(dna), vector_json=json.dumps(vec)))
    return fp, dna


def add_config(db, fp, *, region="USA", delay=1, universe="TOP3000", neutralization="INDUSTRY"):
    db.add(M.Configuration(fingerprint=fp, payload_json=json.dumps({
        "instrument": "EQUITY", "region": region, "delay": delay,
        "universe": universe, "neutralization": neutralization,
    })))


def seed_catalog(db):
    db.add_all([
        M.DatasetConcept(dataset_id="ds_a", name="Dataset A", category="Short Sale"),
        M.DatasetConcept(dataset_id="ds_b", name="Dataset B", category="Analyst"),
        M.FieldConcept(field_id="field_a", dataset_id="ds_a", description="A", type="MATRIX", prefix="field", nature="rate"),
        M.FieldConcept(field_id="field_a_alt", dataset_id="ds_a", description="A alt", type="MATRIX", prefix="field", nature="rate"),
        M.FieldConcept(field_id="field_b", dataset_id="ds_b", description="B", type="MATRIX", prefix="field", nature="estimate"),
        M.DatasetAvailability(dataset_id="ds_a", instrument="EQUITY", region="USA", delay=1, universe="TOP3000", coverage=.8),
        M.DatasetAvailability(dataset_id="ds_b", instrument="EQUITY", region="USA", delay=1, universe="TOP3000", coverage=.7),
        M.FieldAvailability(field_id="field_a", instrument="EQUITY", region="USA", delay=1, universe="TOP3000", coverage=.8, date_coverage=.9),
        M.FieldAvailability(field_id="field_b", instrument="EQUITY", region="USA", delay=1, universe="TOP3000", coverage=.7, date_coverage=.8),
        M.DatasetAvailability(dataset_id="ds_a", instrument="EQUITY", region="JPN", delay=1, universe="TOP1600", coverage=.6),
        M.FieldAvailability(field_id="field_a_alt", instrument="EQUITY", region="JPN", delay=1, universe="TOP1600", coverage=.6, date_coverage=.75),
        M.FieldAvailability(field_id="field_b", instrument="EQUITY", region="JPN", delay=1, universe="TOP1600", coverage=.5, date_coverage=.7),
    ])


def test_region_profile_combines_market_validity_catalog_and_measured_evidence(monkeypatch, tmp_path):
    Session = sessions(tmp_path)
    monkeypatch.setattr(intelligence, "SessionLocal", Session)
    monkeypatch.setattr(intelligence.catalog, "account_options", lambda: [{
        "instrument": "EQUITY", "region": "USA", "delay": 1,
        "universes": ["TOP3000", "TOP1000"], "neutralizations": ["INDUSTRY", "SECTOR"],
    }])
    with Session() as db:
        seed_catalog(db)
        fp, _ = add_candidate(db, "add(ts_rank(field_a, 20), rank(field_b))")
        add_config(db, "cfg")
        db.add(M.Trial(fingerprint="trial", candidate_fingerprint=fp, configuration_fingerprint="cfg", status="done",
                       result_json=json.dumps({"passed_gate": True, "fitness": 1.2, "sharpe": 1.5, "turnover": .2})))
        db.commit()
    out = intelligence.region_profile(region="USA", delay=1, universe="TOP3000")
    assert out["catalog"]["datasets"] == 2
    assert out["catalog"]["fields"] == 2
    assert out["measured_evidence"]["trials"] == 1
    assert out["measured_evidence"]["explicit_pass_rate"] == 1.0
    assert out["coverage"]["researched_fields"] == 2
    assert "SECTOR" in out["valid_market_space"]["neutralizations"]


def test_field_profile_is_context_scoped_and_descriptive(monkeypatch, tmp_path):
    Session = sessions(tmp_path)
    monkeypatch.setattr(intelligence, "SessionLocal", Session)
    with Session() as db:
        seed_catalog(db)
        fp, _ = add_candidate(db, "ts_rank(field_a, 20)")
        add_config(db, "usa", region="USA")
        add_config(db, "jpn", region="JPN", universe="TOP1600", neutralization="SECTOR")
        db.add_all([
            M.Trial(fingerprint="usa", candidate_fingerprint=fp, configuration_fingerprint="usa", status="done",
                    result_json=json.dumps({"passed_gate": False, "fitness": .2, "sharpe": .3})),
            M.Trial(fingerprint="jpn", candidate_fingerprint=fp, configuration_fingerprint="jpn", status="done",
                    result_json=json.dumps({"passed_gate": True, "fitness": 1.4, "sharpe": 1.7})),
        ])
        db.commit()
    out = intelligence.field_profile("field_a", region="USA", delay=1, universe="TOP3000")
    assert out is not None
    assert out["field"]["dataset_id"] == "ds_a"
    assert out["measured_evidence"]["trials"] == 1
    assert out["measured_evidence"]["explicit_fails"] == 1
    assert out["availability"]["context_count"] == 1


def test_dataset_relationships_require_real_coavailability_or_measured_couse(monkeypatch, tmp_path):
    Session = sessions(tmp_path)
    monkeypatch.setattr(intelligence, "SessionLocal", Session)
    with Session() as db:
        seed_catalog(db)
        fp, _ = add_candidate(db, "add(ts_rank(field_a, 20), rank(field_b))")
        add_config(db, "cfg")
        db.add(M.Trial(fingerprint="pair", candidate_fingerprint=fp, configuration_fingerprint="cfg", status="done",
                       result_json=json.dumps({"passed_gate": True, "fitness": 1.1})))
        db.commit()
    out = intelligence.dataset_relationships(region="USA", delay=1, universe="TOP3000")
    edge = next(x for x in out["edges"] if {x["source"], x["target"]} == {"ds_a", "ds_b"})
    assert edge["coavailable_contexts"] == 1
    assert edge["paired_trials"] == 1
    assert edge["explicit_passes"] == 1


def test_transfer_plan_never_silently_substitutes_and_validates_explicit_mapping(monkeypatch, tmp_path):
    Session = sessions(tmp_path)
    monkeypatch.setattr(intelligence, "SessionLocal", Session)
    monkeypatch.setattr(intelligence.catalog, "account_options", lambda: [{
        "instrument": "EQUITY", "region": "JPN", "delay": 1,
        "universes": ["TOP1600"], "neutralizations": ["SECTOR"],
    }])
    with Session() as db:
        seed_catalog(db); db.commit()
    missing = intelligence.transfer_plan(expression="add(field_a, field_b)", target_region="JPN", target_delay=1,
                                         target_universe="TOP1600", target_neutralization="SECTOR")
    assert missing["ready"] is False
    assert missing["adapted_expression"] == ""
    assert [x["field_id"] for x in missing["missing_fields"]] == ["field_a"]
    assert missing["suggested_substitutions"][0]["candidates"][0] == "field_a_alt"
    applied = intelligence.transfer_plan(expression="add(field_a, field_b)", target_region="JPN", target_delay=1,
                                         target_universe="TOP1600", target_neutralization="SECTOR",
                                         substitutions={"field_a": "field_a_alt"})
    assert applied["ready"] is True
    assert applied["adapted_expression"] == "add(field_a_alt, field_b)"
    assert applied["applied_substitutions"][0]["source"] == "field_a"
