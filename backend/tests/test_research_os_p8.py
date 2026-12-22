import pandas as pd

from app.simulation import orchestration


def test_resource_profiles_are_bounded_policy_settings():
    custom=orchestration.resolve_resource_plan("custom",requested_concurrency=7,requested_batch_size=9)
    assert custom.initial_concurrency==7 and custom.max_concurrency==7
    assert custom.initial_batch_size==9 and custom.max_batch_size==9
    economy=orchestration.resolve_resource_plan("economy",requested_concurrency=8,requested_batch_size=10)
    balanced=orchestration.resolve_resource_plan("balanced",requested_concurrency=1,requested_batch_size=2)
    aggressive=orchestration.resolve_resource_plan("aggressive",requested_concurrency=1,requested_batch_size=2)
    assert economy.max_concurrency < balanced.max_concurrency < aggressive.max_concurrency
    assert economy.retry_limit <= balanced.retry_limit <= aggressive.retry_limit
    estimate=orchestration.estimate_plan(fresh_configurations=41,profile="balanced",requested_concurrency=3,requested_batch_size=10)
    assert estimate["fresh_configurations"]==41
    assert estimate["cost_unit"]=="unique semantic trial configurations"
    assert "ETA" in estimate["note"]


def test_adaptive_geometry_backs_off_and_grows_only_inside_caps():
    plan=orchestration.resolve_resource_plan("balanced",requested_concurrency=3,requested_batch_size=8)
    c,b,why=orchestration.adapt_geometry(current_concurrency=3,current_batch_size=8,plan=plan,
        wave_configs=16,wave_failures=5,average_batch_seconds=30,throttle_events=0)
    assert (c,b)==(2,6) and "backoff" in why
    c,b,why=orchestration.adapt_geometry(current_concurrency=3,current_batch_size=8,plan=plan,
        wave_configs=16,wave_failures=0,average_batch_seconds=20,throttle_events=0)
    assert c==4 and b==9 and "increased" in why
    # It may never grow past the selected policy cap.
    c,b,_=orchestration.adapt_geometry(current_concurrency=4,current_batch_size=10,plan=plan,
        wave_configs=20,wave_failures=0,average_batch_seconds=20,throttle_events=0)
    assert (c,b)==(4,10)


def _wire_sim(monkeypatch, sim):
    monkeypatch.setattr(sim, "_valid_neuts", lambda instrument, region, neuts, progress=None: neuts)
    monkeypatch.setattr(sim, "get_policy", lambda: {"exact_cache": True})
    monkeypatch.setattr(sim.xrepo, "acquire_lease", lambda *a, **k: True)
    monkeypatch.setattr(sim.xrepo, "release_lease", lambda *a, **k: None)
    monkeypatch.setattr(sim.xrepo, "record_trial", lambda *a, **k: "trial")
    monkeypatch.setattr(sim.engine, "require_session", lambda: object())
    monkeypatch.setattr(sim.engine, "current_trace_id", lambda: "trace-p8")
    monkeypatch.setattr(sim.ace, "generate_alpha", lambda expr, **kw: {
        "type":"REGULAR","settings":{"instrumentType":"EQUITY","region":kw["region"],"universe":kw["universe"],
        "delay":kw["delay"],"decay":kw["decay"],"neutralization":kw["neutralization"],"truncation":kw["truncation"]},
        "regular":expr,
    })
    monkeypatch.setattr("app.simulation.evidence.fetch_evidence", lambda _s, aid, data, **k: {
        "alpha_id":aid,"simulate_data":data,
        "is_stats":pd.DataFrame([{"sharpe":1.8,"fitness":1.2,"turnover":.1,"returns":.01}]),
        "is_tests":pd.DataFrame(),
    })
    monkeypatch.setattr(sim.ace, "_delete_duplicates_from_result", lambda rows: rows)
    monkeypatch.setattr(sim.ace, "set_alpha_properties", lambda *a, **k: None)
    class FakeDb:
        def __enter__(self): return self
        def __exit__(self,*a): return False
        def add(self,*a,**k): pass
        def commit(self): pass
    monkeypatch.setattr(sim, "SessionLocal", lambda: FakeDb())


def test_child_poll_failure_preserves_success_without_reposting(monkeypatch):
    from app.simulation import service as sim
    _wire_sim(monkeypatch,sim)
    calls=[]
    def simulate_multi(_session,batch,**kw):
        calls.append([x.get("regular") for x in batch])
        if len(calls)==1:
            return [
                {"alpha_id":"ok-a","simulate_data":batch[0]},
                {"alpha_id":None,"simulate_data":batch[1],"error":"child status request failed: ConnectionError","error_kind":"child_network"},
            ]
        raise AssertionError("Do not resubmit after losing a receipt lookup")
    monkeypatch.setattr(sim.ace,"simulate_multi_alpha",simulate_multi)
    events=[]
    out=sim.run_simulation(expressions=["rank(field_a)","rank(field_b)"],region="USA",delay=1,
        universes=["TOP3000"],neutralizations=["INDUSTRY"],decay=4,truncation=.08,test_period="P0Y0M0D",
        pasteurization="ON",unit_handling="VERIFY",nan_handling="OFF",max_trade="OFF",visualization=False,
        concurrency=1,limit_of_multi=2,max_turnover=.7,min_sharpe=1.58,min_fitness=1.0,max_corr=.7,tag="",
        winner_tag="",winner_color="GREEN",tag_winners_above=2,check_submission=False,get_pnl=False,get_stats=False,
        resource_profile="balanced",adaptive_orchestration=False,progress=lambda **kw:events.append(kw),should_cancel=lambda:False)
    assert calls == [["rank(field_a)", "rank(field_b)"]]
    assert out["fresh_simulated"] == 1
    assert out["failure_summary"] == {"child_network": 1}
    assert out["orchestration"]["retried_configs"] == 0
    assert out["orchestration"]["recovered_configs"] == 0
    assert not any(e.get("configs_retried") for e in events)


def test_deterministic_rejection_is_not_retried(monkeypatch):
    from app.simulation import service as sim
    _wire_sim(monkeypatch,sim)
    calls=[]
    def simulate_multi(_session,batch,**kw):
        calls.append(len(batch))
        return [{"alpha_id":None,"simulate_data":batch[0],"error":"REJECTED invalid expression","error_kind":"child_rejected","status":"REJECTED"}]
    monkeypatch.setattr(sim.ace,"simulate_multi_alpha",simulate_multi)
    out=sim.run_simulation(expressions=["rank(field_a)"],region="USA",delay=1,universes=["TOP3000"],neutralizations=["INDUSTRY"],
        decay=4,truncation=.08,test_period="P0Y0M0D",pasteurization="ON",unit_handling="VERIFY",nan_handling="OFF",
        max_trade="OFF",visualization=False,concurrency=1,limit_of_multi=2,max_turnover=.7,min_sharpe=1.58,min_fitness=1.0,
        max_corr=.7,tag="",winner_tag="",winner_color="GREEN",tag_winners_above=2,check_submission=False,get_pnl=False,get_stats=False,
        resource_profile="aggressive",progress=lambda **kw:None,should_cancel=lambda:False)
    assert calls==[1]
    assert out["simulated"]==0
    assert out["failure_summary"]["child_rejected"]==1


def test_simulation_explicit_configs_avoid_cartesian_context_expansion(monkeypatch):
    from app.simulation import service as sim
    _wire_sim(monkeypatch, sim)
    monkeypatch.setattr(sim, "_valid_universes", lambda instrument, region, delay, universes, progress=None: universes)
    submitted = []
    def simulate_multi(_session, batch, **kw):
        submitted.extend(batch)
        return [{"alpha_id": f"a{i}", "simulate_data": item} for i, item in enumerate(batch)]
    monkeypatch.setattr(sim.ace, "simulate_multi_alpha", simulate_multi)

    explicit = [
        {"expr": "rank(field_a)", "universe": "TOP3000", "neutralization": "INDUSTRY"},
        {"expr": "rank(field_b)", "universe": "TOP1000", "neutralization": "SECTOR"},
    ]
    out = sim.run_simulation(
        expressions=["rank(field_a)", "rank(field_b)"], region="USA", delay=1,
        universes=["TOP3000", "TOP1000"], neutralizations=["INDUSTRY", "SECTOR"],
        explicit_configs=explicit, decay=4, truncation=.08, test_period="P0Y0M0D",
        pasteurization="ON", unit_handling="VERIFY", nan_handling="OFF", max_trade="OFF",
        visualization=False, concurrency=2, limit_of_multi=10, max_turnover=.7,
        min_sharpe=1.58, min_fitness=1.0, max_corr=.7, tag="", winner_tag="",
        winner_color="GREEN", tag_winners_above=2, check_submission=False, get_pnl=False,
        get_stats=False, resource_profile="balanced", adaptive_orchestration=False,
        progress=lambda **kw: None, should_cancel=lambda: False)
    assert out["configs"] == 2
    assert len(submitted) == 2
    contexts = {(x["settings"]["universe"], x["settings"]["neutralization"]) for x in submitted}
    assert contexts == {("TOP3000", "INDUSTRY"), ("TOP1000", "SECTOR")}
