from app.simulation import service


def test_batch_queue_can_preserve_original_alpha_settings_and_two_year_test(monkeypatch):
    seen=[]
    def fake_run_simulation(**kw):
        seen.append(kw)
        return {"passed":1,"simulated":len(kw["expressions"])}
    monkeypatch.setattr(service,"run_simulation",fake_run_simulation)
    out=service.run_batch(
        batches=[{"label":"JPN original","expressions":["rank(close)"],"settings":{
            "instrument":"EQUITY","region":"JPN","delay":0,"universes":["TOP1600"],
            "neutralizations":["SUBINDUSTRY"],"decay":7,"truncation":0.04,"test_period":"P2Y0M0D"}}],
        region="USA",delay=1,universes=["TOP3000"],neutralizations=["INDUSTRY"],decay=4,truncation=.08,
        test_period="P0Y0M0D",concurrency=2,limit_of_multi=5,min_sharpe=None,min_fitness=None,
        tag="",winner_tag="",progress=lambda **_:None,should_cancel=lambda:False)
    assert out["batches"][0]["region"]=="JPN"
    assert seen[0]["region"]=="JPN"
    assert seen[0]["delay"]==0
    assert seen[0]["universes"]==["TOP1600"]
    assert seen[0]["neutralizations"]==["SUBINDUSTRY"]
    assert seen[0]["decay"]==7
    assert seen[0]["truncation"]==.04
    assert seen[0]["test_period"]=="P2Y0M0D"


def test_retired_universe_is_replaced_by_current_market_option(monkeypatch):
    logs=[]
    monkeypatch.setattr(service.engine,"valid_universes",lambda instrument,region,delay:["TOP3000","TOP1000"])
    out=service._valid_universes("EQUITY","USA",1,["ILLIQUID_MINVOL1M"],lambda **k:logs.append(k.get("log","")))
    assert out==["TOP3000"]
    assert any("ILLIQUID_MINVOL1M" in x for x in logs)


def test_valid_historic_universe_is_preserved(monkeypatch):
    monkeypatch.setattr(service.engine,"valid_universes",lambda instrument,region,delay:["TOP3000","TOP1000"])
    assert service._valid_universes("EQUITY","USA",1,["TOP1000"])==["TOP1000"]
