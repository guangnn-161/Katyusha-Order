"""P0 boundary tests. No real session, provider, database or network."""
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import requests

from app.modules import simulate as api
from app.simulation import receipts, service, staged


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    def denied(*a, **kw):
        pytest.fail("Cache Only attempted network or live authentication")
    monkeypatch.setattr(requests.Session, "send", denied)
    for name in ("require_session_window", "require_session", "valid_universes",
                 "valid_neutralizations", "get_options", "ui_session_status"):
        monkeypatch.setattr(api.engine, name, denied)
    monkeypatch.setattr(service.xrepo, "cached_trials", lambda lookups: {})
    monkeypatch.setattr(service.xrepo, "audit", lambda *a, **kw: None)
    monkeypatch.setattr(service, "get_policy", lambda: {"exact_cache": True})
    monkeypatch.setattr(api.engine, "cached_user_profile", lambda: {"user_id":"offline-user"})
    monkeypatch.setattr(api.jobs, "submit", lambda kind, fn, **kw: fn(lambda **kw: None, lambda: False))


def settings(**changes):
    return dict({"region":"TWN","delay":1,"instrument":"EQUITY","universes":["TOP500"],
                 "neutralizations":["INDUSTRY"],"decay":4,"truncation":.08,
                 "test_period":"P0Y0M0D"}, **changes)


@pytest.mark.parametrize("auto", [False, True])
def test_cache_only_hit_followed_by_missing_holdout(monkeypatch, auto):
    def lookup(expr, cfg):
        if cfg["test_period"].startswith("P3Y"):
            return None
        return dict(expr=expr, alpha_id="saved", alpha_owner="offline-user", sharpe=2, fitness=1.5, passed=True)
    monkeypatch.setattr(service.xrepo, "cached_trial", lookup)
    monkeypatch.setattr(staged, "config_priors", lambda *a: [
        dict(universe=u, neutralization="INDUSTRY", evidence=1) for u in ["TOP500","TOP100"]])
    req = api.StagedSimReq(**settings(), expressions=["rank(close)"], cache_policy="cache_only",
                           budget=3, follow_up_test_period="P3Y0M0D")
    result = (api.staged_run if auto else api.run)(req)["job_id"]
    assert result["fresh_calls"] == 0
    assert result["reused"] == (2 if auto else 1)
    assert result["follow_up"]["tested"] == 0
    assert result["follow_up"]["cache_misses"] == (2 if auto else 1)


def test_cache_only_queue_with_mixed_markets(monkeypatch):
    seen = []
    def lookup(expr, cfg):
        seen.append((cfg["region"], cfg["universe"], cfg["delay"]))
    monkeypatch.setattr(service.xrepo, "cached_trial", lookup)
    items = [dict(label="do not parse me",expressions=["rank(close)"], settings=s)
             for s in [settings(),settings(region="HKG",universes=["TOP800"],delay=0)]]
    result = api.batch(api.BatchReq(batches=items, cache_policy="cache_only"))["job_id"]
    assert seen == [("TWN","TOP500",1), ("HKG","TOP800",0)]
    assert all(row["cache_misses"] == 1 and row["fresh_calls"] == 0 for row in result["batches"])


def test_reject_whole_queue_if_any_scope_missing():
    legacy = [{"label":"HKG · 2 expr · #1","expressions":["rank(open)"]}]
    with pytest.raises(api.HTTPException) as error:
        api.batch(api.BatchReq(batches=legacy, cache_policy="cache_only"))
    assert error.value.status_code == 422
    assert "settings" not in legacy[0]


def test_cache_only_conflict_never_escalates(monkeypatch):
    monkeypatch.setattr(service.xrepo, "cached_trial", lambda *a: None)
    result=api.run(api.SimulationReq(**settings(),expressions=["rank(close)"],
                    force_refresh=True,cache_policy="cache_only"))["job_id"]
    assert (result["cache_misses"],result["fresh_calls"]) == (1,0)


def test_real_job_thread_cache_only_never_refreshes_session(monkeypatch):
    from app.core.jobs import JobManager
    import app.db.base as base
    worker = JobManager()
    monkeypatch.setattr(worker, "_db_ready", lambda: None)
    monkeypatch.setattr(worker, "_persist", lambda *a, **kw: None)
    monkeypatch.setattr(base, "SessionLocal", lambda: None)
    monkeypatch.setattr(api, "jobs", worker)
    calls = []
    monkeypatch.setattr(api.engine, "session_status", lambda: calls.append("refresh"))
    monkeypatch.setattr(service.xrepo, "cached_trial", lambda *a: None)
    jid = api.batch(api.BatchReq(batches=[dict(settings=settings(), expressions=["x"])],
                                 cache_policy="cache_only"))["job_id"]
    for _ in range(200):
        if worker._jobs[jid]["status"] != "running":
            break
        threading.Event().wait(.01)
    assert calls == []
    assert worker._jobs[jid]["result"]["batches"][0]["cache_misses"] == 1


def test_staged_cache_miss(monkeypatch):
    monkeypatch.setattr(staged, "config_priors", lambda *a: [
        dict(universe="TOP500", neutralization="INDUSTRY", evidence=1)])
    monkeypatch.setattr(service.xrepo, "cached_trial", lambda *a: None)
    result = api.staged_run(api.StagedSimReq(**settings(), expressions=["rank(close)"],
                            cache_policy="cache_only"))["job_id"]
    assert result["cache_misses"] == 1 and result["fresh_calls"] == 0


def test_queue_dedup_and_pinned_cache(monkeypatch):
    calls = []
    monkeypatch.setattr(service.xrepo, "cached_trial", lambda e, cfg: calls.append(cfg))
    items = [dict(settings=settings(cache_policy="cache_only"), expressions=[e])
             for e in ("rank(close)", " rank( close ) ", "rank(open)")]
    result = api.batch(api.BatchReq(batches=items, cache_policy="fresh"))["job_id"]
    assert len(calls) == 2 and result["batches"][1]["duplicates"] == 1


def test_scope_mismatch_prevents_all_dispatch(monkeypatch):
    monkeypatch.setattr(api.engine, "require_session_window", lambda *a: None)
    monkeypatch.setattr(api.engine, "get_options", lambda: {"records":[settings()]})
    items = [dict(settings=settings(universes=[u]), expressions=["rank(close)"])
             for u in ("TOP500", "TOP3000")]
    with pytest.raises(api.HTTPException) as error:
        api.batch(api.BatchReq(batches=items, region="USA"))
    assert error.value.status_code == 422


def test_same_job_after_repeated_click_and_cold_lookup(monkeypatch):
    monkeypatch.setattr(api.engine, "require_session_window", lambda *a: None)
    monkeypatch.setattr(api.engine, "get_options", lambda: {"records":[settings()]})
    calls = []
    def queue(kind, task, **kw):
        calls.append(kw["job_id"])
        return kw["job_id"]
    monkeypatch.setattr(api.jobs, "submit", queue)
    item = dict(item_id="id1", settings=settings(), expressions=["rank(close)"])
    request = api.BatchReq(batches=[item], request_id="rq")
    with ThreadPoolExecutor(max_workers=5) as pool:
        jobs = list(pool.map(lambda _: api.batch(request)["job_id"], range(10)))
    assert len(calls) == 1 and set(jobs) == set(calls)
    assert api.batch(request.model_copy(update={"request_id":"another"}))["job_id"] == calls[0]
    with pytest.raises(api.HTTPException) as conflict:
        api.batch(api.BatchReq(batches=[dict(item, expressions=["changed"])],request_id="rq"))
    assert conflict.value.status_code == 409
    assert len(calls) == 1


OWNER = "offline-user"


def response(http_code=200, **data):
    return SimpleNamespace(status_code=http_code, headers={"Location": "/simulations/parent?token=secret"},
                           json=lambda: data)


def dispatch(job, count, session):
    batch = [service.ace.generate_alpha(f"rank(x{i})", region="TWN", universe="TOP500")
             for i in range(count)]
    return service.ace.simulate_multi_alpha(session, batch,
        dispatch=receipts.Dispatch(receipts.Run(OWNER, job)))


def test_rejected_parent_keeps_seven_successes_and_one_child_rejection(monkeypatch):
    sent = []
    def post(s, url, batch):
        assert receipts.history(OWNER, "job")[0]["status"] == "SENDING"
        sent.append(len(batch))
        return response(201)
    monkeypatch.setattr(receipts, "_post_once", post)
    def get(url, **kw):
        saved = receipts.history(OWNER, "job")[0]
        assert saved["parent"] == "parent"
        if url.endswith("/parent"):
            return response(**{"status": "ERROR", "message":"bad member",
                               "children":[f"c{i}" for i in range(8)]})
        assert saved["children"][7]["simulation"] == "c7"
        if url.endswith("/c3"):
            return response(**{"status":"ERROR", "message":"unknown field"})
        return response(**{"status":"COMPLETE","alpha":"a"+url[-1]})
    rows = dispatch("job", 8, SimpleNamespace(get=get))
    assert sent == [8]
    assert sum(bool(r["alpha_id"]) for r in rows) == 7
    saved = api.receipt_history("job")["batches"][0]
    assert saved["status"] == "ERROR" and saved["detail"] == "bad member"
    assert saved["children"][3]["detail"] == "unknown field"
    assert saved["children"][6]["alpha"] == "a6"
    assert not any(c["unresolved"] for c in saved["children"])
    assert "secret" not in str(saved) and receipts.history("other", "job") == []
    assert dispatch("job", 1, None)[0]["error_kind"] == "duplicate_blocked"
    assert sent == [8]


@pytest.mark.parametrize("reason", ["timeout", "partial", "no_location", "network_after_accept"])
def test_unknown_outcome_blocks_regrouped_repost(monkeypatch, reason):
    sent = []
    def post(*a):
        sent.append(1)
        if reason == "timeout":
            raise requests.Timeout()
        result = response(201)
        if reason == "no_location":
            result.headers.clear()
        return result
    monkeypatch.setattr(receipts, "_post_once", post)
    def get(url, **kw):
        if reason == "network_after_accept":
            raise RuntimeError("lost after POST")
        return response(**{"status":"COMPLETE", "children":["partialA"]})
    rows = dispatch("job", 2, SimpleNamespace(get=get))
    assert all(row["error_kind"] == "reconcile_required" for row in rows)
    saved = receipts.history(OWNER, "job")[0]
    if reason == "partial":
        assert saved["observed"] == ["partialA"]
        assert not any(x["simulation"] for x in saved["children"])
    if reason == "network_after_accept":
        assert saved["parent"] == "parent"
    assert dispatch("other-job", 1, None)[0]["error_kind"] == "duplicate_blocked"
    assert sent == [1]


def test_post_transport_has_no_redirect_or_retry(monkeypatch):
    def send(transport, prepared, **kwargs):
        assert not kwargs["allow_redirects"]
        assert transport.get_adapter(prepared.url).max_retries.total == 0
        assert prepared.method == "POST"
        return response(201)
    monkeypatch.setattr(requests.Session, "send", send)
    assert receipts._post_once(requests.Session(), "https://offline.invalid/simulations", {}).status_code == 201


def test_cache_isolation_and_budget(monkeypatch):
    monkeypatch.setattr(service.xrepo, "cached_trial", lambda *a:
                        dict(alpha_owner="different", alpha_id="wrong", passed=True))
    req = api.SimulationReq(**settings(), expressions=["rank(close)"], cache_policy="cache_only")
    estimate = api.estimate(req)
    assert estimate["reusable"] == estimate["max_new_simulations"] == estimate["batches"] == 0
    result = api.run(req)["job_id"]
    assert result["cache_misses"] == 1 and result["results"] == []


def test_batch_live_path_fake_transport_keeps_item_receipts_and_scope(monkeypatch):
    from app.core.config import get_settings
    from tests.test_research_os_p8 import _wire_sim
    generate = service.ace.generate_alpha
    _wire_sim(monkeypatch, service)
    monkeypatch.setattr(service.ace, "generate_alpha", generate)
    monkeypatch.setattr(get_settings(), "memetic_enabled", False)
    monkeypatch.setattr(get_settings(), "campaign_live_enabled", False)
    monkeypatch.setattr(service, "_credit_usage", lambda *a: None)
    monkeypatch.setattr(api.engine, "require_session_window", lambda *a: None)
    monkeypatch.setattr(api.engine, "result_owner", lambda session: OWNER)
    a, b = settings(), settings(region="HKG", delay=0, universes=["TOP800"], decay=9,
                                 neutralizations=["SECTOR"], test_period="P2Y0M0D")
    monkeypatch.setattr(api.engine, "get_options", lambda: {"records":[a,b]})
    sent = []
    def post(s, url, body):
        sent.append(body["settings"])
        resp = response(201)
        resp.headers["Location"] = "/simulations/child" + str(len(sent))
        return resp
    def get(url, **kw):
        return response(status="COMPLETE", alpha="alpha"+url[-1])
    monkeypatch.setattr(api.engine, "require_session", lambda: SimpleNamespace(get=get))
    monkeypatch.setattr(receipts, "_post_once", post)
    accepted = []
    def execute(kind, fn, **kw):
        accepted.append(fn(lambda **k: None, lambda: False))
        return kw["job_id"]
    monkeypatch.setattr(api.jobs, "submit", execute)
    req = api.BatchReq(request_id="order", batches=[
        dict(item_id=str(i), settings=s, expressions=["rank(close)"]) for i,s in enumerate([a,b,a])])
    jid = api.batch(req)["job_id"]
    assert api.batch(req)["job_id"] == jid and len(accepted) == 1
    assert [r["simulated"] for r in accepted[0]["batches"]] == [1,1,0], accepted
    assert [(s["region"], s["universe"], s["delay"], s["neutralization"], s["decay"], s["testPeriod"])
            for s in sent] == [("TWN","TOP500",1,"INDUSTRY",4,"P0Y0M0D"),("HKG","TOP800",0,"SECTOR",9,"P2Y0M0D")]
    history = api.receipt_history(jid)["batches"]
    assert [(r["item"], r["parent"], r["children"][0]["alpha"]) for r in history] == [
        ("0","child1","alpha1"), ("1","child2","alpha2")]
    assert history[1]["children"][0]["request"]["settings"] == sent[1]


def test_cache_only_guard_on_live_tools():
    for call in (api.transfer_run, api.transfer_estimate, api.sweep, api.walkforward):
        with pytest.raises(api.HTTPException) as error:
            call(SimpleNamespace(cache_policy="cache_only"))
        assert error.value.status_code == 422


def test_no_new_post_if_primary_already_uses_followup_period(monkeypatch):
    monkeypatch.setattr(service.xrepo, "cached_trial", lambda *a:
                        dict(alpha_owner=OWNER, alpha_id="abc", expr="rank(close)", passed=True))
    req = api.SimulationReq(**settings(test_period="P3Y"), expressions=["rank(close)"],
                            cache_policy="cache_only", follow_up_test_period="P3Y0M0D")
    result = api.run(req)["job_id"]
    assert result["follow_up"]["skipped"] == "same_period"


def test_http_gate_cache_only_does_not_start_background_refresh(monkeypatch):
    from app.main import app
    from fastapi.testclient import TestClient
    probes = []
    def local_status(*, allow_refresh=True):
        probes.append(allow_refresh)
        return {"ok": True}
    monkeypatch.setattr(api.engine, "ui_session_status", local_status)
    monkeypatch.setattr(service.xrepo, "cached_trial", lambda *a: None)
    client = TestClient(app)
    resp = client.post("/api/simulate/run", json={**settings(), "expressions":["rank(close)"],
                                                  "cache_policy":"cache_only"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["job_id"]["cache_misses"] == 1
    assert probes == [False]


def test_single_submit_error_sanitized_and_not_repeated(monkeypatch):
    sent = []
    def submit(*args):
        sent.append(1)
        return response(429, message="token=hidden")
    monkeypatch.setattr(receipts, "_post_once", submit)
    assert dispatch("first",1,None)[0]["error_kind"] == "reconcile_required"
    assert dispatch("again",1,None)[0]["error_kind"] == "duplicate_blocked"
    history = str(receipts.history(OWNER, "first"))
    assert len(sent) == 1 and "429" in history and "hidden" not in history


def test_duplicate_dispatch_race_has_one_winner(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    sent = []
    def submit(*args):
        sent.append(1)
        entered.set()
        assert release.wait(5)
        return response(201)
    monkeypatch.setattr(receipts,"_post_once",submit)
    with ThreadPoolExecutor(max_workers=2) as pool:
        session = SimpleNamespace(get=lambda *a, **kw: response(status="COMPLETE",alpha="alpha1"))
        first = pool.submit(dispatch,"job1",1,session)
        assert entered.wait(5)
        try:
            assert dispatch("job2",1,session)[0]["error_kind"] == "duplicate_blocked"
        finally:
            release.set()
        assert first.result()[0]["alpha_id"] == "alpha1"
    assert sent == [1]


def test_incomplete_market_rejected_before_session_check():
    with pytest.raises(api.HTTPException) as exc:
        api.run(api.SimulationReq(region="TWN", expressions=["rank(close)"]))
    assert exc.value.status_code == 422
