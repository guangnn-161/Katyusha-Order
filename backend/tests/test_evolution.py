import pytest
from app.evolution import service


FIELDS = [
    {"id": "field_a", "type": "MATRIX", "category": "fundamental", "dataset_id": "ds1"},
    {"id": "field_b", "type": "MATRIX", "category": "fundamental", "dataset_id": "ds2"},
    {"id": "field_c", "type": "VECTOR", "category": "analyst", "dataset_id": "ds3"},
]


def test_canonical_hash_ignores_formatting():
    assert service.expression_hash("rank( field_a )") == service.expression_hash("rank(field_a)")


def test_preview_reports_staged_cost_exactly():
    protocol = {
        "preset": "balanced", "candidate_count": 30, "expressions": ["rank(field_a)"],
        "fields": FIELDS, "universes": ["TOP3000", "TOP1000"],
        "neutralizations": ["INDUSTRY", "SECTOR"],
    }
    report = service.preview(protocol)
    assert report["pilot_configurations"] == 30
    assert report["promoted_candidates"] == 10
    assert report["max_configurations"] == 60  # 30 pilot + 10 across three remaining configs


def test_preview_explains_two_field_dataset_and_category_relationship():
    protocol = {"preset": "balanced", "candidate_count": 10,
        "expressions": ["add(rank(field_a), rank(field_b))"], "fields": FIELDS,
        "universes": ["TOP3000"], "neutralizations": ["INDUSTRY"]}
    report = service.preview(protocol)
    assert report["seed_profiles"][0]["relationship"] == "different datasets, same category"


def test_preview_generates_full_review_population_without_simulation(monkeypatch):
    monkeypatch.setattr(service.sim, "run_simulation", lambda **kwargs: (_ for _ in ()).throw(
        AssertionError("preview must not simulate")))
    protocol = {"preset": "balanced", "candidate_count": 24, "random_seed": 44,
        "expressions": ["rank(ts_delta(field_a, 20))", "zscore(ts_mean(field_b, 60))"],
        "fields": FIELDS, "categories": {x["id"]: x["category"] for x in FIELDS},
        "direction": {"allowed_mutations": list(service.MUTATION_METHODS)},
        "universes": ["TOP3000"], "neutralizations": ["INDUSTRY"]}
    report = service.preview(protocol)
    assert report["generated_count"] == 24
    assert len({x["expression_hash"] for x in report["generated_candidates"]}) == 24
    assert all(x["status"] == "generated" for x in report["generated_candidates"])


def test_atlas_variants_cover_families_lookbacks_and_keyword_parameters():
    atlas = [
        {"name": "ts_rank", "family": "time-series", "params": [
            {"name": "x", "kind": "positional", "required": True},
            {"name": "d", "kind": "positional", "required": True},
            {"name": "constant", "kind": "keyword", "required": False}]},
        {"name": "group_zscore", "family": "group", "params": [
            {"name": "x", "kind": "positional", "required": True},
            {"name": "group", "kind": "positional", "required": True}]},
        {"name": "winsorize", "family": "cross-sectional", "params": [
            {"name": "x", "kind": "positional", "required": True},
            {"name": "std", "kind": "keyword", "required": False}]},
        {"name": "regression_neut", "family": "regression", "params": [
            {"name": "y", "kind": "positional", "required": True},
            {"name": "x", "kind": "positional", "required": True}]},
    ]
    rows = service._atlas_variants(["rank(field_a)", "rank(field_b)"], atlas, [5, 20], 200)
    expressions = {x["expression"] for x in rows}
    assert "ts_rank(rank(field_a), 20, constant=1)" in expressions
    assert "group_zscore(rank(field_a), industry)" in expressions
    assert "winsorize(rank(field_a), std=4)" in expressions
    assert "regression_neut(rank(field_a), rank(field_b))" in expressions


def test_required_keyword_arguments_are_always_supplied_together():
    atlas = [{"name": "custom_window", "family": "time-series", "params": [
        {"name": "x", "kind": "positional", "required": True},
        {"name": "d", "kind": "positional", "required": True},
        {"name": "k", "kind": "keyword", "required": True},
        {"name": "dense", "kind": "keyword", "required": True},
    ]}]
    rows = service._atlas_variants(["rank(field_a)"], atlas, [20], 100)
    expressions = [x["expression"] for x in rows]
    assert expressions
    assert all("k=" in x and "dense=" in x for x in expressions)


def test_single_field_mode_uses_pool_but_never_combines_fields():
    direction = {"allowed_mutations": list(service.MUTATION_METHODS),
                 "max_fields_per_expression": 1}
    rows = service._build_unique_population(
        ["rank(ts_delta(field_a, 20))"], FIELDS, 20, 0, set(), 6,
        {x["id"]: x["category"] for x in FIELDS}, direction, service.random.Random(29))
    assert rows
    ids = {x["id"] for x in FIELDS}
    used = [set(service.gen._fields_in(x["expression"], ids)) for x in rows]
    assert all(len(x) == 1 for x in used)
    assert len(set().union(*used)) > 1


def test_fixed_random_seed_reproduces_unique_population():
    args = (["rank(ts_delta(field_a, 20))"], FIELDS, 20, 0, set(), 6,
            {x["id"]: x["category"] for x in FIELDS},
            {"allowed_mutations": ["horizon", "field", "operator", "sign", "group"]})
    first = service._build_unique_population(*args, service.random.Random(731))
    second = service._build_unique_population(*args, service.random.Random(731))
    assert [x["expression"] for x in first] == [x["expression"] for x in second]
    assert len({service.expression_hash(x["expression"]) for x in first}) == len(first)
    assert any("field_b" in x["expression"] for x in first)
    assert any("field_c" in x["expression"] for x in first)


def test_keep_fields_never_substitutes_selected_fields():
    rows = service._build_unique_population(
        ["rank(ts_delta(field_a, 20))"], FIELDS, 16, 0, set(), 6,
        {x["id"]: x["category"] for x in FIELDS},
        {"allowed_mutations": ["horizon", "operator", "sign", "group"]},
        service.random.Random(91),
    )
    assert rows
    assert all("field_b" not in x["expression"] and "field_c" not in x["expression"] for x in rows)


def test_directional_returns_keep_their_sign():
    rows = [{"expr": "rank(field_a)", "sharpe": -1.2, "fitness": -0.5,
             "turnover": 0.2, "returns": -0.08, "margin": -0.01, "drawdown": 0.4}]
    result = service._aggregate(rows, "rank(field_a)", "", "seed")
    assert result["returns"] == -0.08
    assert result["margin"] == -0.01


def test_vector_reducers_exclude_multi_input_and_required_keyword_ops():
    atlas = [
        {"name": "vec_avg", "family": "vector", "params": [
            {"name": "x", "kind": "positional", "required": True}]},
        {"name": "vec_choose", "family": "vector", "params": [
            {"name": "x", "kind": "positional", "required": True},
            {"name": "n", "kind": "positional", "required": True}]},
        {"name": "vec_custom", "family": "vector", "params": [
            {"name": "x", "kind": "positional", "required": True},
            {"name": "mode", "kind": "keyword", "required": True}]},
    ]
    assert service._vector_reducers(atlas) == ["vec_avg"]


def test_settings_genes_are_reproducible_and_cover_each_dimension():
    protocol = {"universe": "TOP3000", "universes": ["TOP3000", "TOP1000"],
        "neutralizations": ["INDUSTRY", "SECTOR"], "decay": 4, "truncation": .08,
        "direction": {"decay_values": [0, 4, 8], "truncation_values": [.03, .08]}}
    rows = [service._genetic_settings({"parent": ""}, protocol, {}, i) for i in range(12)]
    assert rows == [service._genetic_settings({"parent": ""}, protocol, {}, i) for i in range(12)]
    assert {x["universe"] for x in rows} == {"TOP3000", "TOP1000"}
    assert {x["neutralization"] for x in rows} == {"INDUSTRY", "SECTOR"}
    assert {x["decay"] for x in rows} == {0, 4, 8}
    assert {x["truncation"] for x in rows} == {.03, .08}


def test_preview_uses_advanced_structural_search_without_brain_simulation(monkeypatch):
    monkeypatch.setattr(service.sim, "run_simulation", lambda **kwargs: (_ for _ in ()).throw(
        AssertionError("advanced preview must remain simulation-free")))
    protocol = {"preset": "balanced", "candidate_count": 30, "random_seed": 91,
        "expressions": ["rank(ts_delta(field_a, 20))", "zscore(ts_mean(field_b, 60))"],
        "fields": FIELDS, "categories": {x["id"]: x["category"] for x in FIELDS},
        "direction": {"allowed_mutations": list(service.MUTATION_METHODS)},
        "universes": ["TOP3000", "TOP1000"], "neutralizations": ["INDUSTRY", "SECTOR"]}
    report = service.preview(protocol)
    assert report["generated_count"] == 30
    assert report["preview_intelligence"]["mode"] == "structural-no-simulation"
    assert set(report["preview_intelligence"]["strategies"]) == {"typed_gp", "beam", "hill", "anneal", "tabu", "mcts"}
    assert report["quality_diversity"]["occupied_niches"] >= 1
    assert all("preview_score" in row and "settings" in row for row in report["generated_candidates"])


def test_preview_120_candidates_has_bounded_hidden_compute(monkeypatch):
    """A large Preview request must not silently turn into a deep live-search workload."""
    def lightweight_validate(expressions, fields, max_operators, multi_field=True):
        out=[]
        for expr in expressions:
            try: service.V.parse(expr); out.append({"expr":expr,"ok":True,"issues":[]})
            except Exception as exc: out.append({"expr":expr,"ok":False,"issues":[str(exc)]})
        return {"results":out}
    monkeypatch.setattr(service.gen, "validate_expressions", lightweight_validate)
    protocol = {"preset": "robust", "candidate_count": 120, "random_seed": 2026,
        "expressions": ["rank(ts_delta(field_a, 20))"],
        "fields": FIELDS, "categories": {x["id"]: x["category"] for x in FIELDS},
        "direction": {"allowed_mutations": list(service.MUTATION_METHODS)},
        "universes": ["TOP3000"], "neutralizations": ["INDUSTRY"]}
    report = service.preview(protocol)
    intel = report["preview_intelligence"]
    assert report["generated_count"] == 120
    assert intel["compute_profile"] == "bounded-preview"
    assert 1 <= intel["waves"] <= 3
    assert intel["proposal_attempts"] <= 120 * 8
    assert intel["neighbor_expansions"] <= intel["proposal_attempts"] * 4 * 5


def test_live_route_does_not_freeze_preview_population(lab020,monkeypatch):
    """Live jobs require an approved seal. Structural preview never fixes the live population."""
    from app.modules import evolve as api
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from types import SimpleNamespace
    study,p,Brain=lab020
    monkeypatch.setattr(api,"get_settings",lambda:SimpleNamespace(evolution_live_enabled=True))
    monkeypatch.setattr(api,"_owner",lambda:"A")
    monkeypatch.setattr(api,"_validate_live",lambda p:None)
    sent=[]
    monkeypatch.setattr(api,"_submit",lambda *args:sent.append(args))
    app=FastAPI()
    app.include_router(api.router)
    with TestClient(app) as client:
        payload={k:p[k] for k in api.StudyReq.model_fields if k in p}
        assert client.post("/runs",json=payload).status_code==422
        offer=client.post("/runs/preview",json=payload).json()
        seal={k:offer[k] for k in ("preview_id","digest")}
        assert not sent and offer["max_new"]==18
        monkeypatch.setattr(api,"get_settings",lambda:SimpleNamespace(evolution_live_enabled=False))
        assert client.get("/runs").json()["live_enabled"] is False
        assert client.post("/runs",json=seal).status_code==403
        monkeypatch.setattr(api,"get_settings",lambda:SimpleNamespace(evolution_live_enabled=True))
        with monkeypatch.context() as expired:
            expired.setattr(study.time,"time",lambda:offer["expires_at"])
            assert client.post("/runs",json=seal).status_code==409
        assert not sent
        assert client.post("/runs",json=dict(seal,decays=[5])).status_code==422
        assert client.post("/runs",json=dict(seal,digest="wrong")).status_code==409
        first=client.post("/runs",json=seal).json()
        assert client.post("/runs",json=seal).json()==first and len(sent)==1
        assert "planned_candidates" not in api._load("A",first["run_id"])
        monkeypatch.setattr(api,"_owner",lambda:"B")
        assert client.get("/runs/"+str(first["run_id"])).status_code==404
        assert client.get("/jobs/"+first["job_id"]).status_code==404
        assert client.get("/runs").json()["runs"]==[]
        assert client.post("/runs",json=seal).status_code==409


def test_fast_live_settings_use_one_batch_group_and_rotate_neutralization_between_generations():
    protocol = {"speed_profile": "fast", "universe": "TOP3000",
        "universes": ["TOP3000", "TOP1000"], "neutralizations": ["INDUSTRY", "SECTOR", "NONE"],
        "decay": 4, "truncation": .08,
        "direction": {"decay_values": [0, 4, 8], "truncation_values": [.03, .08]}}
    rows = service._live_settings_batch(protocol, {}, 12, 991)
    next_rows = service._live_settings_batch(protocol, {}, 12, 991 + 1009)
    groups = {(x["universe"], x["neutralization"], x["decay"], x["truncation"]) for x in rows}
    assert len(rows) == 12
    assert len(groups) == 1
    assert {x["universe"] for x in rows} == {"TOP3000"}
    assert "NONE" not in {x["neutralization"] for x in rows + next_rows}
    assert {rows[0]["neutralization"], next_rows[0]["neutralization"]} == {"INDUSTRY", "SECTOR"}


def test_balanced_live_settings_cap_fragmentation_to_two_groups_and_share_neutralizations_equally():
    protocol = {"speed_profile": "balanced", "universe": "TOP3000",
        "universes": ["TOP3000", "TOP1000"], "neutralizations": ["INDUSTRY", "SECTOR", "NONE"],
        "decay": 4, "truncation": .08,
        "direction": {"decay_values": [0, 1, 2, 4, 8], "truncation_values": [.01, .03, .05, .08]}}
    rows = service._live_settings_batch(protocol, {}, 20, 992)
    groups = {(x["universe"], x["neutralization"], x["decay"], x["truncation"]) for x in rows}
    assert len(rows) == 20
    assert 1 <= len(groups) <= 2
    assert {x["universe"] for x in rows} <= set(protocol["universes"])
    assert any(x["universe"]=="TOP1000" for x in rows)
    assert {x["neutralization"] for x in rows} == {"INDUSTRY", "SECTOR"}
    counts = {n: sum(1 for x in rows if x["neutralization"] == n) for n in ("INDUSTRY", "SECTOR")}
    assert abs(counts["INDUSTRY"] - counts["SECTOR"]) <= 1



def test_preview_excludes_none_and_balances_remaining_neutralizations():
    protocol = {"preset": "balanced", "candidate_count": 24, "random_seed": 17,
        "expressions": ["rank(ts_delta(field_a, 20))"], "fields": FIELDS,
        "categories": {x["id"]: x["category"] for x in FIELDS},
        "direction": {"allowed_mutations": list(service.MUTATION_METHODS)},
        "universes": ["TOP3000"], "neutralizations": ["NONE", "INDUSTRY", "SECTOR", "MARKET"]}
    report = service.preview(protocol)
    neuts = [row["settings"]["neutralization"] for row in report["generated_candidates"]]
    assert "NONE" not in neuts
    counts = {n: neuts.count(n) for n in ("INDUSTRY", "SECTOR", "MARKET")}
    assert max(counts.values()) - min(counts.values()) <= 1
    policy = report["preview_intelligence"]["neutralization_policy"]
    assert policy["excluded"] == ["NONE"]
    assert policy["selection"] == "equal-priority balanced rotation"


def test_deep_live_neutralization_is_balanced_and_not_learned_by_tpe():
    protocol = {"speed_profile": "deep", "universe": "TOP3000",
        "universes": ["TOP3000", "TOP1000"],
        "neutralizations": ["NONE", "INDUSTRY", "SECTOR", "MARKET"],
        "decay": 4, "truncation": .08,
        "direction": {"decay_values": [0, 1, 4, 8], "truncation_values": [.03, .08]}}
    archive = {f"x{i}": {"settings": {"universe": "TOP3000", "neutralization": "INDUSTRY", "decay": 4, "truncation": .08}, "fitness": 2.0} for i in range(12)}
    rows = service._live_settings_batch(protocol, archive, 31, 41)
    neuts = [x["neutralization"] for x in rows]
    assert "NONE" not in neuts
    counts = [neuts.count(n) for n in ("INDUSTRY", "SECTOR", "MARKET")]
    assert max(counts) - min(counts) <= 1

def test_fast_protocol_uses_user_concurrency_minimum_and_caps_robustness():
    from app.modules import evolve as api
    req = api.StudyReq(expressions=["rank(field_a)"], fields=[FIELDS[0]], candidate_count=60,
                       universes=["TOP3000", "TOP1000"], neutralizations=["INDUSTRY", "SECTOR"],
                       speed_profile="fast")
    protocol = api._protocol(req)
    assert protocol["speed_profile"] == "fast"
    assert protocol["concurrency"] == 3
    req2 = api.StudyReq(expressions=["rank(field_a)"], fields=[FIELDS[0]], candidate_count=60,
                        universes=["TOP3000"], neutralizations=["INDUSTRY"], speed_profile="fast", concurrency=6)
    assert api._protocol(req2)["concurrency"] == 6
    assert protocol["robustness_config_limit"] == 1
    assert protocol["direction"]["settings_group_limit"] == 1


@pytest.mark.parametrize("universes,neuts", [(["TOP3000","TOP500"],["COUNTRY","INDUSTRY"]),
                                            (["TOP3000"],["COUNTRY"])])
def test_evolution_rejects_stale_full_or_partial_domain(monkeypatch,universes,neuts):
    from app.modules import evolve as api
    monkeypatch.setattr(api.engine,"valid_universes",lambda *a:["TOP1200","TOP500"])
    monkeypatch.setattr(api.engine,"valid_neutralizations",lambda *a:{"NONE","INDUSTRY","MARKET"})
    req=api.StudyReq(expressions=["rank(field_a)"],fields=[FIELDS[0]],region="JPN",
                     universes=universes,neutralizations=neuts)
    with pytest.raises(api.HTTPException) as caught:
        api._protocol(req)
    assert caught.value.status_code==400


def test_evolution_rejects_market_context_when_none_is_the_only_neutralization(monkeypatch):
    from app.modules import evolve as api
    monkeypatch.setattr(api.engine, "valid_universes", lambda instrument, region, delay: ["TOP3000"])
    monkeypatch.setattr(api.engine, "valid_neutralizations", lambda instrument, region, delay=None: {"NONE"})
    req = api.StudyReq(expressions=["rank(field_a)"], fields=[FIELDS[0]],
                       instrument="EQUITY", region="USA", delay=1, universe="TOP3000",
                       universes=["TOP3000"], neutralizations=["NONE"])
    with pytest.raises(api.HTTPException) as exc:
        api._protocol(req)
    assert exc.value.status_code == 400
    assert "No valid universe/neutralization" in str(exc.value.detail)

def test_operator_shape_rejects_same_arity_but_different_type_contracts():
    scalar = {"name": "rank", "return_type": "SCALAR", "params": [
        {"name": "x", "kind": "positional", "required": True, "accepted_types": ["SCALAR"]}]}
    vector = {"name": "vec_avg", "return_type": "SCALAR", "params": [
        {"name": "x", "kind": "positional", "required": True, "accepted_types": ["VECTOR"]}]}
    assert service._operator_shape(scalar) != service._operator_shape(vector)


def test_protocol_carries_selectable_diversity_policy():
    from app.modules import evolve as api
    req = api.StudyReq(expressions=["rank(field_a)"], fields=[FIELDS[0]], candidate_count=24,
                       diversity_policy="novelty", novelty_pressure=.7)
    protocol = api._protocol(req)
    assert protocol["diversity_policy"] == "novelty"
    assert protocol["novelty_pressure"] == .7


def test_parent_selection_uses_alpha_dna_diversity_when_requested():
    rows = [
        {"expression": "ts_rank(field_a, 20)", "pareto_rank": 0, "fitness": 1.3},
        {"expression": "ts_rank(field_b, 60)", "pareto_rank": 0, "fitness": 1.25},
        {"expression": "group_zscore(ts_mean(field_c, 20), industry)", "pareto_rank": 1, "fitness": 1.0},
    ]
    picked, meta = service._select_research_parents(rows, 2, {"diversity_policy": "novelty", "novelty_pressure": .8})
    assert picked[0]["expression"] == rows[0]["expression"]
    assert any("group_zscore" in x["expression"] for x in picked)
    assert meta["policy"] == "novelty"
    assert meta["effective_pressure"] >= .65


def test_cancelled_live_generation_resumes_exact_pending_settings_group(monkeypatch, tmp_path):
    import json
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool
    from sqlalchemy.orm import sessionmaker
    from app.db.base import Base
    from app.db import models as M

    eng = create_engine(f"sqlite:///{tmp_path / 'evo-resume.db'}", poolclass=NullPool)
    Base.metadata.create_all(eng)
    Session = sessionmaker(bind=eng, expire_on_commit=False)
    monkeypatch.setattr(service, "SessionLocal", Session)
    monkeypatch.setattr(service.research_memory, "SessionLocal", Session)
    monkeypatch.setattr(service.xrepo, "SessionLocal", Session)
    monkeypatch.setattr(service.gen, "validate_expressions", lambda expressions, fields, max_operators, multi_field=True: {
        "results": [{"expr": e, "ok": True, "issues": []} for e in expressions]})
    candidates = [
        {"expression": "rank(field_a)", "parent": "rank(field_a)", "mutation": "seed-a", "strategy": "typed_gp", "birth_generation": 0},
        {"expression": "zscore(field_b)", "parent": "rank(field_a)", "mutation": "seed-b", "strategy": "typed_gp", "birth_generation": 0},
    ]
    monkeypatch.setattr(service, "_adaptive_candidates", lambda *a, **k: [dict(x) for x in candidates])
    monkeypatch.setattr(service, "_live_settings_batch", lambda protocol, archive, count, seed: [
        {"universe": "TOP3000", "neutralization": "INDUSTRY", "decay": 1, "truncation": .05},
        {"universe": "TOP3000", "neutralization": "INDUSTRY", "decay": 4, "truncation": .08},
    ])
    protocol = {
        "expressions": ["rank(field_a)"], "fields": FIELDS[:2], "categories": {},
        "population_size": 2, "elite_size": 1, "generations": 1, "max_operators": 6,
        "candidate_count": 2, "max_evaluations": 4, "universes": ["TOP3000"],
        "neutralizations": ["INDUSTRY"], "universe": "TOP3000", "decay": 4, "truncation": .08,
        "instrument": "EQUITY", "region": "USA", "delay": 1, "concurrency": 1,
        "preset": "quick", "speed_profile": "deep", "diversity_policy": "balanced", "novelty_pressure": .35,
        "direction": {"max_fields_per_expression": 2}, "random_seed": 123,
        "robustness_config_limit": 0, "correlation_checks": False, "final_walk_forward": False,
    }
    with Session() as db:
        row = M.EvolutionRun(hypothesis="resume", protocol_json=json.dumps(protocol), status="queued")
        db.add(row); db.commit(); db.refresh(row); run_id = row.id

    state = {"cancel": False, "calls": []}
    def sim_once(**kwargs):
        state["calls"].append((kwargs["decay"], tuple(kwargs["expressions"])))
        exprs = list(kwargs["expressions"])
        rows = [{"expr": e, "sharpe": 1.2, "fitness": 1.0, "turnover": .2, "returns": .05,
                 "margin": .01, "drawdown": .1, "passed": True, "alpha_id": f"a-{len(state['calls'])}"} for e in exprs]
        if len(state["calls"]) == 1:
            state["cancel"] = True
        return {"results": rows, "fresh_calls": len(exprs), "configs": len(exprs)}
    monkeypatch.setattr(service.sim, "run_simulation", sim_once)
    progress = lambda **kwargs: None
    first = service.run_evolution(run_id=run_id, protocol=protocol, progress=progress, should_cancel=lambda: state["cancel"])
    assert first["cancelled"] is True
    cp = first["checkpoint"]
    assert cp["pending_generation"] == 0
    assert cp["pending_group_index"] == 1
    assert len(cp["pending_candidates"]) == 2
    assert len(state["calls"]) == 1

    state["cancel"] = False
    before = len(state["calls"])
    second = service.run_evolution(run_id=run_id, protocol=protocol, progress=progress, should_cancel=lambda: False)
    assert second["cancelled"] is False
    # Resume skips the already-completed first settings group and executes only the remaining one.
    assert len(state["calls"]) == before + 1
    assert state["calls"][-1][0] == 4
    assert second["evaluated_expressions"] == 2

# 020 F · run the actual adaptive generator and SQL ledger with an offline transport.
@pytest.fixture
def lab020(tmp_path, monkeypatch):
    from app.evolution import study
    from app.experiment_core import repository
    from app.db.base import Base
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from test_search_020 import protocol
    engine = create_engine(f"sqlite:///{tmp_path / 'runs.db'}")
    Base.metadata.create_all(engine)
    for module in (study, service, repository):
        monkeypatch.setattr(module, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    # The fake transport must never ask the workstation for a real account.
    monkeypatch.setattr(study, "_guards", lambda owner, transport, db:
                        service.quality.BranchGuards("evolution", account=owner, db=db,
                                                     identity_provider=lambda: (owner, "fixture-operator")))
    p = protocol(monkeypatch, speed_profile="balanced", candidate_count=12, max_new=18)
    p["population_size"] = 6

    class Brain:
        def __init__(self):
            self.posts = []
            self.remaining = 500
            self.lose = self.interrupt = False

        def submit(self, batch):
            self.posts.append(batch)
            if self.lose:
                raise TimeoutError()
            return "fake-" + str(len(self.posts))

        def poll(self, receipt, batch):
            if self.interrupt:
                raise TimeoutError()
            return [dict(expr=x["expression"], alpha_id=f"{receipt}-{i}", fitness=1+i/10,
                         sharpe=1.6, turnover=.2+i/50) for i,x in enumerate(batch)]

    yield study, p, Brain
    engine.dispose()


@pytest.mark.parametrize("cut", ["sent_pilot", "generation", "sent_robustness", "receipt"])
def test_020_resume_matches_control(lab020, cut, record_property):
    study, p, Brain = lab020
    def run(owner, stop):
        transport = Brain()
        rid = study.prepare(owner, p)["run_id"]
        study.confirm(owner, rid, "job")
        def progress(**event):
            if stop and event["boundary"]==cut:
                study.control(owner, rid, "job", "pause")
        transport.interrupt = stop and cut=="receipt"
        study.drive(owner, rid, transport, progress, lambda: False)
        if stop:
            state = study.detail(owner, rid)
            assert state["status"] in ("paused","reconcile")
            if cut.startswith("sent_"):
                assert state["cost"]["reserved"] > 0 and state["cost"]["pending"] > 0
            transport.interrupt = False
            study.control(owner,rid,"job","resume",next_job="new")
            study.drive(owner, rid, transport, lambda **k: None, lambda: False)
        out = study.detail(owner, rid)
        assert out["status"]=="done"
        assert out["cost"]["accepted"]<=18 and out["cost"]["unknown"]==0
        assert any(t["phase"]=="robustness" for t in out["trials"])
        assert len({(x["expression"],str(x["settings"])) for b in transport.posts for x in b})==sum(map(len,transport.posts))
        return ([(t["expression"],t["settings"],t["receipt"],t["observations"],t["fitness"]) for t in out["trials"]],
                out["map"]["elites"], out["cost"])
    expected=run("reference",False)
    observed=run("resume",True)
    assert expected==observed
    from app.experiment_core.identity import stable_json,sha256_text
    record_property("resume",dict(cut=cut,expected=sha256_text(stable_json(expected)),
                          actual=sha256_text(stable_json(observed)),trials=len(observed[0]),
                          occupied=len(observed[1]),cost=observed[2]))


def test_020_unknown_no_repost_and_limits(lab020):
    study,p,Brain=lab020
    def launch(p):
        rid=study.prepare("A",p)["run_id"]
        study.confirm("A",rid,"job")
        return rid
    fake=Brain()
    fake.lose=True
    rid=launch(p)
    work=lambda:study.drive("A",rid,fake,lambda **k:None,lambda:False)
    work()
    assert study.detail("A",rid)["cost"]["unknown"]>0
    with pytest.raises(ValueError):
        study.control("A",rid,"job","resume",next_job="job2")
    assert len(fake.posts)==1
    with pytest.raises(ValueError,match="holds this evaluation"):
        rid=launch(p)
        work()
    assert len(fake.posts)==1
    # A different account must not inherit the first owner's quarantined lease.
    def launch(p):
        rid=study.prepare("B",p)["run_id"]
        study.confirm("B",rid,"job")
        return rid
    fake=Brain()
    work=lambda:study.drive("B",rid,fake,lambda **k:None,lambda:False)
    rid=launch(dict(p,max_new=4,max_evaluations=4,robustness_budget=0))
    work()
    data=study.detail("B",rid)
    assert data["cost"]["accepted"]==4 and not any(t["phase"]=="robustness" for t in data["trials"])
    rid=launch(dict(p,max_new=4,max_evaluations=4,robustness_budget=0))
    work()
    assert study.detail("B",rid)["cost"]["reused"]>=4
    assert study.detail("A",rid) is None


def test_020_branch_reproduce_are_estimates(lab020,monkeypatch):
    from app.modules import evolve as api
    study,p,Brain=lab020
    rid=study.prepare("A",p)["run_id"]
    study.confirm("A",rid,"job")
    fake=Brain()
    study.drive("A",rid,fake,lambda **k:None,lambda:False)
    monkeypatch.setattr(api,"_owner",lambda:"A")
    monkeypatch.setattr(api,"_submit",lambda *a:pytest.fail("unexpected job"))
    monkeypatch.setattr(api,"_validate_live",lambda p:None)
    for out in (api.reproduce(rid),api.branch(rid,api.BranchReq(generation=1))):
        assert out["preview_id"] and not out.get("job_id") and out["parent_run_id"]==rid
    with pytest.raises(ValueError):
        study.control("A",rid,"foreign","pause")

def test_020_stop_drains_only_accepted_and_quota_is_checked(lab020):
    study,p,Brain=lab020
    fake=Brain()
    fake.remaining=0
    rid=study.prepare("A",p)["run_id"]
    study.confirm("A",rid,"job")
    study.drive("A",rid,fake,lambda **k:None,lambda:False)
    view=study.detail("A",rid)
    assert view["status"]=="paused" and not fake.posts and view["cursor"]["reason"]=="quota"
    fake.remaining=12
    study.control("A",rid,"job","resume",next_job="new")
    def stop(**event):
        if event["boundary"]=="sent_pilot":
            study.control("A",rid,"new","cancel")
    study.drive("A",rid,fake,stop,lambda:False)
    view=study.detail("A",rid)
    assert len(fake.posts)==1 and view["status"]=="cancelled"
    assert view["cost"]["pending"]==view["cost"]["reserved"]==0
    assert view["cost"]["accepted"]==len(fake.posts[0])
    with pytest.raises(ValueError):
        study.control("A",rid,"new","resume",next_job="wrong")


def test_020_interrupted_cancel_cannot_issue_more(lab020):
    study,p,Brain=lab020
    fake=Brain()
    fake.interrupt=True
    rid=study.prepare("A",p)["run_id"]
    study.confirm("A",rid,"job")
    run=lambda:study.drive("A",rid,fake,lambda **k:None,lambda:False)
    run()
    sent=len(fake.posts)
    study.control("A",rid,"job","cancel")
    fake.interrupt=False
    study.control("A",rid,"job","resume",next_job="read")
    run()
    assert len(fake.posts)==sent and study.detail("A",rid)["status"]=="cancelled"
    assert study.detail("A",rid)["cost"]["pending"]==0
