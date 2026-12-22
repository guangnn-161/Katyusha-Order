"""Account and receipt boundaries. All roots are temporary, no app startup."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

BACKEND = Path(__file__).resolve().parents[1]
REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(BACKEND / "vendor")]

from app.memetic.identity import verified_session
from app.memetic.runtime import Runtime
from app.memetic.gateway import simulation_permit
from wqtool.run_service import RunStore, account_lock, katyusha_snapshot, runner_presence_lock
from fixtures_020 import ACCOUNT, OTHER, FakeBrain, available, offline, settings
from dataclasses import asdict


def test_only_fresh_id_and_epoch(tmp_path):
    stamp = tmp_path / "fixture"
    stamp.write_text("a")
    auth = Mock()
    engine = SimpleNamespace(_SESSION=stamp, require_session_window=lambda _: auth,
                             cached_user_profile=lambda: {"user_id": OTHER})
    auth.get.return_value.status_code = 200
    auth.get.return_value.json.return_value = {"username": ACCOUNT, "name": ACCOUNT}
    with pytest.raises(PermissionError):
        verified_session(engine)
    auth.get.return_value.json.return_value = {"id": ACCOUNT}
    scope, _ = verified_session(engine)
    assert scope.account == ACCOUNT and scope.windows_user and scope.checked_at > 0
    stamp.write_text("changed")
    assert verified_session(engine)[0].session_epoch != scope.session_epoch
    auth.get.return_value.status_code = 401
    with pytest.raises(PermissionError):
        verified_session(engine)


def test_two_tabs_owner_isolation_and_old_runner(tmp_path):
    with offline(tmp_path):
        runtime = Runtime.fixture(tmp_path, FakeBrain())
        assert runtime.capabilities()["run"] is None and not (tmp_path / "telegram_runs.sqlite").exists()
        with runner_presence_lock(tmp_path, ACCOUNT):
            assert not runtime.capabilities()["can_run"]
        state = RunStore(tmp_path)
        run_id = state.enqueue(ACCOUNT, asdict(settings("legacy")), available())
        for tab in (runtime, Runtime.fixture(tmp_path, FakeBrain())):
            cap = tab.capabilities()
            assert not cap["can_run"] and cap["run"]["run_id"] == run_id and tab.peer is None
        assert katyusha_snapshot(tmp_path, OTHER, run_id) is None
        with pytest.raises(RuntimeError):
            with simulation_permit(tmp_path, ACCOUNT):
                pytest.fail("active owner admitted native work")


def test_reviewed_pending_marker_only_allows_approved_katyusha_regular_market(tmp_path):
    import hashlib
    from contextlib import closing
    from wqtool.run_service import TelegramRunActive, fingerprint
    from wqtool.simulation_queue import SimulationPaused, SimulationQueue, katyusha_pending

    scope = hashlib.sha256(ACCOUNT.encode()).hexdigest()[:16]
    directory = tmp_path / f"katyusha_native_{scope}"
    directory.mkdir()
    marker = directory / ("a" * 64 + ".pending")
    marker.touch()
    assert katyusha_pending(tmp_path, ACCOUNT, separate_region="KOR")
    review = {"outcome": "unverified", "fingerprint": marker.stem,
              "marker_mtime_ns": marker.stat().st_mtime_ns, "original_region": "HKG",
              "allowed_region": "KOR"}
    marker.with_suffix(".region-review.json").write_text(json.dumps(review), encoding="utf-8")
    with offline(tmp_path) as clock:
        store = RunStore(tmp_path)
        plan = asdict(settings("legacy")) | {"region": "KOR"}
        manifest = json.dumps({"settings": plan, "datasets": available()}, sort_keys=True)
        binding = {"owner": ACCOUNT, "preview_id": "preview", "config_digest": fingerprint(manifest)}
        with pytest.raises(TelegramRunActive):
            store.enqueue(ACCOUNT, plan, available())
        with pytest.raises(TelegramRunActive):
            store.enqueue(ACCOUNT, plan | {"region": "HKG"}, available(), run_id="hkg", katyusha_binding=binding)
        assert store.enqueue(ACCOUNT, plan, available(), run_id="kor", katyusha_binding=binding) == "kor"

        client = FakeBrain()
        client.katyusha_regular = True
        hkg = client.simulation_payload("rank(close)", "HKG", "TOP800", 1, "SECTOR")
        kor = client.simulation_payload("rank(close)", "KOR", "TOP600", 1, "SECTOR")
        with closing(SimulationQueue(tmp_path, client, "reviewed-market", clock=clock, sleep=clock.sleep)) as q:
            q.plan("round:terms", [hkg], 1)
            with pytest.raises(SimulationPaused, match="Katyusha"):
                q._post(q._groups("round:terms")[0])
            assert not client.posts
            q.plan("other-round:terms", [kor], 1)
            assert q._post(q._groups("other-round:terms")[0])
            assert client.posts == [[kor]]
        assert marker.is_file()
        marker.write_text("changed", encoding="utf-8")
        assert katyusha_pending(tmp_path, ACCOUNT, separate_region="KOR")


def test_idle_grand_order_pause_and_resume_through_api(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.modules.memetic import router
    from wqtool.legacy_pause import pause_requested

    web = FastAPI()
    web.include_router(router, prefix="/api/memetic")
    with TestClient(web, base_url="http://localhost") as api, offline(tmp_path):
        client = FakeBrain()
        rt = Runtime.fixture(tmp_path, client)
        web.state.memetic_runtime = rt
        store = RunStore(tmp_path)
        rid = store.enqueue(ACCOUNT, asdict(settings("legacy")), available())
        path = "/api/memetic/runner/grand-order"
        headers = {"Origin": "http://localhost", "X-Memetic-Request": "1"}
        command = {"owner": rt.owner_key, "action": "pause"}
        assert api.post(path, json=command).status_code == 403
        assert api.post(path, json=command, headers=headers).status_code == 409
        assert not pause_requested(tmp_path, ACCOUNT)
        store.request_stop(ACCOUNT, rid)
        with runner_presence_lock(tmp_path, ACCOUNT):
            response = api.post(path, json=command, headers=headers)
            assert response.json() == dict(occupied=True, pause_requested=True, can_pause=False, can_resume=True)
            assert not rt.capabilities()["can_run"]
        restarted = Runtime.fixture(tmp_path, client)
        cap = restarted.capabilities()
        assert cap["can_run"] and cap["grand_order_runner"]["pause_requested"]
        assert cap["run"]["run_id"] == rid and cap["run"]["status"] == "CANCELLED"
        other = Runtime.fixture(tmp_path, FakeBrain(OTHER))
        assert not other.capabilities()["grand_order_runner"]["pause_requested"]
        assert api.post(path, json=dict(owner=other.owner_key, action="resume"), headers=headers).status_code == 403
        assert api.post(path, json=dict(command, action="resume"), headers=headers).status_code == 200
        assert not pause_requested(tmp_path, ACCOUNT) and not client.posts


def test_grand_order_releases_presence_at_idle_boundary(tmp_path, monkeypatch):
    from time import sleep
    pytest.skip("Standalone portable package excludes legacy sibling telegram_runner.py")
    from telegram_runner import _serve
    from wqtool.legacy_pause import set_paused
    from wqtool.telegram_control import TelegramError

    with offline(tmp_path):
        store = RunStore(tmp_path)
        rid = store.enqueue(ACCOUNT, asdict(settings("legacy")), available())
        runner = Mock(account=ACCOUNT)
        bot = Mock()
        bot.poll.side_effect = lambda **_: sleep(0.01)
        test_runner = Mock(account="synthetic-telegram")

        def finish_active_work():
            set_paused(tmp_path, ACCOUNT, True)
            assert store.current(ACCOUNT)["id"] == rid
            store.request_stop(ACCOUNT, rid)

        runner.tick.side_effect = finish_active_work
        with runner_presence_lock(tmp_path, ACCOUNT):
            _serve(runner, bot, store, test_runner, telegram_error=TelegramError, test_ttl=60)
        runner.tick.assert_called_once()
        rt = Runtime.fixture(tmp_path, FakeBrain())
        assert rt.capabilities()["can_run"]
        bot.reset_mock()
        _serve(runner, bot, store, test_runner, telegram_error=TelegramError, test_ttl=60)
        runner.tick.assert_called_once()
        bot.poll.assert_not_called()


def test_native_lease_blocks_second_issuer(tmp_path):
    with offline(tmp_path), account_lock(tmp_path, ACCOUNT):
        with pytest.raises(RuntimeError):
            with simulation_permit(tmp_path, ACCOUNT):
                pytest.fail("two issuers")


def test_channel_loss_reconciled_after_restart(tmp_path):
    # Same assertions run on the actual Windows channel in verify_020.py --milestone m1.
    import sqlite3
    from wqtool.simulation_queue import SimulationQueue
    with offline(tmp_path) as clock:
        client = FakeBrain()
        queue = SimulationQueue(tmp_path, client, "recovery", clock=clock, sleep=clock.sleep)
        queue.close()
        path, = tmp_path.glob("simulation_*.sqlite")
        from contextlib import closing
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO groups(id,profile,phase,payloads,status,created,posts) "
                       "VALUES('lost','recovery','terms','[]','sending',?,1)", (clock(),))
        retry = SimulationQueue(tmp_path, client, "recovery", clock=clock, sleep=clock.sleep)
        try:
            assert retry.db.execute("SELECT status,posts FROM groups").fetchone()[0] in ("sending", "reconcile")
            assert not client.posts
            with pytest.raises(RuntimeError):
                with simulation_permit(tmp_path, ACCOUNT):
                    pytest.fail("unknown receipt must block new work")
        finally:
            retry.close()



def form(client, mode="legacy"):
    from wqtool.katyusha_bridge.planning import catalog
    config = asdict(settings(mode))
    for k in ("window", "rng_seed", "extra_control", "research_only"):
        config.pop(k)
    return dict(config, probes=config.pop("seeds"), mode="finite",
                catalog_revision=catalog(client, datasets=config["datasets"])["catalog_revision"])


@pytest.mark.parametrize("mutate,prune,expected", [(False, False, 120), (True, False, 130),
                                                    (False, True, 124), (True, True, 134)])
def test_preview_budget(tmp_path, mutate, prune, expected):
    from wqtool.katyusha_bridge.planning import prepare
    client = FakeBrain()
    plan = prepare(client, tmp_path, dict(form(client), mutations_enabled=mutate, pruning_enabled=prune,
                                        search_seeds=3, search_budget_per_seed=60000))
    assert plan["budget"]["alpha_per_round"] == plan["budget"]["alpha_max"] == expected
    assert plan["budget"]["offline_evaluations"] == 180000
    assert plan["effective_settings"]["seeds"] == 100
    assert not client.posts and not list(tmp_path.iterdir())


@pytest.mark.parametrize("delta", [dict(search_seeds=8, search_budget_per_seed=60000), dict(region="EUR"),
                                   dict(run_kind="superalpha"), dict(field_scope=[["fixture_a","missing"]]),
                                   dict(catalog_revision="stale"), dict(mixed_datasets=True), dict(rounds=16),
                                   dict(owner=OTHER), dict(mode="forever"), dict(probes=99.5)])
def test_reject_unsupported_draft(tmp_path, delta):
    from wqtool.katyusha_bridge.planning import prepare
    client = FakeBrain()
    with pytest.raises(ValueError):
        prepare(client, tmp_path, form(client) | delta)
    assert not client.posts


def test_launch_and_lost_response(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.db.models import MemeticPreview
    from app.memetic.launch import Launches, Conflict
    from wqtool.katyusha_bridge.planning import prepare
    from wqtool.run_service import fingerprint
    from fixtures_020 import Clock
    clock = Clock()
    engine = create_engine("sqlite:///" + str(tmp_path / "katyusha.db"))
    MemeticPreview.__table__.create(engine)
    rt = Runtime.fixture(tmp_path, FakeBrain())
    seen = []

    def send(op, body):
        if op == "preview":
            return prepare(rt.client, tmp_path, body)
        assert op == "start"
        seen.append(body["run_id"])
        manifest = body["plan"]["manifest"]
        RunStore(tmp_path).enqueue(ACCOUNT, **manifest, run_id=body["run_id"], katyusha_binding={
            "owner": ACCOUNT, "preview_id": body["preview_id"],
            "config_digest": fingerprint(json.dumps(manifest, sort_keys=True))})
        raise ConnectionError("lost after commit")

    rt.call = send
    service = Launches(rt, sessionmaker(engine), clock)
    draft = form(rt.client)
    preview = service.preview(draft)
    confirm = {"preview_id": preview["preview_id"], "digest": preview["digest"], "request_id": "test"}
    with pytest.raises(Conflict):
        service.confirm(dict(confirm, digest="a" * 64))
    with pytest.raises(ValueError):
        service.confirm(dict(confirm, settings={}))
    other = Launches(Runtime.fixture(tmp_path, FakeBrain(OTHER)), sessionmaker(engine), clock)
    with pytest.raises(LookupError):
        other.confirm(confirm)
    clock.sleep(301)
    with pytest.raises(Conflict):
        service.confirm(confirm)
    assert not seen
    preview = service.preview(draft)
    confirm.update(preview_id=preview["preview_id"], digest=preview["digest"])
    assert service.confirm(confirm)["run_id"] == service.confirm(confirm)["run_id"] == seen[0]
    assert len(seen) == 1
    engine.dispose()



def test_http_errors_and_no_boot_on_read(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.modules.memetic import router
    rt = Runtime.fixture(tmp_path, FakeBrain())
    rt.enabled = False
    web = FastAPI()
    web.state.memetic_runtime = rt
    web.include_router(router, prefix="/api/memetic")
    with TestClient(web, base_url="http://localhost") as api:
        info = api.get("/api/memetic/capabilities")
        assert info.status_code == 200
        assert info.json()["runner"] == "read_only" and not info.json()["can_run"]
        assert rt.peer is None and not list(tmp_path.iterdir())
        assert api.post("/api/memetic/runs", json={}).status_code == 403
        response = api.post("/api/memetic/runs", json=["DO_NOT_REFLECT"],
                            headers={"Origin":"http://localhost", "X-Memetic-Request":"1"})
        assert response.status_code == 422 and "DO_NOT_REFLECT" not in response.text
        assert api.get("/api/memetic/runs/not_here").status_code == 404
        rt.current_scope = lambda: (OTHER, 8)
        assert api.get("/api/memetic/capabilities").status_code == 401


def test_native_issue_cannot_overlap_confirm_and_unknown_stays_blocked(tmp_path):
    from wqtool.run_service import TelegramRunActive, fingerprint
    state = RunStore(tmp_path)
    payload = dict(settings=asdict(settings("legacy")), datasets=available())
    binding = dict(config_digest=fingerprint(json.dumps(payload, sort_keys=True)), owner=ACCOUNT, preview_id="p")
    with simulation_permit(tmp_path, ACCOUNT) as native:
        with pytest.raises(TelegramRunActive):
            state.enqueue(ACCOUNT, **payload, run_id="run", katyusha_binding=binding)
        with pytest.raises(TimeoutError):
            native(Mock(side_effect=TimeoutError()), None, [{"fake": 1}])
    with pytest.raises(TelegramRunActive):
        state.enqueue(ACCOUNT, **payload, run_id="run", katyusha_binding=binding)
    assert state.current(ACCOUNT) is None


def test_preview_migration_runs_twice(tmp_path):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect
    from app.db.models import MemeticPreview
    from runpy import run_path
    funcs = run_path(str(REPO / "migrations/versions/020_memetic_preview.py"))
    engine = create_engine("sqlite:///" + str(tmp_path / "migration.db"))
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        funcs["upgrade"]()
        funcs["upgrade"]()
        columns = inspect(conn).get_columns("memetic_previews")
        assert set(MemeticPreview.__table__.columns.keys()) == {col["name"] for col in columns}
        from app.db.models import MemeticDraft
        drafts=run_path(str(REPO / "migrations/versions/020_memetic_draft.py"))
        assert drafts["down_revision"]==funcs["revision"]
        drafts["upgrade"]()
        drafts["upgrade"]()
        assert set(MemeticDraft.__table__.columns.keys())=={col["name"] for col in inspect(conn).get_columns("memetic_drafts")}
    engine.dispose()


def test_failed_admission_rolls_back_run_and_event(tmp_path):
    import sqlite3
    from wqtool.run_service import fingerprint
    state = RunStore(tmp_path)
    payload = dict(settings=asdict(settings("legacy")), datasets=available())
    binding = dict(owner=ACCOUNT, preview_id="p", config_digest=fingerprint(json.dumps(payload, sort_keys=True)))
    state.enqueue(ACCOUNT, **payload, run_id="one", katyusha_binding=binding)
    state.status("one", "COMPLETED")
    with pytest.raises(sqlite3.IntegrityError):
        state.enqueue(ACCOUNT, **payload, run_id="two", katyusha_binding=binding)
    with state.db() as db:
        assert db.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM katyusha_events").fetchone()[0] == 1
    assert state.get("two") is None


def test_low_quota_rejected_before_grant(tmp_path):
    from wqtool.katyusha_bridge.planning import prepare
    from wqtool.simulation_queue import SimulationQueue
    client = FakeBrain()
    queue = SimulationQueue(tmp_path, client, "test")
    try:
        with queue.db:
            queue.db.execute("UPDATE throttle SET remaining='119'")
        with pytest.raises(ValueError, match="quota"):
            prepare(client, tmp_path, form(client))
        assert not client.posts
    finally:
        queue.close()



def test_real_app_navigation_and_readonly_view(tmp_path, monkeypatch):
    from app.main import app
    from app.brain import engine
    from fastapi.testclient import TestClient
    rt = Runtime.fixture(tmp_path, FakeBrain())
    rt.enabled = False
    monkeypatch.setattr(app.state, "memetic_runtime", rt, raising=False)
    monkeypatch.setattr(engine, "ui_session_status", lambda: {"ok": False})
    with TestClient(app, base_url="http://127.0.0.1") as api:
        assert api.get("/api/memetic/capabilities").status_code == 401
        monkeypatch.setattr(engine, "ui_session_status", lambda: {"ok": True})
        nav = api.get("/api/meta/nav").json()["nav"]
        assert any(item["path"] == "/memetic" for g in nav if g["group"] == "Regular" for item in g["items"])
        assert not api.get("/api/memetic/capabilities").json()["can_run"]
        assert api.post("/api/memetic/runs", json={}).status_code == 403
        assert not rt.client.posts and not rt.peer


def test_quota_change_before_group(tmp_path):
    from wqtool.simulation_queue import SimulationQueue, SimulationPaused
    client = FakeBrain()
    client.katyusha_regular = True
    queue = SimulationQueue(tmp_path, client, "quota")
    payload = client.simulation_payload("rank(fixture_a_001)", "USA", "TOP3000", 1, "INDUSTRY")
    try:
        queue.plan("f:terms", [payload], 1)
        with queue.db:
            queue.db.execute("UPDATE throttle SET remaining='0'")
        with pytest.raises(SimulationPaused):
            queue._post(queue._groups("f:terms")[0])
        assert not client.posts and queue._groups("f:terms")[0]["posts"] == 0
    finally:
        queue.close()

def m3_run(root, owner=ACCOUNT, linked=True):
    from wqtool.katyusha_bridge.planning import prepare
    plan = prepare(FakeBrain(), root, dict(form(FakeBrain()), rounds=2, mode="continuous"))
    assert plan["budget"]["alpha_per_cycle"] == 240 and plan["warnings"]
    state = RunStore(root)
    binding = dict(owner=owner, preview_id=owner, config_digest=plan["config_digest"]) if linked else None
    rid = state.enqueue(owner, **plan["manifest"], run_id="run-" + owner, katyusha_binding=binding)
    return state, rid


def test_m3_control_serializes_tabs_and_stop_boundary(tmp_path):
    with offline(tmp_path):
        store, rid = m3_run(tmp_path)
        command = store.apply_control
        args = ACCOUNT, rid, "first", 1, "pause"
        reply = command(*args)
        assert command(*args) == reply and reply["control_revision"] == 2
        for key, rev in (("other", 1), ("first", 2)):
            with pytest.raises(ValueError):
                command(ACCOUNT, rid, key, rev, "resume")
        with pytest.raises(LookupError):
            command(OTHER, rid, "other", 2, "resume")
        command(ACCOUNT, rid, "resume", 2, "resume")
        store.status(rid, "RUNNING")
        store.round_id(rid, 1, "a")
        store.complete_round(rid, 1)
        command(ACCOUNT, rid, "stop", 3, "stop_after_round")
        assert store.get(rid)["status"] == "CANCELLED"
        assert RunStore(tmp_path).apply_control(ACCOUNT, rid, "stop", 3, "stop_after_round")["target_ordinal"] == 1
        with pytest.raises(ValueError):
            command(ACCOUNT, rid, "again", 4, "resume")


def test_m3_ownership_and_visibility(tmp_path):
    from wqtool.campaign_progress import regular_view
    with offline(tmp_path):
        store, rid = m3_run(tmp_path, linked=False)
        _, other = m3_run(tmp_path, OTHER)
        assert regular_view(tmp_path, OTHER, rid) is None
        assert regular_view(tmp_path, ACCOUNT, other) is None
        args = ACCOUNT, rid, "handoff", 0, "handoff"
        with pytest.raises(ValueError):
            store.apply_control(*args)
        with runner_presence_lock(tmp_path, ACCOUNT), pytest.raises(TimeoutError):
            store.apply_control(*args, confirmed=True)
        store.apply_control(*args, confirmed=True)
        view = regular_view(tmp_path, ACCOUNT, rid)
        assert view["controller"] == "katyusha" and view["origin"] == "grand_order"
        assert view["control_revision"] == 1 and view["state"] == "PAUSED"
        assert view["progress"]["total"]["passed"] == 0
        assert store.binding(other)["controller"] == "katyusha"


def test_m3_zero_coverage_wait(tmp_path):
    from wqtool.run_service import _eligible_dataset, SimulationPaused
    with offline(tmp_path) as clock:
        store, rid = m3_run(tmp_path)
        store.clock = clock
        item = SimpleNamespace(niche={"datasets":["a","b"],"idx":0}, _fields=Mock(return_value=[]))
        for advance in (0, 299):
            clock.sleep(advance)
            with pytest.raises(SimulationPaused) as wait:
                _eligible_dataset(store, rid, item)
            assert wait.value.reason == "WAITING_COVERAGE" and wait.value.retry_at == clock()+300-advance
        assert item._fields.call_count == 2 and store.get(rid)["completed"] == 0
        clock.sleep(1)
        item._fields.return_value = ["valid"]
        assert _eligible_dataset(store, rid, item)[0] == "a"


def test_m3_missing_proof_cannot_pass():
    from wqtool.campaign_progress import _candidate_status
    alpha = dict(alpha_id="X", expr="rank(x)", payload_key="p", decay=0)
    assert _candidate_status(alpha, [dict(alpha, verdict="pass")], strict=settings("legacy")) != "pass"


def test_m3_restart_guard(tmp_path):
    with offline(tmp_path):
        rt = Runtime.fixture(tmp_path, FakeBrain())
        assert [rt.reserve_start(now=100+i) for i in range(5)] == [True]*4+[False]
        assert Runtime.fixture(tmp_path, FakeBrain()).reserve_start(now=699) is False
        assert rt.reserve_start(now=701)


def test_m3_reused_candidate_counts_pass_once_and_isolates_slots(tmp_path):
    from contextlib import closing
    from wqtool.notebook_app import Settings, worker_profile
    from wqtool.simulation_queue import SimulationQueue, digest
    from wqtool.campaign_progress import regular_view
    from wqtool.qualification import gate_map
    with offline(tmp_path) as clock:
        store, rid = m3_run(tmp_path)
        client = FakeBrain()
        manifest = json.loads(store.get(rid)["manifest"])
        profile, _ = worker_profile(ACCOUNT, Settings.from_saved(manifest["settings"]), manifest["datasets"])
        folder = tmp_path / profile
        folder.mkdir()
        item = client.simulation_payload("rank(fixture_a_001)", "USA", "TOP3000", 1, "INDUSTRY")
        with closing(SimulationQueue(tmp_path, client, profile, clock=clock, sleep=clock.sleep, reuse=True)) as q:
            for i in range(1,5):
                store.status(rid, "RUNNING")
                worker = store.round_id(rid, i, "fixture_a")
                store.phase(rid,i,"Seed 1: 1,000/20,000 · Seed 2: 2,001/20,000")
                alpha = q.execute(worker+":candidates", [item], 1)[0]
                row = dict(alpha["is"], alpha_id=alpha["id"], expr=item["regular"], payload_key=digest(item),
                           decay=0, verdict="pass", run_id=worker, sr_train=1.5, sr_test=1.8,
                           checks=gate_map(client.check(alpha["id"])))
                with (folder/"sims.jsonl").open("a",encoding="utf-8") as f:
                    f.write(json.dumps(row)+"\n")
                view = regular_view(tmp_path, ACCOUNT, rid)
                assert view["progress"]["seeds"][1]["done"] == 2001
                store.complete_round(rid, i)
            assert len(client.posts) == 1
            q.plan("foreign:terms", [dict(item,regular="rank(fixture_b_000)")], 1)
            q._post(q._groups("foreign:terms")[0])
            report = regular_view(tmp_path, ACCOUNT, rid)["progress"]
            assert [c["passed"] for c in report["cycles"]] == [1,1]
            assert report["total"]["passed"] == report["total"]["accepted"] == 1
            assert report["total"]["reused"] == 3
            assert report["account_slots"] == 1 and report["run_slots"] == 0
            assert not regular_view(tmp_path, OTHER, rid)


def test_m3_expiry_revokes_permissions_and_never_switches_owner(tmp_path, monkeypatch):
    from app.memetic import runtime
    from wqtool.simulation_queue import SimulationPaused
    with offline(tmp_path):
        rt = Runtime.fixture(tmp_path,FakeBrain())
        monkeypatch.setattr(runtime, "_runtime",rt)
        store, rid = m3_run(tmp_path)
        assert store.activate(rid, ACCOUNT) and runtime.regular_running()
        runtime.suspend_regular()
        assert store.get(rid)["status"] == "WAITING_AUTH"
        with pytest.raises(PermissionError):
            rt.verify()
        with pytest.raises(SimulationPaused):
            with store.send_permission(rid,1):
                pytest.fail("Expired session retained send permission")
        with pytest.raises(LookupError):
            store.apply_control(OTHER,rid,"r",1,"resume")
        assert not Runtime.fixture(tmp_path,FakeBrain()).recover_once()
        store.apply_control(ACCOUNT,rid,"r",1,"resume")
        assert store.activate(rid, ACCOUNT)
        store.apply_control(ACCOUNT,rid,"off",2,"stop_new")
        assert not Runtime.fixture(tmp_path,FakeBrain()).recover_once()
        assert store.get(rid)["status"] == "CANCELLED"


def test_m3_stop_new_keeps_receipt_only_and_blocks_next_group(tmp_path):
    from contextlib import closing
    from wqtool.notebook_app import Settings, worker_profile
    from wqtool.campaign_progress import regular_view
    from wqtool.simulation_queue import SimulationPaused, SimulationQueue
    with offline(tmp_path) as clock:
        store, rid = m3_run(tmp_path)
        store.clock = clock
        client = FakeBrain()
        assert store.activate(rid, ACCOUNT)
        wid = store.round_id(rid,1,"fixture_a")
        manifest = json.loads(store.get(rid)["manifest"])
        name, _ = worker_profile(ACCOUNT, Settings.from_saved(manifest["settings"]), manifest["datasets"])
        payloads = [client.simulation_payload(f"rank(fixture_a_{i:03d})","USA","TOP3000",1,"INDUSTRY") for i in range(2)]
        with closing(SimulationQueue(tmp_path, client, name, clock=clock, sleep=clock.sleep,
                                     permit=lambda: store.send_permission(rid,1))) as q:
            q.plan(wid+":terms", payloads, 1)
            first, second = q._groups(wid+":terms")
            q._post(first)
            before = regular_view(tmp_path,ACCOUNT,rid)["progress"]
            assert before["run_slots"] == before["account_slots"] == before["total"]["pending"] == 1
            store.apply_control(ACCOUNT,rid,"stop",1,"stop_new")
            with pytest.raises(SimulationPaused):
                q._post(second)
        store = RunStore(tmp_path, clock=clock)
        clock.sleep(5)
        assert not store.due_stopped_groups(ACCOUNT)
        assert store.due_stopped_groups(ACCOUNT, linked=True) == (first["id"],)
        with closing(SimulationQueue(tmp_path,client,name,clock=clock,sleep=clock.sleep)) as q:
            q.read_stopped_receipts(store.due_stopped_groups(ACCOUNT,linked=True))
            assert len(client.posts)==1 and q._groups(wid+":terms")[0]["receipt"]
        view = regular_view(tmp_path,ACCOUNT,rid)
        assert view["state"] == "CANCELLED" and not view["progress"]["total"]["pending"]
        assert view["progress"]["total"]["accepted"] == 1 and view["ordinal"] == 1


def test_m3_bad_handoff_and_changed_manifest(tmp_path):
    with offline(tmp_path):
        store, rid = m3_run(tmp_path,linked=False)
        with pytest.raises(ValueError):
            store.apply_control(ACCOUNT,rid,"bad",4,"handoff",True)
        store.round_id(rid,1,"fixture_a")
        with pytest.raises(ValueError,match="checkpoint"):
            store.apply_control(ACCOUNT,rid,"missing",0,"handoff",True)
        assert not store.binding(rid)
        with store.db(write=True) as db:
            db.execute("UPDATE runs SET digest='broken' WHERE id=?", (rid,))
        assert not katyusha_snapshot(tmp_path, ACCOUNT,rid)
        with pytest.raises(ValueError):
            store.apply_control(ACCOUNT,rid,"corrupt",0,"handoff",True)


def test_m3_legacy_peer_cannot_start(tmp_path):
    from app.memetic.protocol import VERSION
    rt = Runtime.fixture(tmp_path, FakeBrain())
    legacy = Mock()
    legacy.call.return_value = dict(version=VERSION, regular=True, offline=True, isolated=True)
    with pytest.raises(PermissionError):
        rt.check_peer(legacy)
    assert not rt.client.posts and not (tmp_path / "telegram_runs.sqlite").exists()

def test_m4_owner_intersection_and_old_run(tmp_path):
    from history_020 import historical
    from wqtool.result_reader import RegularResults
    from wqtool.katyusha_bridge.readonly import history
    with offline(tmp_path):
        rid = historical(tmp_path)
        historical(tmp_path,OTHER)
        assert len(history(tmp_path, ACCOUNT)["runs"]) == 1
        reader = RegularResults(tmp_path,ACCOUNT)
        scope = dict(run_id=rid,region="USA",universe="TOP3000",dataset="fixture_b",method="neworder",
                     date_from="2026-08-01",date_to="2026-08-01",status="corr_only")
        first = reader.page(scope,limit=1)
        assert (len(first["items"]),first["total"],first["unique_ids"],first["runs"]) == (1,2,2,1)
        assert reader.eligible(scope)==["a0","a1"]
        assert reader.page(dict(scope,universe="TOP1000"))["total"] == 0
        assert reader.page(dict(scope,dataset="fixture"))["total"] == 0
        assert reader.page(dict(scope,run_id="old-b"))["total"] == 0
        assert reader.detail("a0")["alpha_url"]=="https://platform.worldquantbrain.com/alpha/a0"
        assert reader.detail("a0")["H"] is None and reader.detail("a0")["run_id"]==rid
        assert reader.detail("a5")["pass_recorded"] and not reader.detail("a5")["submitted"]
        assert not reader.detail("a6")["pass_recorded"]
        assert not reader.detail("b0") and not reader.detail("a7")
        missing = [r for r in reader.page({})["items"] if r["alpha_id"] is None]
        assert len(missing)==1 and reader.detail(missing[0]["key"])["pending_reason"]
        assert not RunStore(tmp_path).binding(rid)


def test_m4_immutable_draft_and_owner(tmp_path):
    from app.memetic.drafts import Drafts
    from app.db.models import MemeticDraft
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.memetic.launch import Conflict
    engine = create_engine("sqlite:///"+str(tmp_path/"d.db"))
    MemeticDraft.__table__.create(engine)
    rt = Runtime.fixture(tmp_path,FakeBrain())
    drafts = Drafts(rt,sessionmaker(engine))
    draft = drafts.create(dict(source="data",target="memetic",market=dict(region="USA",universe="TOP3000",delay=1),
                               datasets=["fixture_a"],fields=[["fixture_a","fixture_a_000"]]))
    newer = drafts.create(dict(previous=draft["draft_id"],revision=1,fields=[]))
    assert newer["revision"]==2 and newer["fields"]==[]
    assert drafts.read(draft["draft_id"])["fields"]==draft["fields"]
    other = Drafts(Runtime.fixture(tmp_path,FakeBrain(OTHER)),sessionmaker(engine))
    with pytest.raises(LookupError):
        other.read(draft["draft_id"])
    with pytest.raises(Conflict):
        drafts.create(dict(previous=draft["draft_id"],revision=1,fields=[]))
    with pytest.raises(ValueError):
        drafts.create(dict(source="data",target="evolution",market=draft["market"],fields=[],datasets=["fixture_a"]))
    assert not rt.client.posts
    engine.dispose()

def test_m4_late_submitted_and_neworder(tmp_path):
    from history_020 import historical
    from wqtool.result_reader import RegularResults
    from wqtool.submission_store import SubmissionStore
    from wqtool.simulation_queue import TIMED_OUT
    from contextlib import closing
    import sqlite3
    with offline(tmp_path):
        historical(tmp_path)
        reader=RegularResults(tmp_path,ACCOUNT)
        row=reader.detail("a0")
        assert row["eligible"]
        SubmissionStore(tmp_path).record_history(ACCOUNT,{"a1":1785513600},1785513601)
        assert reader.page({"status":"submitted"})["unique_ids"]==1
        assert reader.eligible({})==["a0"]
        with closing(sqlite3.connect(reader.path)) as db, db:
            db.execute("UPDATE groups SET phase=replace(phase,':candidates',':research-candidates')")
        assert reader.eligible({"phase":"candidates"})==["a0"]
        with closing(sqlite3.connect(reader.path)) as db, db:
            db.execute("""INSERT INTO simulation_outcomes(group_id,fingerprint,state)
                          SELECT group_id,fingerprint,? FROM children WHERE alpha_id='a0'""",(TIMED_OUT,))
            db.execute("""INSERT INTO simulation_late_children(group_id,native_id,alpha_id,fingerprint,result)
                          SELECT group_id,native_id,alpha_id,fingerprint,result FROM children WHERE alpha_id='a0'""")
        late=reader.detail(row["key"])
        assert late["late"] and late["pending_reason"]==TIMED_OUT
        assert not late["pass_recorded"] and not reader.eligible({})
        assert reader.page({"status":"late"})["total"]==1
        assert reader.page({"status":"pass"})["total"]==1


@pytest.mark.parametrize("case", ["settings","changed","wrong_owner","web_only","expiry","revocation","session_changed"])
def test_m5_security(tmp_path,case,monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "tools"))
    from telegram_020_lab import scenario
    report=scenario(tmp_path,case)
    assert report["case"]==case and report["leaks"]==0
    if case=="settings":
        assert report["on_open"]==0 and report["masked"]
    elif case=="web_only":
        assert report["resumed"]==1
    elif case=="wrong_owner":
        assert report["resumed"]==0
    elif case=="changed":
        assert report["state"]=="RELINK_REQUIRED"


@pytest.mark.parametrize("invalid",["missing","user","chat","account"])
def test_m5_source_must_remain_private_and_owned(tmp_path,monkeypatch,invalid):
    monkeypatch.syspath_prepend(str(REPO / "tools"))
    from telegram_020_lab import Lab
    with offline(tmp_path) as clock:
        lab=Lab(tmp_path,clock)
        before=lab.mail.attempts
        if invalid=="missing":
            lab.service.source=lambda: (_ for _ in ()).throw(FileNotFoundError())
        elif invalid=="account":
            lab.config["account"]=OTHER
        else:
            lab.config[invalid]+=1
        status=lab.service.status()
        assert not status["available"] and not status["linked"]
        assert status["state"]=="RELINK_REQUIRED" and not status["masked_recipient"]
        assert not lab.service.control()
        lab.service.flush()
        assert lab.mail.attempts==before


def test_m5_restore_without_another_login(tmp_path,monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "tools"))
    from telegram_020_lab import Lab
    with offline(tmp_path) as clock:
        lab=Lab(tmp_path,clock)
        lab.wait()
        lab.login.owner=ACCOUNT
        assert lab.act("Bắt đầu xác thực")["state"]=="done"
        assert not lab.login.calls and lab.resumed==1 and not lab.client.posts


@pytest.mark.parametrize("path",["web","telegram","cancel"])
def test_m5_shared_coordinator_through_runtime(tmp_path,monkeypatch,path):
    from app.memetic import runtime,auth
    from app.core.jobs import jobs
    from app.brain import engine
    from app.memetic.protocol import _json,encode
    import time
    monkeypatch.syspath_prepend(str(REPO / "tools"))
    from telegram_020_lab import Lab
    with offline(tmp_path) as clock:
        clock.tick=time.time()
        lab=Lab(tmp_path,clock)
        lab.wait()
        rt=Runtime.fixture(tmp_path,lab.client)
        rt.offline=False  # exercise tick with synthetic transport, no subprocess permitted
        monkeypatch.setattr(rt,"_open",lambda:pytest.fail("No runner in this fixture"))
        monkeypatch.setattr(runtime,"_runtime",rt)
        monkeypatch.setattr(jobs,"list_recent",lambda n:[])
        monkeypatch.setattr(engine,"accept_authenticated_session",lambda *a,**kw:None)
        for name in ("begin","complete","discard","current","restore"):
            monkeypatch.setattr(auth.StudioLogin,name,staticmethod(getattr(lab.login,name)))
        def pipe(operation,body,**kw):
            if operation=="control":
                assert path=="cancel" and body["action"]=="stop_new"
                return lab.store.apply_control(ACCOUNT,**body)
            assert operation=="telegram"
            return _json(encode(lab.service.dispatch(_json(encode(body)))))
        rt.peer=SimpleNamespace(closed=False,call=pipe)
        def control(operation,body):
            assert operation=="control" and body["run_id"]==lab.rid
            assert body["action"]=="resume"
            return lab.store.apply_control(ACCOUNT,**body)
        monkeypatch.setattr(runtime,"current_runtime",lambda:SimpleNamespace(scope=rt.scope,call=control))
        lab.tap("Bắt đầu xác thực")
        auth.tick(rt)
        assert rt.revoked.is_set() and lab.login.calls==1 and lab.waiting()
        assert auth.web_login("begin")["url"]==lab.login.link and lab.login.calls==1
        if path=="cancel":
            lab.tap("Hủy")
            auth.tick(rt)
            assert lab.waiting()
            lab.tap("Xác nhận hủy")
            auth.tick(rt)
            assert lab.store.get(lab.rid)["status"]=="CANCELLED" and not lab.client.posts
            return
        lab.login.ok=True
        lab.tap("Authenticated")
        if path=="web":
            assert auth.web_login("verify")["state"]=="done"
        auth.tick(rt)
        assert lab.store.get(lab.rid)["status"]=="READY" and not lab.client.posts
        with lab.store.db() as db:
            assert db.execute("SELECT count(*) FROM katyusha_commands WHERE action='resume'").fetchone()[0]==1


def test_m5_unknown_card_is_only_replaced_on_explicit_request(tmp_path,monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "tools"))
    from telegram_020_lab import Lab
    with offline(tmp_path) as clock:
        lab=Lab(tmp_path,clock)
        lab.wait()
        lab.mail.fail="lost"
        assert lab.act("Bắt đầu xác thực")["state"]=="biometrics"
        lab.mail.fail=None
        before=lab.mail.attempts
        clock.sleep(31)
        assert lab.service.flush() is None and lab.mail.attempts==before
        lab.status()
        assert lab.login.calls==1 and "url" not in json.dumps(lab.mail.sent[-1])
        assert lab.act("Bắt đầu xác thực")["state"]=="biometrics"
        assert lab.login.calls==2 and lab.waiting() and not lab.client.posts

