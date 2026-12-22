from __future__ import annotations

import pandas as pd


def test_fresh_simulation_start_skips_exact_cache_scan(monkeypatch, tmp_path):
    from app.modules import simulate as mod

    calls = {"cache": 0, "session": 0, "submit": 0}

    def forbidden_cache(**_kwargs):
        calls["cache"] += 1
        raise AssertionError("fresh simulation must not scan exact cache")

    monkeypatch.setattr(mod.service, "estimate_exact_cache", forbidden_cache)
    monkeypatch.setattr(mod.engine, "require_session_window", lambda *_a, **_k: calls.__setitem__("session", calls["session"] + 1))
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    monkeypatch.setattr(mod.engine, "cached_user_profile", lambda: {"user_id": "perf-fixture"})

    def submit(kind, fn, *, job_id, local_only):
        assert job_id and not local_only
        calls["submit"] += 1
        return job_id

    monkeypatch.setattr(mod.jobs, "submit", submit)

    req = mod.SimulationReq(expressions=["rank(field_a)"], cache_policy="fresh")
    out = mod.run(req)

    assert out["job_id"]
    assert calls == {"cache": 0, "session": 1, "submit": 1}
    assert mod.run(req) == {**out, "replayed": True}
    assert calls == {"cache": 0, "session": 2, "submit": 1}


def test_exact_cache_estimate_uses_one_bulk_lookup_for_multi_config(monkeypatch):
    from app.simulation import service as sim

    seen = []
    monkeypatch.setattr(sim, "get_policy", lambda: {"exact_cache": True})

    def bulk(items):
        seen.append(list(items))
        return {}

    monkeypatch.setattr(sim.xrepo, "cached_trials", bulk)
    monkeypatch.setattr(sim.xrepo, "cached_trial", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("single lookup path used")))

    out = sim.estimate_exact_cache(
        expressions=["rank(field_a)", "rank(field_b)"],
        region="USA", delay=1, instrument="EQUITY",
        universes=["TOP3000", "TOP1000"], neutralizations=["INDUSTRY", "SUBINDUSTRY"],
        decay=4, truncation=.08, test_period="P0Y0M0D", pasteurization="ON",
        unit_handling="VERIFY", nan_handling="OFF", max_trade="OFF", visualization=False,
    )

    assert out["configurations"] == 8
    assert out["fresh"] == 8
    assert len(seen) == 1
    assert len(seen[0]) == 8


def test_field_dataframe_cache_is_bounded(monkeypatch):
    from app.brain import engine

    engine._cache["fields"].clear()
    monkeypatch.setattr(engine, "_FIELD_CACHE_MAX", 2)
    monkeypatch.setattr(engine, "valid_combo", lambda instrument, region, delay, universe: (region, delay, universe))
    monkeypatch.setattr(engine, "require_session", lambda: object())

    def fake_brain_call(_label, _fn, dataset_ids, **_kwargs):
        ds = dataset_ids[0]
        return pd.DataFrame([{"id": f"{ds}_field", "dataset": ds}])

    monkeypatch.setattr(engine, "brain_call", fake_brain_call)

    for ds in ["d1", "d2", "d3"]:
        frame, raw = engine.fetch_fields([ds], region="USA", universe="TOP3000", delay=1)
        assert raw == 1
        assert len(frame) == 1

    assert len(engine._cache["fields"]) == 2
    keys = list(engine._cache["fields"].keys())
    assert any("d2" in key for key in keys)
    assert any("d3" in key for key in keys)
    assert not any("d1" in key for key in keys)


def test_overview_summary_uses_durable_usage_aggregate(monkeypatch):
    # Regression: summary previously materialized the entire SimResult table and later a refactor
    # accidentally referenced the removed local variable `agg`.
    from app.analytics import service as analytics
    from app.db.base import Base
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(analytics, "SessionLocal", sessionmaker(bind=engine))
    try:
        out = analytics.summary()
    finally:
        engine.dispose()
    assert "diversity" in out
    assert isinstance(out["diversity"]["operators"], int)
    assert isinstance(out["diversity"]["regions"], int)
