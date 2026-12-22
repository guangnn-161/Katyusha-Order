import json
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.db import models as M
from app.generation import service as gen
from app.experiment_core import repository as repo
from app.experiment_core.algorithms import (
    MapElites, ThompsonBandit, TPEOptimizer, EnsembleSurrogate,
    nsga2_select, nsga3_select, age_layered, island_migrate,
    monte_carlo_tree_search,
)
from app.update import signing


def sessions(tmp_path, name="intel.db"):
    engine=create_engine(f"sqlite:///{tmp_path / name}", poolclass=NullPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def test_typed_template_ir_detects_vector_and_signal_slots():
    ir=gen.template_slot_ir("subtract(vec_avg({field}), ts_mean({field2}, 20))")
    assert ir["valid"]
    slots={x["name"]:x for x in ir["slots"]}
    assert slots["field"]["required_types"] == ["VECTOR"]
    assert "MATRIX_OR_SCALAR" in slots["field2"]["required_types"]
    assert "vec_avg" in ir["operators"] and "ts_mean" in ir["operators"]


def test_prompt_revision_intelligence_joins_proposal_trial_and_evidence(monkeypatch,tmp_path):
    Session=sessions(tmp_path)
    monkeypatch.setattr(gen,"SessionLocal",Session)
    with Session() as db:
        p=M.Prompt(name="P",scope="generate",body="x");db.add(p);db.flush()
        r=M.PromptRevision(prompt_id=p.id,revision=1,body="x");db.add(r);db.flush()
        c=M.Candidate(fingerprint="c1",canonical_expression="rank(field_a)",expression="rank(field_a)");db.add(c)
        db.add(M.ProposalEvent(candidate_fingerprint="c1",strategy="llm",prompt_revision_id=r.id,provider="p",model="m",accepted=True))
        db.add(M.Trial(fingerprint="t1",candidate_fingerprint="c1",configuration_fingerprint="cfg",status="done",result_json=json.dumps({"passed":True,"fitness":1.2})))
        for kind in ("baseline","settings_sensitivity","temporal_holdout"):
            db.add(M.Evidence(subject_fingerprint="c1",kind=kind,status="available",context_fingerprint=kind,value_json="{}"))
        db.commit(); pid=p.id
    out=gen.prompt_intelligence(pid)
    row=out["revisions"][0]
    assert row["proposals"]==1 and row["accepted"]==1 and row["trialed"]==1 and row["passed"]==1
    assert row["robust_survivors"]==1
    assert row["providers"]=={"p:m":1}
    assert 0 < row["trial_pass_posterior"]["mean"] < 1


def test_template_revision_intelligence_requires_exact_attribution(monkeypatch,tmp_path):
    Session=sessions(tmp_path)
    monkeypatch.setattr(gen,"SessionLocal",Session)
    with Session() as db:
        a=M.TemplateAsset(name="T",template_text="rank({field})");db.add(a);db.flush()
        rv=M.TemplateRevision(asset_id=a.id,revision=1,template_text="rank({field})");db.add(rv);db.flush()
        db.add(M.Candidate(fingerprint="c1",canonical_expression="rank(field_a)",expression="rank(field_a)"))
        db.add(M.ProposalEvent(candidate_fingerprint="c1",strategy="template",accepted=True,payload_json=json.dumps({"template_asset_id":a.id,"template_revision":1})))
        db.add(M.Trial(fingerprint="t1",candidate_fingerprint="c1",configuration_fingerprint="cfg",status="done",result_json=json.dumps({"passed":False,"fitness":0.2})))
        # historical template proposal with no exact provenance must not be guessed into this asset
        db.add(M.ProposalEvent(candidate_fingerprint="c2",strategy="template",accepted=True,payload_json="{}"))
        db.commit(); aid=a.id
    out=gen.template_intelligence(aid)
    assert out["revisions"][0]["proposals"]==1
    assert out["revisions"][0]["trialed"]==1
    assert out["revisions"][0]["passed"]==0


def test_optimizers_are_deterministic_and_preserve_diversity():
    pop=[{"id":str(i),"fitness":float(i%5),"drawdown":float(9-i),"age":i%7} for i in range(10)]
    a=nsga2_select(pop,5,[("fitness",True),("drawdown",False)])
    b=nsga2_select(pop,5,[("fitness",True),("drawdown",False)])
    assert [x["id"] for x in a]==[x["id"] for x in b]
    assert len(nsga3_select(pop,5,[("fitness",True),("drawdown",False)]))==5
    assert len(age_layered(pop,5))==5
    islands=island_migrate([pop[:5],pop[5:]],migrants=1)
    assert [len(x) for x in islands]==[5,5]
    q=MapElites((4,4)); assert q.add({"id":"a"},[.1,.1],1.0); assert not q.add({"id":"b"},[.1,.1],.5)
    tpe=TPEOptimizer({"w":[5,10,20]},seed=7)
    for i in range(12):
        p=tpe.suggest(); tpe.observe(p,2.0 if p["w"]==10 else 0.0)
    assert tpe.suggest()["w"] in {5,10,20}
    s=EnsembleSurrogate(seed=3).fit([[0],[1],[2]],[0,1,2]);m,u=s.predict([1.5]); assert m==m and u>=0
    band=ThompsonBandit(["a","b"],seed=4); band.update("a",1); assert band.snapshot()["a"]["pulls"]==1
    best=monte_carlo_tree_search(0,lambda x:[x+1] if x<4 else [],lambda x:float(x),iterations=20)
    assert best>=1


def test_evaluation_lease_coalesces_and_expires(monkeypatch,tmp_path):
    Session=sessions(tmp_path)
    monkeypatch.setattr(repo,"SessionLocal",Session)
    assert repo.acquire_lease("trial","job-a",ttl_seconds=60)
    assert not repo.acquire_lease("trial","job-b",ttl_seconds=60)
    assert repo.acquire_lease("trial","job-a",ttl_seconds=60)
    repo.release_lease("trial","job-a")
    assert repo.acquire_lease("trial","job-b",ttl_seconds=60)


def test_release_tree_rejects_runtime_state(tmp_path):
    root=tmp_path/"release";root.mkdir();(root/"backend").mkdir();(root/"backend"/"app.py").write_text("ok")
    assert signing.validate_release_tree(root)==(True,"ok")
    (root/"data").mkdir();(root/"data"/"user.db").write_text("secret")
    ok,msg=signing.validate_release_tree(root)
    assert not ok and "forbidden runtime directory" in msg


def test_structural_family_is_ast_based_and_abstracts_fields_and_windows():
    from app.experiment_core.identity import structural_family_fingerprint, structural_family_signature
    a="group_neutralize(ts_rank(field_a, 20), subindustry)"
    b="group_neutralize(ts_rank(field_b, 60), subindustry)"
    c="group_neutralize(ts_mean(field_b, 60), subindustry)"
    assert structural_family_fingerprint(a)==structural_family_fingerprint(b)
    assert structural_family_fingerprint(a)!=structural_family_fingerprint(c)
    assert "F1" in structural_family_signature(a) and "<N>" in structural_family_signature(a)


def test_simulation_cache_reuse_is_explicit_not_counted_as_fresh(monkeypatch):
    from app.simulation import service as sim

    monkeypatch.setattr(sim, "_valid_neuts", lambda instrument, region, neuts, progress=None: neuts)
    monkeypatch.setattr(sim.xrepo, "cached_trial", lambda expression, configuration: {
        "alpha_id":"cached-alpha","expr":expression,"fitness":1.2,"sharpe":1.7,"passed":True,
    })
    monkeypatch.setattr(sim.xrepo, "audit", lambda *a, **k: None)
    monkeypatch.setattr(sim, "get_policy", lambda: {"exact_cache": True})
    monkeypatch.setattr(sim.engine, "require_session", lambda: (_ for _ in ()).throw(AssertionError("cache-only run must not require BRAIN")))

    out=sim.run_simulation(
        expressions=["rank(field_a)"],region="USA",delay=1,universes=["TOP3000"],neutralizations=["INDUSTRY"],
        decay=4,truncation=.08,test_period="P0Y0M0D",pasteurization="ON",unit_handling="VERIFY",nan_handling="OFF",
        max_trade="OFF",visualization=False,concurrency=1,limit_of_multi=2,max_turnover=.7,min_sharpe=1.58,min_fitness=1.0,
        max_corr=.7,tag="",winner_tag="",winner_color="GREEN",tag_winners_above=2,check_submission=False,get_pnl=False,
        get_stats=False,progress=lambda **kw: None,should_cancel=lambda:False,reuse_cache=True,
    )
    assert out["simulated"] == 0
    assert out["fresh_simulated"] == 0
    assert out["reused"] == 1
    assert out["completed_results"] == 1
    assert out["results"][0]["alpha_id"] == "cached-alpha"


def test_run_simulation_defaults_to_fresh_brain_work(monkeypatch):
    import pandas as pd
    from app.simulation import service as sim

    calls={"simulate":0,"cached":0,"payload":None}
    monkeypatch.setattr(sim, "_valid_neuts", lambda instrument, region, neuts, progress=None: neuts)
    monkeypatch.setattr(sim, "get_policy", lambda: {"exact_cache": True})
    def cached(*a,**k): calls["cached"]+=1; return {"alpha_id":"old"}
    monkeypatch.setattr(sim.xrepo,"cached_trial",cached)
    monkeypatch.setattr(sim.xrepo,"acquire_lease",lambda *a,**k:True)
    monkeypatch.setattr(sim.xrepo,"release_lease",lambda *a,**k:None)
    monkeypatch.setattr(sim.xrepo,"record_trial",lambda *a,**k:"trial-1")
    monkeypatch.setattr(sim.engine,"require_session",lambda:object())
    monkeypatch.setattr(sim.engine,"current_trace_id",lambda:"0123456789abcdef")
    monkeypatch.setattr(sim.ace,"generate_alpha",lambda expr,**kw:{"type":"REGULAR","settings":{
        "instrumentType":"EQUITY","region":kw["region"],"universe":kw["universe"],"delay":kw["delay"],
        "decay":kw["decay"],"neutralization":kw["neutralization"],"truncation":kw["truncation"]},
        "regular":expr})
    def simulate_multi(session,batch,**kw):
        calls["simulate"]+=1; calls["payload"]=batch
        return [{"alpha_id":"fresh-alpha","simulate_data":batch[0]}]
    monkeypatch.setattr(sim.ace,"simulate_multi_alpha",simulate_multi)
    monkeypatch.setattr("app.simulation.evidence.fetch_evidence",lambda *a,**k:{
        "alpha_id":"fresh-alpha","simulate_data":a[2],
        "is_stats":pd.DataFrame([{"sharpe":1.7,"fitness":0.0,"turnover":0.1,"returns":0.01}]),
        "is_tests":pd.DataFrame(),
    })
    monkeypatch.setattr(sim.ace,"_delete_duplicates_from_result",lambda rows:rows)
    monkeypatch.setattr(sim.ace,"set_alpha_properties",lambda *a,**k:None)
    class FakeDb:
        def __enter__(self): return self
        def __exit__(self,*a): return False
        def add(self,*a,**k): pass
        def commit(self): pass
    monkeypatch.setattr(sim,"SessionLocal",lambda:FakeDb())

    phases=[]
    out=sim.run_simulation(
        expressions=["rank(field_a)"],region="USA",delay=1,universes=["TOP3000"],neutralizations=["INDUSTRY"],
        decay=4,truncation=.08,test_period="P0Y0M0D",pasteurization="ON",unit_handling="VERIFY",nan_handling="OFF",
        max_trade="OFF",visualization=False,concurrency=1,limit_of_multi=2,max_turnover=.7,min_sharpe=1.58,min_fitness=1.0,
        max_corr=.7,tag="",winner_tag="",winner_color="GREEN",tag_winners_above=2,check_submission=False,get_pnl=False,
        get_stats=False,progress=lambda **kw: phases.append(kw.get("phase")),should_cancel=lambda:False,
    )
    assert calls["cached"] == 0, "fresh default must not replay the exact cache"
    assert calls["simulate"] == 1
    assert out["simulated"] == 1 and out["fresh_simulated"] == 1 and out["reused"] == 0
    assert all("_ace_trial_config" not in item for item in calls["payload"])
    assert "brain_submit" in phases and "fetching_stats" in phases


def test_brain_multisimulation_poll_has_wall_clock_deadline(monkeypatch):
    import ace_lib as ace
    class Submit:
        status_code=201
        headers={"Location":"https://brain.example/simulations/123"}
        text=""
    class Session:
        def get(self,*a,**k):
            raise AssertionError("deadline should fire before another network poll")
    ticks=iter([0.0,61.0])
    monkeypatch.setattr(ace.time,"monotonic",lambda:next(ticks))
    out=ace.multisimulation_progress(Session(),Submit(),max_wait_seconds=60)
    assert not out["completed"]
    assert "timed out" in out["errors"][0]["message"]


def test_legacy_simulation_lease_is_reclaimed_without_waiting(monkeypatch,tmp_path):
    Session=sessions(tmp_path,"lease-recovery.db")
    monkeypatch.setattr(repo,"SessionLocal",Session)
    now=__import__('time').time()
    with Session() as db:
        db.add(M.EvaluationLease(fingerprint="fp",owner_job_id="sim_deadbeef",acquired_at=now,expires_at=now+900));db.commit()
    assert repo.acquire_lease("fp","0123456789abcdef",ttl_seconds=900)


def test_parallel_simulation_progress_is_aggregate_and_monotonic(monkeypatch):
    """Concurrent batches may report out of numerical order, but global progress must not."""
    import time
    import pandas as pd
    from app.simulation import service as sim

    monkeypatch.setattr(sim, "_valid_neuts", lambda instrument, region, neuts, progress=None: neuts)
    monkeypatch.setattr(sim, "get_policy", lambda: {"exact_cache": True})
    monkeypatch.setattr(sim.xrepo, "acquire_lease", lambda *a, **k: True)
    monkeypatch.setattr(sim.xrepo, "release_lease", lambda *a, **k: None)
    monkeypatch.setattr(sim.xrepo, "record_trial", lambda *a, **k: "trial")
    monkeypatch.setattr(sim.engine, "require_session", lambda: object())
    monkeypatch.setattr(sim.engine, "current_trace_id", lambda: "trace-progress")
    monkeypatch.setattr(sim.ace, "generate_alpha", lambda expr, **kw: {
        "type":"REGULAR","settings":{
            "instrumentType":"EQUITY","region":kw["region"],"universe":kw["universe"],"delay":kw["delay"],
            "decay":kw["decay"],"neutralization":kw["neutralization"],"truncation":kw["truncation"]},
        "regular":expr,
    })

    counter={"n":0}
    def simulate_multi(session, batch, progress=None, **kw):
        counter["n"] += 1
        n=counter["n"]
        progress(phase="brain_submit", message=f"submit batch {n}")
        # The first worker looks much older than the second one. This used to make the
        # single status line jump from a high batch number/time back to a low one.
        progress(phase="brain_poll", brain_status="WORKING", elapsed_seconds=120 if n==1 else 5,
                 child_count=0, message="working")
        if n==1:
            time.sleep(.03)
        return [{"alpha_id":f"a-{n}-{i}","simulate_data":item} for i,item in enumerate(batch)]
    monkeypatch.setattr(sim.ace, "simulate_multi_alpha", simulate_multi)
    monkeypatch.setattr("app.simulation.evidence.fetch_evidence", lambda _s, aid, data, **k: {
        "alpha_id":aid,"simulate_data":data,
        "is_stats":pd.DataFrame([{"sharpe":1.7,"fitness":1.2,"turnover":.1,"returns":.01}]),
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

    events=[]
    out=sim.run_simulation(
        expressions=["rank(field_a)","rank(field_b)","rank(field_c)","rank(field_d)"],
        region="USA",delay=1,universes=["TOP3000"],neutralizations=["INDUSTRY"],decay=4,truncation=.08,
        test_period="P0Y0M0D",pasteurization="ON",unit_handling="VERIFY",nan_handling="OFF",max_trade="OFF",
        visualization=False,concurrency=2,limit_of_multi=2,max_turnover=.7,min_sharpe=1.58,min_fitness=1.0,max_corr=.7,
        tag="",winner_tag="",winner_color="GREEN",tag_winners_above=2,check_submission=False,get_pnl=False,get_stats=False,
        progress=lambda **kw: events.append(dict(kw)),should_cancel=lambda:False,
    )
    assert out["fresh_simulated"] == 4
    aggregate=[e for e in events if e.get("batch_total")]
    assert aggregate
    assert all("batch 1/" not in str(e.get("message", "")).lower() for e in aggregate)
    completes=[int(e.get("batch_complete") or 0) for e in aggregate]
    assert completes == sorted(completes), "aggregate completed-batch progress must never move backward"
    assert max(completes) == 2
    assert any(int(e.get("longest_active_seconds") or 0) == 120 for e in aggregate)
    assert any(int(e.get("inflight_configs") or 0) > 0 for e in aggregate)
    assert any("simulations in flight" in str(e.get("message", "")) for e in aggregate)
    assert any("completed results" in str(e.get("message", "")) for e in aggregate)


def test_mcts_is_cycle_safe_for_inverse_neighbor_graph():
    # 0 <-> 1 is the minimal mutation cycle that could previously keep selection walking forever.
    best = monte_carlo_tree_search(0, lambda x: [1-x], lambda x: float(x), iterations=100, max_depth=4)
    assert best == 1


def test_multisim_working_without_retry_after_keeps_polling(monkeypatch):
    import ace_lib as ace
    class Resp:
        def __init__(self,payload,status=200,headers=None,text=""):
            self._payload=payload; self.status_code=status; self.headers=headers or {}; self.text=text
        def json(self): return self._payload
    class Submit(Resp):
        def __init__(self): super().__init__({},201,{"Location":"https://brain.example/progress"})
    calls={"progress":0}
    class Session:
        def get(self,url,**kwargs):
            if url.endswith("/progress"):
                calls["progress"]+=1
                if calls["progress"]==1:return Resp({"status":"WORKING","children":[]})
                return Resp({"status":"COMPLETE","children":["child-1"]})
            if url.endswith("/simulations/child-1"):return Resp({"id":"child-1","status":"DONE","alpha":"alpha-1"})
            if url.endswith("/alphas/alpha-1"):return Resp({"id":"alpha-1","type":"REGULAR","settings":{},"regular":{"code":"rank(field_a)"}})
            raise AssertionError(url)
    monkeypatch.setattr(ace,"_ace_interruptible_sleep",lambda *a,**k:True)
    out=ace.multisimulation_progress(Session(),Submit(),max_wait_seconds=60)
    assert out["completed"]
    assert calls["progress"]==2, "WORKING without Retry-After must not be treated as complete"
    assert out["result"][0]["id"]=="alpha-1"


def test_multisim_child_waits_for_alpha_instead_of_failing_first_poll(monkeypatch):
    import ace_lib as ace
    class Resp:
        def __init__(self,payload,status=200,headers=None,text=""):
            self._payload=payload; self.status_code=status; self.headers=headers or {}; self.text=text
        def json(self): return self._payload
    class Submit(Resp):
        def __init__(self): super().__init__({},201,{"Location":"https://brain.example/progress"})
    child_calls={"n":0}
    class Session:
        def get(self,url,**kwargs):
            if url.endswith("/progress"):return Resp({"status":"COMPLETE","children":["child-1"]})
            if url.endswith("/simulations/child-1"):
                child_calls["n"]+=1
                if child_calls["n"]==1:return Resp({"id":"child-1","status":"WORKING"})
                return Resp({"id":"child-1","status":"DONE","alpha":"alpha-1"})
            if url.endswith("/alphas/alpha-1"):return Resp({"id":"alpha-1","type":"REGULAR","settings":{},"regular":{"code":"rank(field_a)"}})
            raise AssertionError(url)
    monkeypatch.setattr(ace,"_ace_interruptible_sleep",lambda *a,**k:True)
    out=ace.multisimulation_progress(Session(),Submit(),max_wait_seconds=60)
    assert out["completed"]
    assert child_calls["n"]==2
    assert not out["errors"]


def test_failed_multisim_batch_returns_one_classified_error_per_config(monkeypatch):
    import ace_lib as ace
    payloads=[{"regular":{"code":f"rank(field_{i})"}} for i in range(4)]
    monkeypatch.setattr(ace,"check_session_and_relogin",lambda s:s)
    class Submit:
        status_code=201;headers={"Location":"x"};text=""
    monkeypatch.setattr(ace,"start_simulation",lambda *a,**k:Submit())
    monkeypatch.setattr(ace,"multisimulation_progress",lambda *a,**k:{"completed":False,"result":{},"errors":[{"kind":"brain_batch_rejected","message":"capacity rejected"}]})
    out=ace.simulate_multi_alpha(object(),payloads)
    assert len(out)==4
    assert all(x["error_kind"]=="brain_batch_rejected" for x in out)
    assert all(x["simulate_data"] is payloads[i] for i,x in enumerate(out))
