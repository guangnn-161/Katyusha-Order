import json

from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db import models as M
from app.experiment_core.dna import DNA_VERSION, build_alpha_dna
from app.experiment_core import memory as memory_service
from app.experiment_core import coverage as coverage_service
from app.experiment_core.diversity import cluster_expressions
from app.evolution import service as evolution_service


def sessions(tmp_path, name="research-os-next.db"):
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


def add_config(db, fingerprint: str, *, region="USA", delay=1, universe="TOP3000", neutralization="INDUSTRY"):
    db.add(M.Configuration(fingerprint=fingerprint, payload_json=json.dumps({
        "instrument": "EQUITY", "region": region, "delay": delay,
        "universe": universe, "neutralization": neutralization,
    })))


def test_structural_clustering_is_deterministic_and_bounded():
    expressions = [
        "ts_rank(field_a, 20)",
        "ts_rank(field_b, 60)",
        "group_zscore(ts_mean(field_c, 20), industry)",
        "vec_avg(field_vec)",
    ]
    a = cluster_expressions(expressions, k=2)
    b = cluster_expressions(expressions, k=2)
    assert a["count"] == 4
    assert a["cluster_count"] == 2
    assert [x["representative"]["candidate_fingerprint"] for x in a["clusters"]] == [x["representative"]["candidate_fingerprint"] for x in b["clusters"]]
    assert sorted(len(x["members"]) for x in a["clusters"]) == sorted(len(x["members"]) for x in b["clusters"])


def test_failure_memory_is_region_scoped_and_runtime_errors_do_not_poison(monkeypatch, tmp_path):
    Session = sessions(tmp_path)
    monkeypatch.setattr(memory_service, "SessionLocal", Session)
    expr = "ts_rank(field_a, 20)"
    with Session() as db:
        fp, dna = add_candidate(db, expr)
        add_config(db, "usa", region="USA")
        add_config(db, "jpn", region="JPN", universe="TOP1600", neutralization="SECTOR")
        for i in range(3):
            db.add(M.Trial(fingerprint=f"usa-fail-{i}", candidate_fingerprint=fp,
                           configuration_fingerprint="usa", status="done",
                           result_json=json.dumps({"passed_gate": False, "fitness": .3, "sharpe": .4})))
        # Operational failure has no explicit gate outcome and must not count as a family failure.
        db.add(M.Trial(fingerprint="usa-runtime", candidate_fingerprint=fp,
                       configuration_fingerprint="usa", status="error", error_class="Timeout",
                       result_json=json.dumps({"error": "timeout"})))
        db.add(M.Trial(fingerprint="jpn-pass", candidate_fingerprint=fp,
                       configuration_fingerprint="jpn", status="done",
                       result_json=json.dumps({"passed_gate": True, "fitness": 1.2, "sharpe": 1.5})))
        db.commit()
    usa = memory_service.failure_index(region="USA", delay=1, min_evidence=3, fail_threshold=.8)
    jpn = memory_service.failure_index(region="JPN", delay=1, min_evidence=3, fail_threshold=.8)
    family = dna["family_fingerprint"]
    assert usa[family]["evidence"] == 3
    assert usa[family]["fails"] == 3
    assert usa[family]["avoid"] is True
    assert jpn[family]["evidence"] == 1
    assert jpn[family]["passes"] == 1
    assert jpn[family]["avoid"] is False


def test_search_space_coverage_uses_catalog_denominator_and_measured_trials(monkeypatch, tmp_path):
    Session = sessions(tmp_path)
    monkeypatch.setattr(coverage_service, "SessionLocal", Session)
    with Session() as db:
        fp, _dna = add_candidate(db, "ts_rank(field_a, 20)")
        db.add_all([
            M.FieldConcept(field_id="field_a", dataset_id="ds_a", type="MATRIX"),
            M.FieldConcept(field_id="field_b", dataset_id="ds_b", type="MATRIX"),
            M.FieldAvailability(field_id="field_a", instrument="EQUITY", region="USA", delay=1,
                                universe="TOP3000", available=True),
            M.FieldAvailability(field_id="field_b", instrument="EQUITY", region="USA", delay=1,
                                universe="TOP3000", available=True),
        ])
        add_config(db, "usa")
        db.add(M.Trial(fingerprint="measured", candidate_fingerprint=fp, configuration_fingerprint="usa",
                       status="done", result_json=json.dumps({"passed_gate": True, "fitness": 1.0})))
        db.commit()
    out = coverage_service.search_space_coverage(region="USA", delay=1)
    assert out["trial_count"] == 1
    assert out["measured_candidate_count"] == 1
    assert out["catalog_field_coverage"]["available_fields"] == 2
    assert out["catalog_field_coverage"]["researched_fields"] == 1
    assert out["catalog_field_coverage"]["coverage_rate"] == .5
    under = {x["field"]: x["trial_presence"] for x in out["catalog_field_coverage"]["underexplored_fields"]}
    assert under["field_b"] == 0


def test_cache_only_never_touches_brain(monkeypatch):
    from app.simulation import service as sim
    touched = []
    monkeypatch.setattr(sim.engine, "valid_neutralizations", lambda *a, **k: (_ for _ in ()).throw(AssertionError("BRAIN option lookup called")))
    monkeypatch.setattr(sim.engine, "require_session", lambda *a, **k: (_ for _ in ()).throw(AssertionError("BRAIN session called")))
    monkeypatch.setattr(sim.xrepo, "cached_trial", lambda *a, **k: None)
    monkeypatch.setattr(sim.xrepo, "audit", lambda *a, **k: None)
    out = sim.run_simulation(
        expressions=["rank(field_a)"], region="USA", delay=1, universes=["TOP3000"],
        neutralizations=["INDUSTRY"], decay=0, truncation=.08, test_period="P0Y0M0D",
        pasteurization="ON", unit_handling="VERIFY", nan_handling="OFF", max_trade="OFF",
        visualization=False, concurrency=1, limit_of_multi=2, max_turnover=1.0, min_sharpe=1.0,
        min_fitness=1.0, max_corr=1.0, tag="", winner_tag="", winner_color="",
        tag_winners_above=999, check_submission=False, get_pnl=False, get_stats=False,
        progress=lambda **k: touched.append(k), should_cancel=lambda: False, cache_policy="cache_only")
    assert out["cache_policy"] == "cache_only"
    assert out["fresh_calls"] == 0
    assert out["simulated"] == 0
    assert out["cache_misses"] == 1
    assert len(out["missing"]) == 1


def test_evolution_replay_and_branch_are_immutable(monkeypatch, tmp_path):
    Session = sessions(tmp_path)
    monkeypatch.setattr(evolution_service, "SessionLocal", Session)
    protocol = {
        "experiment_id": "exp-parent", "candidate_count": 20, "speed_profile": "balanced",
        "diversity_policy": "balanced", "novelty_pressure": .35, "memory_policy": "adaptive",
        "universes": ["TOP3000"], "neutralizations": ["INDUSTRY"], "random_seed": 123,
    }
    with Session() as db:
        run = M.EvolutionRun(status="done", hypothesis="parent hypothesis", protocol_json=json.dumps(protocol),
                             result_json=json.dumps({"checkpoint": {"generation": 2}, "reproducibility": {"random_seed": 123}}))
        db.add(run); db.flush(); run_id = run.id
        db.add_all([
            M.EvolutionIndividual(run_id=run_id, generation=0, expression="ts_rank(field_a, 20)",
                                  parent_expression="", mutation="seed", pareto_rank=0, survived=True,
                                  metrics_json=json.dumps({"fitness": 1.1, "strategy": "seed"})),
            M.EvolutionIndividual(run_id=run_id, generation=1, expression="ts_rank(field_b, 20)",
                                  parent_expression="ts_rank(field_a, 20)", mutation="field", pareto_rank=0, survived=True,
                                  metrics_json=json.dumps({"fitness": 1.3, "strategy": "typed_gp"})),
            M.EvolutionIndividual(run_id=run_id, generation=1, expression="ts_mean(field_b, 20)",
                                  parent_expression="ts_rank(field_a, 20)", mutation="operator", pareto_rank=1, survived=False,
                                  metrics_json=json.dumps({"fitness": .7, "strategy": "typed_gp"})),
        ])
        db.commit()
    before = evolution_service.get_run(run_id)
    replay = evolution_service.replay_run(run_id)
    branched = evolution_service.branch_protocol(run_id, generation=2, overrides={"candidate_count": 12, "memory_policy": "avoid_failed"})
    after = evolution_service.get_run(run_id)
    assert replay["branchable_generations"] == [1, 2]
    assert replay["generations"][1]["survivor_expressions"] == ["ts_rank(field_b, 20)"]
    assert branched is not None
    child, meta = branched
    assert meta["generation"] == 2
    assert child["expressions"] == ["ts_rank(field_b, 20)"]
    assert child["branch_parent"]["run_id"] == run_id
    assert child["branch_parent"]["experiment_id"] == "exp-parent"
    assert "experiment_id" not in child
    assert child["candidate_count"] == 12
    assert child["memory_policy"] == "avoid_failed"
    assert child["random_seed"] != 123
    assert before == after, "branching must not mutate the parent run"
