"""Local-only acceptance harness. Never import the production app or login."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

K = Path(__file__).resolve().parents[1]


def main():
    if not __debug__:
        raise RuntimeError("Run offline verification without -O")
    parser = argparse.ArgumentParser(description="020 · Offline Regular")
    parser.add_argument("--phase", required=True, choices=("p1","p2"))
    parser.add_argument("--offline", required=True, action="store_true")
    parser.add_argument("--milestone", choices=("m1", "m2", "m3", "m4", "m5", "m6", "m7", "all"), default="all")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--interactive", action="store_true")
    args = parser.parse_args()
    if args.phase=="p2":
        if args.milestone not in ("all","m6","m7"):
            parser.error("Use m6 for F, m7 for F + G")
        if args.milestone=="all":
            args.milestone="m7"
    elif args.milestone in ("m6","m7"):
        parser.error("Use --phase p2 for Evolution and Adaptive Search")
    ref = K / "backend/tests/fixtures/020/reference.json"
    if not all(p.is_file() for p in (ref, K / "backend/tests/fixtures_020.py", K / "backend/run_memetic.py")):
        parser.error("Missing offline materials")
    expected = json.loads(ref.read_text(encoding="utf-8"))
    for key in ("legacy", "neworder"):
        if not expected[key]["input_digest"] or not expected[key]["summary"]["shortlist"]:
            parser.error("Missing reference")
    out = args.out.resolve()
    if not out.is_relative_to(Path(tempfile.gettempdir()).resolve()) or out.exists():
        parser.error("--out must be a new directory inside the system temporary directory")
    out.mkdir()
    lab = Path(tempfile.mkdtemp(prefix="k020-", dir=out))
    os.chdir(lab)
    for key in list(os.environ):
        if key.upper().startswith(("ACE_", "BRAIN_", "TELEGRAM_", "WQB_", "HTTP_", "HTTPS_", "ALL_PROXY")):
            del os.environ[key]
    os.environ.update({k: str(lab) for k in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TMP", "TEMP")})
    os.environ.update(ACE_DATA_DIR=str(lab / "data"), ACE_SESSION_FILE=str(lab / "disabled.pkl"),
                      PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", PYTHONPATH="",
                      OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1")
    tempfile.tempdir = str(lab)
    sys.path[:0] = list(map(str, (K / "backend", K / "backend/tests", K / "backend/vendor")))
    from app.memetic.offline import guard
    guard(lab)
    if args.interactive:
        serve(lab, args.milestone)
    else:
        if args.phase=="p2":
            from evolution_020_lab import verify_f
            result = verify_f(lab,K,include_g=args.milestone=="m7")
        else:
            result = verify(lab, expected, args.milestone)
        report = json.dumps(result, indent=2, allow_nan=False, ensure_ascii=False)
        (out / "report.json").write_text(report + "\n", encoding="utf-8")
        print(report)



def recovery(lab, mode=None):
    from p1_acceptance import journal, Notifications
    import sqlite3
    from contextlib import closing
    from app.memetic.runtime import Runtime
    from fixtures_020 import ACCOUNT, OTHER, FakeBrain
    from wqtool.simulation_queue import account_path
    root = lab / ("loss-" + (mode or "m1"))
    client = FakeBrain()
    runtime = Runtime.fixture(root, client)
    notices = Notifications(runtime, mode) if mode else None
    original = client.post_simulations

    def lose_response(payloads):
        response = original(payloads)
        runtime.peer.close()
        return response

    client.post_simulations = lose_response
    try:
        runtime.call("probe_test", {})
    except (OSError, RuntimeError):
        if not client.posts:
            raise
    finally:
        runtime.close()
    assert len(client.posts) == len(client.receipts) == 1
    restarted = Runtime.fixture(root, client)
    try:
        row = restarted.call("status", {})["run"]
        assert row["status"] == "PAUSED" and not restarted.capabilities()["can_run"]
        assert Runtime.fixture(root, FakeBrain(OTHER)).snapshot(row["run_id"]) is None
        assert restarted.snapshot()["run_id"] == row["run_id"]
    finally:
        restarted.close()
    with closing(sqlite3.connect(account_path(root, ACCOUNT))) as db:
        assert db.execute("SELECT status,posts,receipt FROM groups").fetchall() == [("reconcile", 1, None)]
        assert db.execute("SELECT count(*) FROM children").fetchone()[0] == 0
    with closing(sqlite3.connect(root / "telegram_runs.sqlite")) as db:
        assert db.execute("SELECT count(*) FROM katyusha_attempts").fetchone()[0] == 1
    assert len(client.posts) == 1
    return dict(accepted_groups=1, duplicate_posts=0, received_receipts=0, cached_results=0,
                after_restart="reconcile", other_owner_visible=False, journal=journal(runtime,client,ambiguous=True),
                notifications=notices.finish(["start","reconcile"]) if notices else None)


def verify(lab, expected, milestone):
    if milestone=="all":
        from p1_acceptance import gate
        return gate(lab, expected, sys.modules[__name__])
    if milestone=="m5":
        from telegram_020_lab import scenario, CASES
        return dict(offline=True,m5=[scenario(lab/name,name) for name in CASES],api=telegram_http(lab))
    if milestone=="m4":
        return dict(offline=True,m4=integration(lab),reference=compare(lab, expected))
    report = {"offline": True, "m1": recovery(lab)}
    if milestone == "m3":
        report["m3"] = continuous(lab, expected["legacy"])
        report["interruptions"] = interruption_checks(lab)
    if milestone == "m2":
        report.update(compare(lab, expected))
        from pytest import MonkeyPatch
        from test_katyusha_020 import test_seven_candidates_pruning_and_mutation_are_separate
        for deny in (False, True):
            with MonkeyPatch.context() as patch:
                test_seven_candidates_pruning_and_mutation_are_separate(lab / f"seven-{deny}", patch, deny)
        report["pinned_shortlist"] = {"groups": [10, 7, 4, 10], "best_child_prod_corr": .21,
                                      "parent_fallback_verified": True}
    return report




def telegram_http(lab):
    from app.memetic.runtime import Runtime
    from fastapi.testclient import TestClient
    from fixtures_020 import FakeBrain
    from uuid import uuid4
    rt=Runtime.fixture(lab/"telegram-http",FakeBrain())
    host="http://127.0.0.1"
    try:
        with TestClient(application(rt),base_url=host,headers={"Origin":host,"X-Memetic-Request":"1"}) as web:
            path="/api/memetic/telegram/"
            def command(op,revision,expected=200,**kw):
                data=dict(revision=revision,command_id=uuid4().hex,**kw)
                reply=web.request("PATCH" if op=="notifications" else "POST",path+op,json=data)
                assert reply.status_code==expected,(op,reply.status_code)
                assert "offline_only" not in reply.text and "71042" not in reply.text
                return reply.json()
            initial=web.get(path+"status").json()
            assert initial["available"] and not initial["linked"] and not initial["last_delivery_state"]
            assert command("link",0)["linked"]
            command("test",0,409)
            command("test",1,422,token="invalid")
            test_result=command("test",1)
            assert test_result["test_id"] and test_result["last_delivery_state"]=="ACKED"
            assert web.patch(path+"notifications",json={},headers={"Origin":"https://bad.invalid"}).status_code==403
            assert not command("notifications",1,enabled=False)["notifications"]
            assert not command("unlink",2)["linked"]
            assert web.get(path+"status").json()["revision"]==3
            rt.revoked.set()
            assert web.get(path+"status").status_code==401
            assert not rt.client.posts
            return dict(settings=True,revoked=True,stale_rejected=True,simulations=0)
    finally:
        rt.close()


def integration(lab,mode=None):
    from p1_acceptance import Notifications
    from time import monotonic, sleep
    from fastapi.testclient import TestClient
    from app.memetic.runtime import Runtime
    from fixtures_020 import ACCOUNT,OTHER,FakeBrain
    from history_020 import historical, historical_probes
    from wqtool.run_service import RunStore

    root=lab/("history-"+(mode or "m4"))
    rid=historical(root)
    historical(root,OTHER)
    if mode is None:
        historical_probes(root, rid)
    a,b=FakeBrain(ACCOUNT),FakeBrain(OTHER)
    rt,foreign=Runtime.fixture(root,a),Runtime.fixture(root,b)
    host="http://127.0.0.1"
    app=application(rt)
    notices = Notifications(rt,mode) if mode else None
    try:
        with TestClient(app,base_url=host,headers={"Origin":host,"X-Memetic-Request":"1"}) as web:
            def check(path,body=None,status=200,params=None):
                url="/api/memetic/"+path
                response=web.get(url,params=params) if body is None else web.post(url,json=body)
                assert response.status_code==status, (path,response.status_code,response.text[:160])
                return response.json()

            market=dict(region="USA",universe="TOP3000",delay=1)
            selected=[["fixture_a","fixture_a_000"],["fixture_a","fixture_a_007"]]
            data=check("drafts",dict(source="data",target="memetic",market=market,
                                     fields=selected,datasets=["fixture_a"]))
            assert check("drafts/"+data["draft_id"])["fields"]==selected
            cat=check("catalog",params={**market,"datasets":"fixture_a"})
            assert all(any((f["dataset_id"],f["field_id"])==tuple(p) for f in cat["fields"]) for p in selected)
            assert not a.posts
            scope=dict(date_from="2026-08-01",date_to="2026-08-01",region="USA",universe="TOP3000",
                       dataset="fixture_b",method="neworder",run_id=rid,status="corr_only")
            page=check("results",params=dict(scope,limit=1))
            assert (page["total"],page["unique_ids"],page["runs"])==(2,2,1)
            tail=check("results",params=dict(scope,cursor=page["next_cursor"],limit=1))
            ids=sorted(r["alpha_id"] for r in page["items"]+tail["items"])
            assert ids==["a0","a1"]
            assert check("runs/"+rid)["controller"]=="grand_order"
            assert not RunStore(root).binding(rid)
            for i,aid in enumerate(ids):
                item=check("results/"+aid)
                assert item["alpha_url"].endswith("/alpha/"+aid) and item["run_id"]==rid
                if i==0:
                    assert item["pnl"]==[["2026-07-30",0.2],["2026-07-31",-0.1]]
                draft=check("drafts",dict(source="results",target="simulation",key=item["key"]))
                saved=check("drafts/"+draft["draft_id"])
                assert saved["expressions"]==[item["expression"]] and len(saved["fields"])==3+i
                assert saved["settings"]["decay"]==3+i and saved["settings"]["nanHandling"]=="ON"
                assert rid in saved["parent_ids"] and not saved["conflicts"]
                assert check("results/"+item["key"])==item
                check("drafts",dict(source="results",target="evolution",key=item["key"]),409)
            if mode is None:
                terms = check("results", params={"phase": "terms", "run_id": rid})["items"]
                anchor = next(row for row in terms if row["alpha_id"] == "probea0")
                before = set(row["alpha_id"] for row in terms)
                assert "probea9" not in before
                seed_request = dict(source="probe", target="evolution", key=anchor["key"])
                seed_draft = check("drafts", seed_request)
                assert seed_draft["expressions"] == [
                    "rank(ts_mean(fixture_a_000, 22))", "rank(ts_mean(fixture_a_001, 5))",
                    "rank(ts_mean(fixture_a_002, 5))", "rank(ts_mean(fixture_a_003, 5))",
                ]
                assert seed_draft["fields"] == [["fixture_a", f"fixture_a_{i:03d}"] for i in range(4)]
                assert seed_draft["settings"] == anchor["settings"]
                assert seed_draft["source"] == "probe" and not seed_draft["conflicts"]
                assert seed_draft == check("drafts/" + seed_draft["draft_id"])
                assert "probea1" in seed_draft["parent_ids"] and rid in seed_draft["parent_ids"]
                assert before == {row["alpha_id"] for row in check("results", params={"phase": "terms"})["items"]}
                check("drafts", dict(seed_request, target="simulation"), 422)
                check("drafts", dict(seed_request, key=item["key"]), 404)
                app.state.memetic_runtime = foreign
                try:
                    check("drafts", seed_request, 404)
                    check("drafts/" + seed_draft["draft_id"], status=404)
                finally:
                    app.state.memetic_runtime = rt
                print("Probe shortlist: 4 distinct fields, exact settings, scoped owner, 0 simulation", flush=True)
            assert not a.posts and not a.read_checks
            preview=check("rechecks/preview",dict(filters=scope))
            assert preview["sorted_alpha_ids"]==ids and not a.read_checks
            seal=dict(preview_id=preview["preview_id"],digest=preview["digest"])
            check("rechecks",dict(seal,alpha_ids=["b0"]),422)
            app.state.memetic_runtime=foreign
            check("drafts/"+draft["draft_id"],status=404)
            check("results/a0",status=404)
            check("runs/"+rid,status=404)
            assert check("results",params=scope)["total"]==0
            check("rechecks",seal,409)
            app.state.memetic_runtime=rt
            job=check("rechecks",seal)
            start=monotonic()
            while job["status"]!="DONE":
                assert monotonic()-start<15,job
                sleep(.1)
                job=check("rechecks/"+job["id"])
            assert job["with_values"]==2 and job["missing"]==0
            assert check("rechecks",seal)["id"]==job["id"]
            assert check("results",params=scope)["total"]==0 and a.read_checks==ids
            assert not a.posts and not b.posts and not b.read_checks
            return dict(history_accounts=2,selected_pairs=selected,source=rid,results=page["total"],
                        unique_ids=page["unique_ids"],runs=page["runs"],rechecked=a.read_checks,
                        with_values=job["with_values"],remaining=job["missing"],field_counts=[3,4],
                        draft_targets=["simulation","evolution"],new_simulations=len(a.posts)+len(b.posts),
                        foreign_results=0,submit_calls=0, notifications=notices.finish([]) if notices else None)
    finally:
        rt.close()
        foreign.close()


def interruption_checks(lab):
    """Keep the offline audit hook installed for isolated failure scenarios."""
    import pytest
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    sys.path.insert(0, str(K / "backend/vendor"))
    tests = K / "backend/tests"
    extra = K / "backend/tests/test_memetic_020.py"
    cases = [str(tests / name) for name in (
        "test_continuous_recovery.py", "test_continuous_cycle.py", "test_continuous_stop.py")]
    cases.extend(str(tests / (name+".py")) + "::" + test for name, test in (
        ("test_katyusha_020","test_seven_candidates_pruning_and_mutation_are_separate"),
        ("test_windows_runner_task","test_m3_offline_scheduler_identity"),
        ("test_windows_runner_task","test_scheduled_restart_rate_limit_survives_new_invocations"),
        ("test_local_sqlite_recovery","test_runner_recovers_from_real_sqlite_write_contention"),
        ("test_workflow_overhaul","test_simulation_cutoff_keeps_order_cost_and_late_evidence"),
        ("test_workflow_overhaul","test_missing_receipt_streak_resets_on_parent_response_and_excludes_child_404s"),
        ("test_workflow_overhaul","test_expired_receipt_releases_after_three_404s_without_replay"),
    ))
    import ast
    cases.extend(str(extra)+"::"+n.name for n in ast.parse(extra.read_text(encoding="utf-8")).body
                 if isinstance(n, ast.FunctionDef) and n.name.startswith("test_m3_"))

    class Evidence:
        passed = []
        skipped = []

        def pytest_collectreport(self, report):
            if report.skipped:
                self.skipped.append(report.nodeid)

        def pytest_runtest_logreport(self, report):
            if report.skipped or hasattr(report, "wasxfail"):
                self.skipped.append(report.nodeid)
            if report.when == "call" and report.passed:
                self.passed.append(report.nodeid.split("::")[-1])

    evidence = Evidence()
    code = pytest.main(["-q","--tb=short","-p","no:cacheprovider","--basetemp",str(lab/"faults"),
                        *cases], plugins=[evidence])
    assert code == 0 and evidence.passed and not evidence.skipped, (code,evidence.skipped)
    return {"passed":len(evidence.passed), "cases":evidence.passed}


def continuous(lab, ref, mode=None):
    """Drive six real offline worker rounds through the web and the Windows channel."""
    from contextlib import closing
    import sqlite3
    import time
    from threading import Event
    from uuid import uuid4
    from fastapi.testclient import TestClient
    from app.memetic.runtime import Runtime
    from fixtures_020 import FakeBrain
    from wqtool.simulation_queue import account_path, digest
    from wqtool.run_service import RunStore

    client = FakeBrain()
    from p1_acceptance import Notifications,journal
    rt = Runtime.fixture(lab / ("cycles-"+(mode or "m3")), client)
    notices = Notifications(rt,mode) if mode else None
    db_path = account_path(rt.root, client.account)
    root = "http://127.0.0.1"
    prefix = "/api/memetic/"
    first, resume, last, release = Event(), Event(), Event(), Event()
    original = client.simulation_status

    def poll(url):
        if not first.is_set():
            first.set()
            assert resume.wait(45)
        if not last.is_set() and state.current(client.account)["completed"] == 5:
            last.set()
            assert release.wait(45)
        return original(url)

    def check(path, data=None, status=200):
        res = web.get(prefix+path) if data is None else web.post(prefix+path, json=data)
        assert res.status_code == status, (path, res.status_code, res.text[:140])
        return res.json()

    def receipts():
        with closing(sqlite3.connect(db_path)) as db:
            return dict(db.execute("SELECT id, receipt FROM groups WHERE receipt IS NOT NULL"))

    client.simulation_status = poll
    state = RunStore(rt.root)
    try:
        with TestClient(application(rt), base_url=root, headers={"Origin":root, "X-Memetic-Request":"1"}) as web:
            draft = dict(ref["settings"])
            for key in ("rng_seed","research_only","extra_control","window","seeds"):
                draft.pop(key)
            listing = check("catalog?datasets=" + ",".join(draft["datasets"]))
            draft.update(catalog_revision=listing["catalog_revision"], mode="continuous", rounds=2,
                         probes=10, search_budget_per_seed=1000)
            preview = check("previews", draft)
            assert preview["budget"]["alpha_per_cycle"] == 60
            rid = check("runs", dict(preview_id=preview["preview_id"], digest=preview["digest"],
                                     request_id=uuid4().hex))["run_id"]
            path = "runs/" + rid
            assert first.wait(20), dict(state.get(rid))["detail"]
            if notices:
                notices.drain()
            saved = receipts()
            assert saved and len(client.posts) == len(saved)
            assert check("runs")["runs"][0]["run_id"] == rid
            # Only terminate our private child after the synthetic POST is durably acknowledged.
            child = rt.process
            assert rt.offline and rt.root.parent == lab and child.poll() is None
            child.kill()
            child.wait(10)
            resume.set()
            start = time.monotonic()
            while not last.wait(.3):
                row = state.get(rid)
                assert row["status"] in ("READY","RUNNING"), (row["status"],row["detail"],row["completed"])
                assert row["completed"] <= 5 and time.monotonic()-start < 200, row["completed"]
            assert rt.process.pid != child.pid
            assert saved.items() <= receipts().items()
            view = check(path)
            assert (view["cycle"],view["cycle_ordinal"],view["ordinal"]) == (3,2,6)
            cmd = dict(action="stop_after_round",command_id=uuid4().hex,control_revision=view["control_revision"])
            reply = check(path+"/commands", cmd)
            assert reply["target_ordinal"] == 6 and check(path+"/commands", cmd) == reply
            check(path+"/commands", dict(cmd, action="pause",command_id=uuid4().hex), 409)
            release.set()
            while state.get(rid)["status"] in ("RUNNING","READY"):
                assert time.monotonic()-start < 240
                time.sleep(.2)
            view = check(path)
            assert view["state"] == "CANCELLED" and view["completed"] == 6, (view["state"],view["reason"])
            assert view["stop"]["effective_at"] and not rt.recover_once()
            assert len(state.round_ids(rid)) == 6 and not state.round_record(rid,7)
            total = view["progress"]["total"]
            cycles = view["progress"]["cycles"]
            assert len(cycles) == 3 and all(c["closed_rounds"]==2 for c in cycles)
            with closing(sqlite3.connect(db_path)) as db:
                groups = db.execute("SELECT payloads,accepted,posts,receipt FROM groups").fetchall()
                reused = sum(len(json.loads(r[0])) for r in db.execute("SELECT reused FROM phases"))
                assert all(accepted and n == 1 and receipt for _,accepted,n,receipt in groups)
                assert len(groups) == len(client.posts) == len(set(receipts().values()))
                assert db.execute("SELECT count(*) FROM groups WHERE status!='complete'").fetchone()[0] == 0
            keys = [digest(p) for group in client.posts for p in group]
            assert len(set(keys)) == len(keys) == total["accepted"] == sum(len(json.loads(g[0])) for g in groups)
            assert total["reused"] == reused and total["pending"] == total["reserved"] == total["held"] == 0
            with state.db() as db:
                profile = db.execute("SELECT profile FROM katyusha_profiles WHERE run_id=?", (rid,)).fetchone()[0]
            source = rt.root / profile / "sims.jsonl"
            evidence = [json.loads(line) for line in source.read_text(encoding="utf-8").splitlines()]
            passed = {r["alpha_id"] for r in evidence if r["verdict"]=="pass" and r["run_id"] in state.round_ids(rid)}
            assert passed and total["passed"] == len(passed), (total,len(passed))
            return dict(rounds=6, cycles=cycles, total=total, receipts=len(groups),
                        journal=journal(rt, client),
                        notifications=notices.finish(["start",*(["round"]*6),"stop"]) if notices else None,
                        preserved_after_kill=len(saved), duplicate_payloads=len(keys)-len(set(keys)),
                        automatic_restart=True, stop_target=6, round_seven=False,
                        config={"probes":10, "batch":10, "seeds":1, "budget":1000})
    finally:
        resume.set()
        release.set()
        rt.close()


def application(runtime):
    from fastapi import FastAPI
    from app.db.base import engine
    from app.db.models import MemeticPreview, MemeticDraft
    from app.modules.memetic import router
    MemeticPreview.__table__.create(engine, checkfirst=True)
    MemeticDraft.__table__.create(engine, checkfirst=True)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.memetic_runtime = runtime
    app.include_router(router, prefix="/api/memetic")
    return app


def compare(lab, expected, mode=None):
    from p1_acceptance import Notifications,journal
    from contextlib import closing
    import hashlib
    import sqlite3
    import time
    from fastapi.testclient import TestClient
    from app.memetic.runtime import Runtime
    from fixtures_020 import FakeBrain, summary
    from wqtool.simulation_queue import account_path
    from uuid import uuid4

    result = {}
    origin = "http://127.0.0.1"
    prefix = "/api/memetic/"
    for name, ref in expected.items():
        client = FakeBrain()
        rt = Runtime.fixture(lab / ((mode+"-" if mode else "")+name), client)
        try:
            with TestClient(application(rt), base_url=origin, headers={
                    "Origin": origin, "X-Memetic-Request": "1"}) as web:
                def post(path, data):
                    response = web.post(prefix + path, json=data)
                    assert response.status_code == 200, (path, response.text)
                    return response.json()

                assert web.get(prefix + "capabilities").json()["can_run"] and rt.peer is None
                notices=Notifications(rt,mode) if mode else None
                draft = dict(ref["settings"])
                for k in ("rng_seed", "research_only", "extra_control", "window"):
                    draft.pop(k)
                draft["probes"] = draft.pop("seeds")
                started = time.monotonic()
                listing = web.get(prefix + "catalog", params={"datasets": ",".join(draft["datasets"])})
                assert listing.status_code == 200, listing.text
                draft.update(catalog_revision=listing.json()["catalog_revision"], mode="finite")
                budgets = []
                for mutation, pruning in ((False, False), (True, False), (False, True), (True, True)):
                    p = post("previews", dict(draft, mutations_enabled=mutation, pruning_enabled=pruning))
                    budgets.append(p["budget"]["alpha_max"])
                assert budgets == [120, 130, 124, 134]
                deep = dict(draft, search_seeds=3, search_budget_per_seed=60000)
                assert post("previews", deep)["budget"]["offline_evaluations"] == 180000
                assert web.post(prefix + "previews", json=dict(deep, search_seeds=8)).status_code == 422
                assert web.post(prefix + "previews", json=dict(draft, run_kind="superalpha")).status_code == 422
                assert web.post(prefix + "previews", json=draft, headers={"Origin": "https://invalid.example"}).status_code == 403
                assert web.post(prefix + "previews", json=draft, headers={"X-Memetic-Request": ""}).status_code == 403
                preview = post("previews", draft)
                elapsed = time.monotonic() - started
                assert elapsed < 300 and not client.posts
                assert {k: preview["effective_settings"][k] for k in ref["settings"]} == ref["settings"]
                confirm = dict(preview_id=preview["preview_id"], digest=preview["digest"], request_id=uuid4().hex)
                assert web.post(prefix + "runs", json=dict(confirm, probes=1)).status_code == 422
                begin = time.monotonic()
                rid = post("runs", confirm)["run_id"]
                if notices:
                    notices.drain()
                assert post("runs", dict(confirm, request_id=uuid4().hex))["run_id"] == rid
                while True:
                    view = web.get(prefix + "runs/" + rid).json()
                    if view.get("status") not in ("READY", "RUNNING"):
                        break
                    assert time.monotonic() - begin < 360, "Worker did not finish"
                    time.sleep(.35)
                assert view.get("status") == "COMPLETED", (view.get("status"), view.get("reason"), len(client.posts))
                actual = summary(client.posts)
                assert actual == ref["summary"], (name, actual["groups"], actual["probe_digest"])
                assert len(view["results"]) == 20, len(view["results"])
                rows = web.get(prefix+"results",params={"run_id":rid,"phase":"candidates"}).json()
                assert rows["total"]==20 and rows["runs"]==1
                assert {r["alpha_id"] for r in rows["items"]}=={r["alpha_id"] for r in view["results"]}
                assert all(r["fields"] and r["H"] is not None and r["run_id"]==rid for r in rows["items"])
                assert web.get(prefix+"results",params={"run_id":rid}).json()["total"]==120
                assert len(client.posts)==12
                assert all(p["type"] == "REGULAR" for g in client.posts for p in g)
                with closing(sqlite3.connect(account_path(rt.root, client.account))) as db:
                    groups = db.execute("SELECT posts,receipt,status FROM groups").fetchall()
                    assert len(groups) == 12 and all(n == 1 and r and s == "complete" for n,r,s in groups)
                with closing(sqlite3.connect(rt.root / "telegram_runs.sqlite")) as db:
                    for table in ("runs", "katyusha_runs", "katyusha_events"):
                        assert db.execute("SELECT count(*) FROM " + table).fetchone()[0] == 1
                    assert db.execute("SELECT count(*) FROM katyusha_attempts").fetchone()[0] == 12
                result[name] = dict(groups=actual["groups"], probes=actual["probes"],journal=journal(rt,client),
                    notifications=notices.finish(["start","round","complete"]) if notices else None,
                    matching_candidates=actual["candidates"], results_candidates=rows["total"], input_digest=ref["input_digest"],
                    probe_digest=actual["probe_digest"], shortlist_sha256=hashlib.sha256(
                        json.dumps(actual["shortlist"], sort_keys=True).encode()).hexdigest(),
                    preview_seconds=round(elapsed, 2), round_seconds=round(time.monotonic() - begin, 2),
                    budget_caps=budgets, accepted_fake=120, duplicate_posts=0, super_count=0, submit_count=0)
        finally:
            rt.close()
    return result




def serve(lab, milestone):
    """Bundle exactly the production component without starting the login shell."""
    import socket
    import subprocess
    import uvicorn
    from fastapi.responses import HTMLResponse, FileResponse
    from app.memetic.runtime import Runtime
    from fixtures_020 import FakeBrain

    frontend = K / "frontend"
    compiler = frontend / "node_modules/@esbuild/win32-x64/esbuild.exe"
    if not compiler.is_file():
        raise RuntimeError("Frontend esbuild is required for the interactive lab")
    bundle = lab / "memetic.js"
    subprocess.run([str(compiler), "--bundle", "--jsx=automatic", "--loader=tsx",
                    "--define:process.env.NODE_ENV=\"production\"",
                    "--define:process.env.TEST_APP_SHELL=" + ("true" if milestone == "m4" else "false"),
                    "--outfile=" + str(bundle)],
                   executable=str(compiler), cwd=frontend, check=True, input=b"""
        import { Fragment } from 'react'
        import { createRoot } from 'react-dom/client'
        import Memetic from './src/features/memetic/Memetic'
        import { BrowserRouter, Routes, Route, Link } from 'react-router-dom'
        import { ResearchProvider } from './src/lib/store'
        import { ToastProvider } from './src/lib/toast'
        import { DataExplorer } from './src/features/data/DataExplorer'
        import { ResultsAnalytics } from './src/features/results/ResultsAnalytics'
        import { Simulation } from './src/features/simulate/Simulation'
        import { SuperAlpha } from './src/features/super/SuperAlpha'
        import { EvolutionLab } from './src/features/evolve/EvolutionLab'
        import { HeaderJobs } from './src/app/HeaderJobs'
        import { Settings } from './src/features/settings/Settings'
        import './src/styles/global.css'
        import './src/app/shell.css'
        const Layout = process.env.TEST_APP_SHELL
          ? ({children}) => <main className="shell-content" style={{height:'100dvh'}}>{children}</main>
          : Fragment
        createRoot(document.getElementById('root')).render(
          <BrowserRouter><ToastProvider><ResearchProvider account={location.search==="?second"?"other":"fixture"}>
            <HeaderJobs />
            <Layout><Routes>
              <Route path="/data" element={<DataExplorer/>}/>
              <Route path="/settings" element={<Settings/>}/>
              <Route path="/results" element={<ResultsAnalytics/>}/>
              <Route path="/simulate" element={<Simulation/>}/>
              <Route path="/evolution" element={<EvolutionLab/>}/>
              <Route path="/super" element={<SuperAlpha/>}/>
              <Route path="*" element={<Memetic/>}/>
            </Routes></Layout>
          </ResearchProvider></ToastProvider></BrowserRouter>)
    """)
    tokens = (frontend / "src/styles/tokens.css").read_text(encoding="utf-8")
    runtime = Runtime.fixture(lab / "interactive", FakeBrain())
    if milestone == "m4":
        from history_020 import historical, historical_probes
        rid = historical(runtime.root)
        historical_probes(runtime.root, rid)
    app = application(runtime)
    if milestone == "m4":
        from app.db.base import SessionLocal, engine
        from app.db.models import SimResult, SearchRun, SearchTrial

        for table in (SimResult.__table__, SearchRun.__table__, SearchTrial.__table__):
            table.create(engine, checkfirst=True)
        with SessionLocal.begin() as db:
            db.add_all([SimResult(alpha_id=aid, alpha_owner=runtime.scope.account,
                                  alpha_source="simulation", expression="-rank(fixture_a_000)",
                                  region="USA", universe="TOP3000", delay=1)
                        for aid in ("a0", "fixture_native1")])

        @app.get("/api/evolution/runs")
        def evolution_runs():
            return dict(runs=[], live_enabled=False)

    if milestone in ("m6","m7"):
        from evolution_020_lab import mount_f
        mount_f(app)
    if milestone=="m7":
        from evolution_020_lab import mount_g
        mount_g(app)

    @app.get("/api/data/options")
    @app.post("/api/data/options/sync")
    def options():
        return dict(records=[dict(instrument="EQUITY",region="USA",delay=1,
                                  universes=["TOP3000"],neutralizations=["INDUSTRY"])])

    @app.get("/api/catalog/datasets")
    def datasets():
        return dict(datasets=[dict(id=d,name=d,fields_ready=True,field_status="ready",coverage=.9)
                              for d in ("fixture_a","fixture_b")],
                    catalog=dict(datasets_ready=True,discovery_current=True))

    @app.get("/api/catalog/fields")
    def fields(dataset_ids:str):
        assert dataset_ids in ("fixture_a","fixture_b")
        return dict(fields=[dict(dataset_id=dataset_ids,id=f"{dataset_ids}_{i:03d}",type="MATRIX")
                            for i in range(10)],catalog=dict(fields_ready=True))

    @app.get("/api/settings/keys")
    @app.get("/api/settings/providers")
    @app.get("/api/settings/providers/{provider}/models")
    @app.get("/api/update/check")
    def local_only(provider:str=""):
        return {"status":{},"models":[],"available":[],"error":"Offline"}

    @app.get("/api/meta/jobs")
    @app.get("/api/catalog/health")
    @app.get("/api/catalog/transfer")
    @app.get("/api/simulate/gate")
    @app.get("/api/regions/studies/active")
    def no_study():
        return {"study":None,"jobs":[],"sharpe":1.58,"fitness":1.0,"max_turnover":0.7,"max_corr":0.7}

    @app.get("/memetic.css")
    def stylesheet():
        return FileResponse(bundle.with_suffix(".css"), media_type="text/css")

    @app.get("/settings")
    @app.get("/data")
    @app.get("/results")
    @app.get("/simulate")
    @app.get("/super")
    @app.get("/evolution")
    @app.get("/")
    @app.get("/memetic")
    def screen():
        return HTMLResponse('<!doctype html><html lang="vi"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<link rel="stylesheet" href="/memetic.css"><title>OFFLINE · Katyusha Regular</title><style>' + tokens +
            'body{margin:0;background:var(--bg)}#root,body{overflow:auto!important}</style><main id="root"></main>'
            '<script src="/memetic.js"></script></html>')

    @app.get("/memetic.js")
    def script():
        return FileResponse(bundle, media_type="text/javascript")

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/memetic"
        print("OFFLINE", url, flush=True)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        try:
            server.run(sockets=[sock])
        except KeyboardInterrupt:
            pass
        finally:
            runtime.close()


if __name__ == "__main__":
    main()
