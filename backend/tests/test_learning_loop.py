import time
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.db import models as M
from app.db.base import Base
from app.generation import operator_plan as P
from app.insights import learning


def sessions(tmp_path, name="learning.db"):
    engine = create_engine(f"sqlite:///{tmp_path/name}", poolclass=NullPool); Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def seed(Session):
    now = time.time()
    with Session() as db:
        # ts_rank wins 8 of 10, ts_delta 0 of 10; the universes split the passes.
        for i in range(10):
            db.add(M.SimResult(alpha_id=f"W{i}", expression=f"ts_rank(field_{i}, 20)", region="USA", delay=1,
                               universe="TOP3000", neutralization="INDUSTRY", sharpe=1.6 + i / 10, fitness=1.2,
                               passed_gate=i < 8, self_corr=(.2 + i / 20) if i < 5 else None, created_at=now - 3600))
            db.add(M.SimResult(alpha_id=f"L{i}", expression=f"ts_delta(field_{i}, 5)", region="USA", delay=1,
                               universe="TOP500", neutralization="MARKET", sharpe=-.3, fitness=.1, passed_gate=False,
                               gate_reasons='["LOW_SHARPE below cutoff"]', created_at=now - 3600))
        # Same idea as W0 in another window: the shortlist keeps one per idea.
        db.add(M.SimResult(alpha_id="W0b", expression="ts_rank(field_0, 60)", region="USA", delay=1, universe="TOP3000",
                           neutralization="INDUSTRY", sharpe=1.5, fitness=1.1, passed_gate=True, self_corr=.3, created_at=now - 3600))
        db.commit()


def test_operator_priors_rank_evidence_and_boost_only_supported_operators(monkeypatch, tmp_path):
    Session = sessions(tmp_path); monkeypatch.setattr(learning, "SessionLocal", Session); seed(Session)
    priors = learning.operator_priors("USA", 1)
    assert priors["ts_rank"]["lift"] > 1 > priors["ts_delta"]["lift"]
    assert learning.boosted_operators("USA", 1) == {"ts_rank"}
    assert learning.boosted_operators("EUR", 1) == set()        # no evidence: no boost


def test_weekly_learning_and_since_report(monkeypatch, tmp_path):
    Session = sessions(tmp_path); monkeypatch.setattr(learning, "SessionLocal", Session); seed(Session)
    out = learning.weekly_learning(7)
    assert out["this_period"]["simulations"] == 21 and out["this_period"]["passed"] == 9
    assert out["operators_working"][0]["op"] == "ts_rank"
    assert any(x["op"] == "ts_delta" for x in out["operators_not_working"])
    assert out["best_settings"][0]["universe"] == "TOP3000"
    assert any("ts_rank" in h for h in out["next_hypotheses"])
    report = learning.since_report(time.time() - 7200)
    assert report["simulations"] == 21 and report["common_failures"][0]["reason"] == "LOW_SHARPE"
    assert learning.since_report(time.time())["simulations"] == 0


def test_shortlist_is_one_per_idea_and_flags_unknown_correlation(monkeypatch, tmp_path):
    Session = sessions(tmp_path); monkeypatch.setattr(learning, "SessionLocal", Session); seed(Session)
    out = learning.shortlist("USA", 1, 20)
    ids = [x["alpha_id"] for x in out["shortlist"]]
    assert out["candidates"] == 9 and len(ids) == 8 and not ({"W0", "W0b"} <= set(ids))
    assert all(x["needs_evidence"] == (x["self_corr"] is None) for x in out["shortlist"])
    scores = [x["score"] for x in out["shortlist"]]
    assert scores == sorted(scores, reverse=True)


def test_since_report_counts_is_failures_per_measured_result(monkeypatch):
    rows = [SimpleNamespace(gate_reasons=f'["Sharpe 0.12<1", "Fitness 0.05<1", "turnover 83%≥70%", "{n} IS test fail"]',
                            passed_gate=False, inversion_candidate=False)
            for n, count in ((4, 67), (5, 40), (3, 13)) for _ in range(count)]
    monkeypatch.setattr(learning, "_rows", lambda **kw: rows)
    monkeypatch.setattr(learning, "_summary", lambda rows: {"simulations": len(rows)})
    out = learning.since_report(0)
    assert out["simulations"] == 120
    assert out["is_test_failures"] == [{"failed": 4, "count": 67}, {"failed": 5, "count": 40}, {"failed": 3, "count": 13}]
    assert all(not x["reason"].isdigit() for x in out["common_failures"])


def test_build_schedule_accepts_boost_without_breaking_rotation():
    fields = [{"id": f"f{i}", "type": "MATRIX", "dataset": "d"} for i in range(6)]
    ops = ["ts_rank", "ts_delta", "rank", "ts_mean", "ts_std_dev", "zscore"]
    plain = P.build_schedule(ops, fields, 12, seed=7)
    boosted = P.build_schedule(ops, fields, 12, seed=7, boost={"ts_rank"})
    assert len(boosted) == len(plain)
    assert len({s["operator"] for s in boosted}) >= min(len(ops), len({s["operator"] for s in plain}))


def test_follow_up_retests_passing_alphas_with_test_period(monkeypatch):
    from app.modules import simulate as S
    calls = []

    def fake_run(**kw):
        calls.append(kw)
        return {"results": [{"expr": c["expr"], "passed": c["expr"] == "a"} for c in kw["explicit_configs"]]}

    monkeypatch.setattr(S.service, "run_simulation", fake_run)
    req = S.SimulationReq(expressions=["a", "b", "c"], follow_up_test_period="P3Y0M0D", follow_up_max=2)
    main = {"results": [{"expr": "a", "passed": True, "fitness": 2, "universe": "TOP3000", "neutralization": "INDUSTRY"},
                        {"expr": "b", "passed": True, "fitness": 1, "universe": "TOP3000", "neutralization": "INDUSTRY"},
                        {"expr": "c", "passed": False, "fitness": 3}]}
    out = S._with_follow_up(main, req, lambda **k: None, lambda: False, 1.25, 1.0)
    assert calls[0]["test_period"] == "P3Y0M0D" and calls[0]["cache_policy"] == "prefer_cache"
    assert [c["expr"] for c in calls[0]["explicit_configs"]] == ["a", "b"]
    assert out["follow_up"]["tested"] == 2 and out["follow_up"]["held_up"] == 1
    # Off by default, and skipped for cancelled runs.
    assert "follow_up" not in S._with_follow_up(main, S.SimulationReq(expressions=["a"]), lambda **k: None, lambda: False, 1.25, 1.0)
    assert "follow_up" not in S._with_follow_up({**main, "cancelled": True}, req, lambda **k: None, lambda: False, 1.25, 1.0)
