import json

from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db import models as M
from app.experiment_core import repository as repo
from app.experiment_core import memory as memory_service
from app.experiment_core.dna import build_alpha_dna, DNA_VERSION
from app.experiment_core.diversity import diversity_report, select_max_min


def sessions(tmp_path, name="research-os.db"):
    engine = create_engine(f"sqlite:///{tmp_path / name}", poolclass=NullPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def test_alpha_dna_separates_exact_identity_from_structural_family():
    a, va = build_alpha_dna("group_neutralize(ts_rank(field_a, 20), subindustry)")
    b, vb = build_alpha_dna("group_neutralize(ts_rank(field_b, 60), subindustry)")
    c, vc = build_alpha_dna("group_neutralize(ts_mean(field_b, 60), subindustry)")
    assert a["candidate_fingerprint"] != b["candidate_fingerprint"]
    assert a["family_fingerprint"] == b["family_fingerprint"]
    assert a["family_fingerprint"] != c["family_fingerprint"]
    assert a["fields"] == ["field_a"]
    assert a["groups"] == ["subindustry"]
    assert a["likely_windows"] == [20]
    assert a["operators"] == ["group_neutralize", "ts_rank"]
    assert va != vb, "DNA vector should preserve concrete field identity for diversity diagnostics"
    assert vb != vc, "DNA vector should preserve concrete operator identity"


def test_candidate_upsert_persists_alpha_dna(monkeypatch, tmp_path):
    Session = sessions(tmp_path)
    monkeypatch.setattr(repo, "SessionLocal", Session)
    fp, _ = repo.upsert_candidate("ts_rank(field_a, 20)")
    with Session() as db:
        row = db.query(M.CandidateFeature).filter_by(candidate_fingerprint=fp, version=DNA_VERSION).one_or_none()
        assert row is not None
        payload = json.loads(row.payload_json)
        assert payload["operators"] == ["ts_rank"]
        assert payload["fields"] == ["field_a"]


def test_lineage_graph_traverses_multiple_generations(monkeypatch, tmp_path):
    Session = sessions(tmp_path)
    monkeypatch.setattr(repo, "SessionLocal", Session)
    root = "ts_rank(field_a, 20)"
    child = "ts_rank(field_b, 20)"
    grandchild = "ts_mean(field_b, 20)"
    root_fp, _ = repo.upsert_candidate(root)
    child_fp = repo.lineage(child, root, strategy="typed_gp", operation="field mutation")
    grand_fp = repo.lineage(grandchild, child, strategy="typed_gp", operation="operator mutation")
    graph = repo.lineage_graph(root_fp, depth=3, direction="descendants")
    assert graph is not None
    fps = {x["fingerprint"] for x in graph["nodes"]}
    assert {root_fp, child_fp, grand_fp}.issubset(fps)
    assert len(graph["edges"]) == 2


def test_diversity_report_detects_family_concentration():
    expressions = [
        "group_neutralize(ts_rank(field_a, 20), subindustry)",
        "group_neutralize(ts_rank(field_b, 60), subindustry)",
        "group_neutralize(ts_mean(field_c, 20), subindustry)",
    ]
    out = diversity_report(expressions)
    assert out["count"] == 3
    assert out["unique_candidates"] == 3
    assert out["unique_families"] == 2
    assert out["family_duplicate_count"] == 1
    assert out["family_concentration"] == 2 / 3
    assert all(row["novelty"] is not None for row in out["rows"])


def test_max_min_selector_prefers_distant_item():
    items = [
        {"id": "a", "vector": [0.0, 0.0]},
        {"id": "b", "vector": [0.1, 0.1]},
        {"id": "c", "vector": [2.0, 2.0]},
    ]
    picked = select_max_min(items, 2, seed_index=0)
    assert [x["id"] for x in picked] == ["a", "c"]


def test_research_memory_uses_only_explicit_gate_outcomes(monkeypatch, tmp_path):
    Session = sessions(tmp_path)
    monkeypatch.setattr(memory_service, "SessionLocal", Session)
    expr = "ts_rank(field_a, 20)"
    dna, vec = build_alpha_dna(expr)
    fp = dna["candidate_fingerprint"]
    with Session() as db:
        db.add(M.Candidate(fingerprint=fp, grammar="regular-v1", canonical_expression=expr, expression=expr))
        db.add(M.CandidateFeature(candidate_fingerprint=fp, version=DNA_VERSION,
                                  payload_json=json.dumps(dna), vector_json=json.dumps(vec)))
        db.add(M.Trial(fingerprint="t-pass", candidate_fingerprint=fp, configuration_fingerprint="cfg-a",
                       status="done", cache_hit=False,
                       result_json=json.dumps({"passed_gate": True, "fitness": 1.2, "sharpe": 1.6})))
        db.add(M.Trial(fingerprint="t-unknown", candidate_fingerprint=fp, configuration_fingerprint="cfg-b",
                       status="done", cache_hit=True,
                       result_json=json.dumps({"fitness": 0.7, "sharpe": 0.9})))
        db.commit()
    out = memory_service.research_memory()
    assert out["trial_count"] == 2
    assert out["cache_hits"] == 1
    family = out["families"][0]
    assert family["explicit_passes"] == 1
    assert family["explicit_fails"] == 0
    assert family["fitness"]["count"] == 2


def test_hybrid_selector_balances_quality_and_alpha_dna_distance():
    from app.experiment_core.diversity import select_hybrid
    items = [
        {"id": "best", "score": 1.0, "vector": [0.0, 0.0]},
        {"id": "near", "score": 0.95, "vector": [0.02, 0.01]},
        {"id": "far", "score": 0.75, "vector": [2.0, 2.0]},
    ]
    pure = select_hybrid(items, 2, score_key="score", diversity_weight=0.0)
    diverse = select_hybrid(items, 2, score_key="score", diversity_weight=0.8)
    assert [x["id"] for x in pure] == ["best", "near"]
    assert [x["id"] for x in diverse] == ["best", "far"]


def test_operator_type_contract_marks_high_confidence_roles():
    from app.operators import service as ops
    vec = ops._type_contract("vec_avg", [{"name": "x", "kind": "positional", "required": True, "semantic_role": "input"}])
    group = ops._type_contract("group_zscore", [
        {"name": "x", "kind": "positional", "required": True, "semantic_role": "input"},
        {"name": "group", "kind": "positional", "required": True, "semantic_role": "group"},
    ])
    cond = ops._type_contract("trade_when", [
        {"name": "condition", "kind": "positional", "required": True, "semantic_role": "input"},
        {"name": "alpha", "kind": "positional", "required": True, "semantic_role": "input"},
    ])
    assert vec["params"][0]["accepted_types"] == ["VECTOR"]
    assert vec["return_type"] == "SCALAR"
    assert group["params"][0]["accepted_types"] == ["SCALAR"]
    assert group["params"][1]["accepted_types"] == ["GROUP"]
    assert cond["params"][0]["accepted_types"] == ["BOOL"]


def test_typed_ir_uses_catalog_return_contracts():
    import random
    from app.experiment_core import typed_ir
    fields = [{"id": "field_a", "type": "MATRIX"}]
    contracts = {"custom_group": {"return_type": "GROUP"}, "rank": {"return_type": "SCALAR"}}
    nodes = typed_ir.collect("custom_group(rank(field_a))", fields, groups=["industry"], operator_contracts=contracts)
    assert nodes[0]["type"] == "GROUP"


def test_generation_ensemble_applies_shared_alpha_dna_policy(monkeypatch):
    from app.generation import service as generation
    from app.experiment_core import repository as repository
    fields = [
        {"id": "field_a", "type": "MATRIX", "dataset_id": "d1"},
        {"id": "field_b", "type": "MATRIX", "dataset_id": "d1"},
        {"id": "field_c", "type": "MATRIX", "dataset_id": "d2"},
    ]
    monkeypatch.setattr(generation, "_proposal_prior", lambda arms, region: {a: {"success": 1.0, "failure": 1.0, "pulls": 0} for a in arms})
    monkeypatch.setattr(generation, "_grammar_proposals", lambda *a, **k: [
        "ts_rank(field_a, 20)", "ts_rank(field_b, 60)", "rank(field_a)"])
    monkeypatch.setattr(generation, "_enumeration_proposals", lambda *a, **k: [
        "group_zscore(ts_mean(field_c, 20), industry)", "zscore(field_c)"])
    monkeypatch.setattr(generation, "validate_expressions", lambda exprs, *a, **k: {
        "results": [{"expr": e, "ok": True, "issues": []} for e in exprs]})
    monkeypatch.setattr(repository, "proposal", lambda *a, **k: "fp")
    out = generation.run_generation_ensemble(mode="single", prompt="", region="USA", delay=1,
        instrument="EQUITY", universe="TOP3000", dataset_names=[], fields=fields, categories={},
        max_operators=6, n=2, repair_rounds=0, region_note="", progress=lambda **k: None,
        economic_review=False, experiment_id="exp-test", diversity_policy="novelty", novelty_pressure=.8)
    assert out["diversity_policy"] == "novelty"
    assert out["novelty_pressure"] >= .65
    assert len(out["valid"]) == 2
    assert out["diversity"]["unique_candidates"] == 2
