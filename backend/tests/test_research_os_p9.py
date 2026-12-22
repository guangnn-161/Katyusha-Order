from app.portfolio import service


def _row(a, fitness, sharpe, turnover, vec, provenance=True):
    return {"alpha_id":a,"expression":f"rank(field_{a})","fitness":fitness,"sharpe":sharpe,"returns":.01,
            "turnover":turnover,"drawdown":.05,"prod_corr":.2,"passed_gate":True,"provenance_complete":provenance,
            "trial_fingerprint":f"trial-{a}" if provenance else "","configuration_fingerprint":f"cfg-{a}" if provenance else "",
            "candidate_fingerprint":f"cand-{a}" if provenance else "","dna":{"family_fingerprint":f"fam-{a}"},"dna_vector":vec}


def test_pareto_uses_only_common_measured_dimensions(monkeypatch):
    rows=[_row("a",1.4,1.8,.1,[0,0]),_row("b",1.1,1.6,.08,[2,0]),_row("c",.9,1.3,.2,[0,2])]
    rows[1]["drawdown"]=None
    monkeypatch.setattr(service,"_latest_records",lambda ids:(rows,[]))
    out=service.pareto(["a","b","c"])
    dims={x["name"] for x in out["dimensions"]}
    assert "drawdown" not in dims
    assert "fitness" in dims and "structural_novelty" in dims
    assert set(out["frontier"]) <= {"a","b","c"}
    assert "Missing evidence is never imputed" in out["note"]


def test_portfolio_evolution_preserves_explicit_objective_vector_and_provenance():
    rows=[_row("a",1.5,1.9,.10,[0,0]),_row("b",1.2,1.7,.08,[2,0]),_row("c",1.0,1.5,.12,[0,2]),_row("d",.8,1.4,.05,[2,2])]
    corr={"alpha_ids":["a","b","c","d"],"matrix":[[1,.1,.3,.2],[.1,1,.2,.4],[.3,.2,1,.15],[.2,.4,.15,1]],"days":900}
    out=service.evolve_sets(rows,corr,max_members=3,population=16,generations=4,seed=7)
    assert out["frontier"]
    assert {x["name"] for x in out["dimensions"]} >= {"weighted_fitness","weighted_sharpe","weighted_abs_correlation","structural_diversity"}
    for g in out["frontier"]:
        assert len(g["members"])>=2 and abs(sum(g["weights"])-1)<1e-8
        assert g["objectives"]["provenance_complete"] is True
        assert "portfolio Sharpe" in out["note"]


def test_meta_alpha_is_explicit_and_structurally_parseable():
    expr=service.meta_expression(["rank(field_a)","ts_rank(field_b, 20)","group_rank(field_c, sector)"],"rank_blend")
    assert expr.startswith("divide(")
    assert "rank(rank(field_a))" in expr
    # Alpha DNA parse is the structural/type sanity boundary for a proposal; simulation is separate.
    dna,_=service.build_alpha_dna(expr)
    assert dna["unique_operator_count"] >= 3
    spread=service.meta_expression(["rank(field_a)","rank(field_b)"],"rank_spread")
    assert spread.startswith("subtract(")
