from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.db.base import Base
from app.db import models as M
from app.simulation import staged


def _db(monkeypatch, tmp_path, rows):
    eng = create_engine(f"sqlite:///{tmp_path / 'sim.db'}", poolclass=NullPool)
    Base.metadata.create_all(eng)
    factory = sessionmaker(bind=eng, expire_on_commit=False)
    monkeypatch.setattr(staged, "SessionLocal", factory)
    with factory() as db:
        for universe, neut, passed, sharpe in rows:
            db.add(M.SimResult(region="USA", delay=1, universe=universe, neutralization=neut,
                               passed_gate=passed, sharpe=sharpe, fitness=1.0 if passed else .2))
        db.commit()


def test_priors_learn_from_history_and_keep_user_order_without_it(monkeypatch, tmp_path):
    history = [("TOP1000", "SUBINDUSTRY", True, 2.0)] * 12 + [("TOP3000", "INDUSTRY", False, .3)] * 12
    _db(monkeypatch, tmp_path, history)
    ranked = staged.config_priors("USA", 1, ["TOP3000", "TOP1000"], ["INDUSTRY", "SUBINDUSTRY"])
    assert (ranked[0]["universe"], ranked[0]["neutralization"]) == ("TOP1000", "SUBINDUSTRY")
    assert ranked[0]["evidence"] == 12 and ranked[-1]["evidence"] in (0, 12)
    empty = tmp_path / "empty"; empty.mkdir()
    _db(monkeypatch, empty, [])
    fresh = staged.config_priors("EUR", 1, ["TOP2500", "TOP1200"], ["MARKET", "SECTOR"])
    assert [(x["universe"], x["neutralization"]) for x in fresh][0] == ("TOP2500", "MARKET")


def test_staged_run_screens_broadens_promising_and_negates_strong_negatives(monkeypatch, tmp_path):
    _db(monkeypatch, tmp_path, [("TOP1000", "SUBINDUSTRY", True, 2.0)] * 10)
    outcome = {"good": 1.9, "weak": .2, "neg": -1.6}
    calls = []

    def simulate(expressions, configs, stage):
        calls.append((stage, configs))
        rows = []
        for c in configs:
            base = c["expr"].replace("-(", "").rstrip(")") if c["expr"].startswith("-(") else c["expr"]
            sharpe = outcome[base] * (-1 if c["expr"].startswith("-(") else 1)
            rows.append({"expr": c["expr"], "sharpe": sharpe, "fitness": 1.1 if sharpe > 1.5 else .1,
                         "passed": sharpe > 1.5, "universe": c["universe"], "neutralization": c["neutralization"]})
        return {"results": rows, "fresh_simulated": len(rows), "cancelled": False, "errors": []}

    out = staged.run_staged(simulate=simulate, expressions=["good", "weak", "neg"], region="USA", delay=1,
                            universes=["TOP3000", "TOP1000"], neutralizations=["INDUSTRY", "SUBINDUSTRY"], broaden=2)
    screen = calls[0][1]
    assert {(c["universe"], c["neutralization"]) for c in screen} == {("TOP1000", "SUBINDUSTRY")}   # best track record
    broaden = calls[1][1]
    assert [c["expr"] for c in broaden].count("good") == 2          # promising: two more configurations
    assert "weak" not in [c["expr"] for c in broaden]                # not worth more simulations
    assert "-(neg)" in [c["expr"] for c in broaden]                  # strong negative: tested negated
    info = out["staged"]
    assert info["simulations"] == 3 + 3 and info["manual_equivalent"] == 12 and info["saved"] == 6
    assert out["passed"] == sum(1 for r in out["results"] if r["passed"]) >= 2


def test_budget_caps_total_simulations(monkeypatch, tmp_path):
    _db(monkeypatch, tmp_path, [])

    def simulate(expressions, configs, stage):
        return {"results": [{"expr": c["expr"], "sharpe": 2.0, "fitness": 1.2, "passed": True} for c in configs],
                "fresh_simulated": len(configs), "errors": []}
    out = staged.run_staged(simulate=simulate, expressions=[f"e{i}" for i in range(10)], region="USA", delay=1,
                            universes=["TOP3000", "TOP1000", "TOP500"], neutralizations=["INDUSTRY"], budget=14, broaden=2)
    assert out["staged"]["simulations"] == 14 and out["staged"]["screened"] == 10


def test_estimate_reports_saving():
    est = staged.estimate(100, 12, 2)
    assert est["manual"] == 1200 and est["staged_estimate"] < 300 and est["saving_pct"] > 70
