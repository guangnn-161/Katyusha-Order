import threading

from tests.test_research_os_p8 import _wire_sim


def _run(sim, stop, **overrides):
    kwargs = dict(expressions=[f"rank(field_{i})" for i in range(60)], region="USA", delay=1,
        universes=["TOP3000"], neutralizations=["INDUSTRY"], decay=4, truncation=.08, test_period="P0Y0M0D",
        pasteurization="ON", unit_handling="VERIFY", nan_handling="OFF", max_trade="OFF", visualization=False,
        concurrency=1, limit_of_multi=2, max_turnover=.7, min_sharpe=1.58, min_fitness=1.0, max_corr=.7, tag="",
        winner_tag="", winner_color="GREEN", tag_winners_above=2, check_submission=False, get_pnl=False, get_stats=False,
        resource_profile="balanced", adaptive_orchestration=False, progress=lambda **kw: None, should_cancel=stop.is_set)
    kwargs.update(overrides)
    return sim.run_simulation(**kwargs)


def test_stop_keeps_results_of_batches_already_running_on_brain(monkeypatch):
    from app.simulation import service as sim
    _wire_sim(monkeypatch, sim)
    stop = threading.Event(); batches = []

    def simulate_multi(_session, batch, should_cancel=None, **kw):
        batches.append([x.get("regular") for x in batch])
        stop.set()                                   # the user presses Stop while BRAIN is working
        assert should_cancel() is False              # in-flight polling continues through the grace period
        return [{"alpha_id": f"id-{len(batches)}-{i}", "simulate_data": x} for i, x in enumerate(batch)]
    monkeypatch.setattr(sim.ace, "simulate_multi_alpha", simulate_multi)
    out = _run(sim, stop)
    submitted = sum(len(b) for b in batches)
    assert submitted < 60                                # no new wave is submitted after Stop
    assert out["cancelled"] and out["fresh_simulated"] == submitted   # every batch already on BRAIN is saved


def test_stop_without_running_batches_submits_nothing(monkeypatch):
    from app.simulation import service as sim
    _wire_sim(monkeypatch, sim)
    stop = threading.Event(); stop.set()
    monkeypatch.setattr(sim.ace, "simulate_multi_alpha", lambda *a, **k: (_ for _ in ()).throw(AssertionError("submitted")))
    out = _run(sim, stop)
    assert out["cancelled"]
