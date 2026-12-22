import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.db.base import Base
from app.forge import checkpoints

@pytest.fixture(autouse=True)
def local_checkpoint_db(tmp_path,monkeypatch):
    engine=create_engine(f"sqlite:///{tmp_path/'forge.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(checkpoints,"SessionLocal",sessionmaker(engine,expire_on_commit=False))
    yield
    engine.dispose()

from app.forge import service


def test_forge_context_policy_prefers_selected_universe(monkeypatch):
    monkeypatch.setattr(service.engine, "valid_universes", lambda *a, **k: ["TOP3000", "TOP1000"])
    monkeypatch.setattr(service.engine, "valid_neutralizations", lambda *a, **k: {"INDUSTRY", "SUBINDUSTRY", "NONE"})
    p=service._context_policy("USA",1,"EQUITY","TOP1000")
    assert p["primary_universe"] == "TOP1000"
    assert p["primary_neutralization"] in {"INDUSTRY","SUBINDUSTRY"}
    assert "NONE" not in p["neutralizations"]
    assert p["excluded_neutralizations"] == ["NONE"]


def test_forge_aggregate_rewards_cross_context_robustness():
    rows=[
        {"expr":"a","sharpe":2.0,"fitness":1.5,"turnover":.1,"drawdown":.03,"passed":True},
        {"expr":"a","sharpe":1.8,"fitness":1.4,"turnover":.1,"drawdown":.04,"passed":True},
        {"expr":"b","sharpe":3.0,"fitness":2.2,"turnover":.1,"drawdown":.03,"passed":True},
        {"expr":"b","sharpe":-1.0,"fitness":.2,"turnover":.1,"drawdown":.2,"passed":False},
    ]
    out=service._aggregate(rows)
    assert out[0]["expression"] == "a"
    assert out[0]["contexts"] == 2


def test_forge_preview_uses_local_catalog(monkeypatch):
    monkeypatch.setattr(service.catalog, "local_fields", lambda *a, **k: [{"id":"x","type":"MATRIX","dataset_id":"ds"}])
    monkeypatch.setattr(service, "_context_policy", lambda *a, **k: {"primary_universe":"TOP3000","neutralizations":["INDUSTRY"]})
    d=service.preview(dataset_ids=["ds"],region="USA",delay=1,universe="TOP3000")
    assert d["ready"] is True
    assert d["field_count"] == 1


def test_autopilot_rotates_fields_before_reuse():
    fields=[{"id":"a","type":"MATRIX"},{"id":"b","type":"MATRIX"},{"id":"c","type":"MATRIX"}]
    exprs=[
        "rank(a)", "zscore(a)", "ts_mean(a, 20)",
        "rank(b)", "zscore(b)", "ts_mean(b, 20)",
        "rank(c)", "zscore(c)", "ts_mean(c, 20)",
    ]
    ordered=service._diverse_candidate_order(exprs,fields,6,731)
    from app.generation import service as generation
    primaries=[generation._fields_in(x,{"a","b","c"})[0] for x in ordered[:3]]
    assert set(primaries)=={"a","b","c"}


def test_autopilot_operator_atlas_uses_broad_regular_catalog_and_respects_ceiling():
    from app.generation import service as generation
    fields=[{"id":"a","type":"MATRIX"},{"id":"b","type":"MATRIX"},{"id":"c","type":"VECTOR"}]
    catalog=generation._regular_operator_catalog()
    proposals=generation._operator_atlas_proposals(fields,"multi",4,180,731)
    assert proposals
    # vec_* reducers are not counted toward the ceiling, exactly as the validator applies it
    assert max(generation._depth(generation._operators_in(x)) for x in proposals) <= 4
    used={o for x in proposals for o in generation._operators_in(x)}
    # The Operator-Atlas arm should exercise essentially the whole locally known REGULAR catalog,
    # not the old small hand-picked list. A few group-only operators may only appear as components.
    assert len(used) >= min(60, max(1, len(catalog)-8))
    assert any(generation._depth(generation._operators_in(x)) < 4 for x in proposals)
    assert any(generation._depth(generation._operators_in(x)) == 4 for x in proposals)


def test_autopilot_job_api_exposes_live_nested_progress(monkeypatch):
    from app.modules.forge import job as job_api
    from app.modules import forge as forge_module

    monkeypatch.setattr(forge_module.jobs, "is_active", lambda _jid: True)
    monkeypatch.setattr(forge_module.jobs, "get", lambda _jid: {
        "id": "abc123",
        "status": "running",
        "message": "Stage 1 · simulating 120 candidates",
        "phase": "brain_poll",
        "autopilot_stage": "stage1",
        "done": 24,
        "total": 120,
        "sample": ["rank(x)"],
        "sample_candidates": [{"expression": "rank(x)", "source": "operator_atlas", "operator_count": 1}],
        "worker_active": 3,
        "queued_configs": 96,
        "configs_succeeded": 21,
        "proposal_count": 360,
        "validated_count": 120,
        "survivor_count": 0,
    })
    row = job_api("abc123")
    assert row["active"] is True
    assert row["progress"]["phase"] == "stage1"
    assert row["progress"]["engine_phase"] == "brain_poll"
    assert row["progress"]["done"] == 24
    assert row["progress"]["sample_candidates"][0]["expression"] == "rank(x)"
    assert row["progress"]["worker_active"] == 3


def test_autopilot_candidate_samples_include_structure_metadata():
    fields = [{"id": "x", "type": "MATRIX"}, {"id": "y", "type": "MATRIX"}]
    rows = service._candidate_samples(
        ["ts_mean(x, 20)", "divide(x, add(y, 0.0001))"],
        fields,
        {"ts_mean(x, 20)": "operator_atlas", "divide(x, add(y, 0.0001))": "typed_grammar"},
        limit=12,
    )
    assert rows[0]["expression"] == "ts_mean(x, 20)"
    assert rows[0]["field_count"] == 1
    assert rows[0]["operator_count"] >= 1
    assert rows[1]["field_count"] == 2
    assert rows[1]["source"] == "typed_grammar"


def test_autopilot_interrupted_job_is_not_active(monkeypatch):
    from app.modules.forge import job as job_api
    from app.modules import forge as forge_module

    monkeypatch.setattr(forge_module.jobs, "get", lambda _jid: {
        "id": "stale123",
        "status": "interrupted",
        "message": "Backend restarted; this AutoPilot run is no longer active. Start a new run.",
        "done": 89,
        "total": 200,
    })
    monkeypatch.setattr(forge_module.jobs, "is_active", lambda _jid: False)

    row = job_api("stale123")
    assert row["active"] is False
    assert row["recoverable"] is False
    assert row["status"] == "interrupted"
    assert row["progress"]["done"] == 89


def test_autopilot_running_flag_requires_live_worker(monkeypatch):
    from app.modules.forge import job as job_api
    from app.modules import forge as forge_module

    monkeypatch.setattr(forge_module.jobs, "get", lambda _jid: {
        "id": "orphan123",
        "status": "running",
        "message": "old persisted row",
        "done": 12,
        "total": 100,
    })
    monkeypatch.setattr(forge_module.jobs, "is_active", lambda _jid: False)

    row = job_api("orphan123")
    assert row["active"] is False
    assert row["status"] == "interrupted"
    assert "no longer active" in row["message"]


def test_autopilot_context_pairs_cover_every_valid_pair_before_reuse():
    pairs = service._context_pairs({
        "universes": ["U1", "U2"],
        "neutralizations": ["N1", "N2", "N3"],
    })
    assert len(pairs) == 6
    assert len(set(pairs)) == 6
    assert {u for u, _ in pairs} == {"U1", "U2"}
    assert {n for _, n in pairs} == {"N1", "N2", "N3"}
    # Diversity-first ordering changes both axes immediately when both are available.
    assert pairs[0][0] != pairs[1][0]
    assert pairs[0][1] != pairs[1][1]


def test_autopilot_tiny_run_gets_different_second_context_when_possible():
    pairs = [("U1", "N1"), ("U2", "N2"), ("U1", "N2")]
    stage1 = service._assign_contexts(["rank(x)"], pairs)
    first = service._assignment_map(stage1)
    stage2 = service._assign_contexts(["rank(x)"], pairs, prior=first)
    second = service._assignment_map(stage2)
    assert first["rank(x)"] != second["rank(x)"]


def test_autopilot_run_randomizes_baseline_and_changes_survivor_context(monkeypatch):
    fields = [{"id": "a", "type": "MATRIX"}, {"id": "b", "type": "MATRIX"}]
    exprs = ["rank(a)", "zscore(a)", "rank(b)", "zscore(b)"]
    monkeypatch.setattr(service.catalog, "local_fields", lambda *a, **k: fields)
    monkeypatch.setattr(service, "_context_policy", lambda *a, **k: {
        "universes": ["U1", "U2"],
        "neutralizations": ["N1", "N2"],
        "primary_universe": "U1",
        "primary_neutralization": "N1",
    })
    monkeypatch.setattr(service, "_proposal_pool", lambda *a, **k: (exprs, {x: "operator_atlas" for x in exprs}, {"operator_atlas": 4}))
    monkeypatch.setattr(service.generation, "validate_expressions", lambda proposals, *a, **k: {
        "results": [{"expr": x, "ok": True} for x in proposals]
    })
    monkeypatch.setattr(service, "_diverse_candidate_order", lambda values, *a, **k: list(values))
    calls = []
    def fake_sim(**kw):
        cfgs = kw.get("explicit_configs") or []
        calls.append(cfgs)
        return {"results": [
            {"expr": c["expr"], "sharpe": 2.0, "fitness": 1.4, "turnover": .1,
             "drawdown": .02, "passed": True, "universe": c["universe"],
             "neutralization": c["neutralization"]}
            for c in cfgs
        ]}
    monkeypatch.setattr(service.simulation, "run_simulation", fake_sim)

    out = service.run(dataset_ids=["ds"], region="USA", delay=1, universe="U1",
                      field_ids=["a", "b"], candidate_budget=4, max_operators=2,
                      progress=lambda **k: None, should_cancel=lambda: False)
    assert len(calls) == 3
    stage1, stage2, holdout = calls
    assert len({(x["universe"], x["neutralization"]) for x in stage1}) == 4
    first = {x["expr"]: (x["universe"], x["neutralization"]) for x in stage1}
    second = {x["expr"]: (x["universe"], x["neutralization"]) for x in stage2}
    assert all(first[e] != second[e] for e in second)
    assert out["configurations_reserved"] <= out["configuration_budget"]
    assert out["diversity"]["context_pairs_used_total"] == 4
    assert all((c["universe"],c["neutralization"]) == first[c["expr"]] for c in holdout)



def test_autopilot_rejects_none_only_context(monkeypatch):
    monkeypatch.setattr(service.engine, "valid_universes", lambda *a, **k: ["TOP3000"])
    monkeypatch.setattr(service.engine, "valid_neutralizations", lambda *a, **k: {"NONE"})
    p = service._context_policy("USA", 1, "EQUITY", "TOP3000")
    assert p["neutralizations"] == []
    assert p["primary_neutralization"] == ""


def test_autopilot_strict_validation_rejects_missing_comparator_operands():
    from app.generation import service as generation
    fields = [{"id": "x", "type": "MATRIX", "dataset_id": "ds"}]
    expr = "group_neutralize(ts_mean(if_else(greater_equal(), x, -(x)), 10), industry)"
    out = generation.validate_expressions([expr], fields, 8, multi_field=False)
    row = out["results"][0]
    assert row["ok"] is False
    assert any(i["code"] in {"ARITY", "MISSING_REQUIRED_ARGS"} for i in row["issues"])
    strict = generation.operator_issues(expr, {}, generation._strict_arity_specs())
    assert any(code == "MISSING_REQUIRED_ARGS" for code, _ in strict)


def test_autopilot_operator_atlas_never_emits_zero_arg_binary_comparators():
    from app.generation import service as generation
    fields = [{"id": "x", "type": "MATRIX", "dataset_id": "ds"}]
    proposals = generation._operator_atlas_proposals(fields, "single", 4, 250, 731)
    banned = ("greater_equal()", "greater()", "less()", "less_equal()", "equal()", "not_equal()")
    assert proposals
    assert not any(any(token in expr for token in banned) for expr in proposals)
