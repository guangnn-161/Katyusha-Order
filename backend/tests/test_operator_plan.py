from collections import Counter

from app.generation import operator_plan as P
from app.generation import service as g

FIELDS = [
    {"id": "anl4_eps_est", "type": "MATRIX", "description": "Consensus EPS estimate for next fiscal year", "dataset_id": "analyst4"},
    {"id": "fnd6_debt_to_assets", "type": "MATRIX", "description": "Total debt to total assets ratio", "dataset_id": "fundamental6"},
    {"id": "news_event_flag", "type": "MATRIX", "description": "1 if a company news event announcement occurred", "dataset_id": "news12"},
    {"id": "close", "type": "MATRIX", "description": "Daily close price", "dataset_id": "pv1"},
    {"id": "opt_iv_vec", "type": "VECTOR", "description": "Implied volatility surface", "dataset_id": "option8"},
]


def test_fields_are_profiled_by_nature_and_data_category():
    profiles = {f["id"]: P.profile(f) for f in FIELDS}
    assert profiles["anl4_eps_est"]["category"] == "analyst"
    assert profiles["fnd6_debt_to_assets"]["category"] == "fundamental"
    assert profiles["fnd6_debt_to_assets"]["windows"] == [63, 126, 252] or tuple(profiles["fnd6_debt_to_assets"]["windows"]) == (63, 126, 252)
    assert profiles["news_event_flag"]["nature"] == "event"
    assert profiles["opt_iv_vec"]["is_vector"]


def test_schedule_visits_every_family_and_never_repeats_before_catalog_is_used():
    names = [x["name"] for x in g._regular_operator_catalog()]
    slots = P.build_schedule(names, FIELDS[:1], 60, seed=7)
    cores = [s["operator"] for s in slots]
    assert {s["family"] for s in slots[:12]} >= {"time_series", "cross_sectional", "group", "arithmetic", "conditional"}
    compatible = [n for n in names if P.compatible(n, P.profile(FIELDS[0]))]
    assert len(set(cores)) == min(60, len(compatible))      # no repeats while unused compatible ops remain
    assert P.build_schedule(names, FIELDS, 30, seed=1) != P.build_schedule(names, FIELDS, 30, seed=2)


def test_large_batches_use_many_operators_and_respect_data_nature():
    proposals = g._grammar_proposals(FIELDS, "single", 2000, seed=11, max_operators=3)
    checked = g.validate_expressions(proposals, FIELDS, 4, False)
    valid = [r["expr"] for r in checked["results"] if r["ok"]]
    ops = {o for e in valid for o in g._operators_in(e)}
    assert len(ops) >= 60 and {P.family(o) for o in ops} == set(P.FAMILIES)
    event_exprs = [e for e in g._enumeration_proposals(FIELDS, "single", 2000) if "news_event_flag" in e]
    assert event_exprs
    assert not [e for e in event_exprs if {"ts_zscore", "ts_rank", "zscore", "ts_std_dev"} & set(g._operators_in(e))]


def test_coverage_selection_spreads_core_operators_and_drops_repeated_ideas():
    pool = ["rank(close)"] * 3 + [f"rank(ts_delta(close, {w}))" for w in (5, 10, 20, 60)] + \
           g._enumeration_proposals(FIELDS, "single", 400)
    chosen, meta = P.coverage_select(pool, 80, FIELDS, seed=3)
    cores = Counter(g._operators_in(e)[0] for e in chosen)
    assert len(chosen) == 80 and max(cores.values()) <= 2
    assert sum(1 for e in chosen if e.startswith("rank(ts_delta(close")) <= 1    # same idea, different window
    old = {P.idea_key("rank(close)", {f["id"] for f in FIELDS})}
    again, _ = P.coverage_select(pool, 80, FIELDS, seed=3, previous_ideas=old)
    assert "rank(close)" not in again


def test_llm_runs_in_batches_with_operator_plan_and_idea_memory(monkeypatch):
    prompts = []

    class Provider:
        name = "fake"

    def fake_generate(multi, val, text, repair_rounds=2):
        prompts.append(text)
        size = int(text.split("Return ONLY a JSON array")[0].split("Output EXACTLY ")[1].split(" ")[0])
        start = len(prompts) * 100
        return {"valid": [f"ts_mean(close, {start + i})" for i in range(size)], "rejected": [], "provider": "fake", "model": "m"}

    monkeypatch.setattr(g.L, "default_chain", lambda preferred=None: [Provider()])
    monkeypatch.setattr(g.L, "generate_valid", fake_generate)
    monkeypatch.setattr(g, "record_usage", lambda *a, **k: None)
    from app.operators.offline_seed import dataframe
    monkeypatch.setattr(g.engine, "operators_df", lambda: dataframe("REGULAR"))
    out = g.run_generation(mode="single", prompt="", region="USA", delay=1, instrument="EQUITY", universe="TOP3000",
                           dataset_names=[], fields=FIELDS, categories={}, max_operators=4, n=100, repair_rounds=0,
                           region_note="", progress=lambda **_: None, economic_review=False, seed=5)
    assert len(prompts) == 5 and all("OPERATOR PLAN FOR THIS BATCH" in p for p in prompts)
    assert "IDEAS ALREADY GENERATED IN THIS RUN" in prompts[-1]          # second wave sees the first
    assert len(out["valid"]) == 1                                         # one idea, many windows → kept once
    assert sum(1 for r in out["rejected"] if "REPEATED_IDEA" in r["issues"]) == 99


def test_economic_review_minimum_score_is_applied(monkeypatch):
    class Result:
        expressions = ["KEEP|5|clear", "KEEP|2|weak", "DROP|4|nonsense"]

    class Multi:
        def __init__(self, chain): pass
        def generate_list(self, meta, n=None): return Result()

    monkeypatch.setattr(g.L, "MultiLLM", Multi)
    kept, dropped = g._economic_review(["rank(close)", "zscore(close)", "sign(close)"], FIELDS, "USA", 1, "EQUITY",
                                       chain=[object()], min_score=3)
    assert kept == ["rank(close)"] and [e for e, _ in dropped] == ["zscore(close)", "sign(close)"]


def test_alpha_lab_builds_full_depth_without_repeating_helpers():
    from collections import Counter
    for depth in (2, 3, 4):
        pool = g._grammar_proposals(FIELDS, "single", 400, seed=21, max_operators=depth, fill=True) \
            + g._enumeration_proposals(FIELDS, "single", 400)
        valid = [r["expr"] for r in g.validate_expressions(pool, FIELDS, depth, False)["results"] if r["ok"]]
        chosen, _ = P.coverage_select(valid, 300, FIELDS, seed=2, target_ops=depth)
        assert all(g._depth(g._operators_in(e)) == depth for e in chosen)      # vec_* not counted, like the validator
        share = Counter(o for e in chosen for o in set(g._operators_in(e)))
        # no operator dominates: within 2.5x the average use (a smaller catalog means more reuse per operator)
        assert max(share.values()) <= max(.10 * len(chosen), 2.5 * sum(share.values()) / len(share))
        assert share["ts_delay"] / len(chosen) <= .12            # was ~21% before; depends on catalog size


def test_llm_prompt_asks_for_exact_operator_count(monkeypatch):
    from app.operators.offline_seed import dataframe
    monkeypatch.setattr(g.engine, "operators_df", lambda: dataframe("REGULAR"))
    prompt = g.build_prompt(mode="single", prompt="", region="USA", delay=1, instrument="EQUITY", universe="TOP3000",
                            dataset_names=[], fields=FIELDS, categories={}, max_operators=3, n=10, region_note="")
    assert "Use EXACTLY 3 operators" in prompt and "use fewer when sufficient" not in prompt
