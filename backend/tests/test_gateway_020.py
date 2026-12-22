"""Offline T011 / T012 / T024 boundary tests. All account state is temporary."""
from contextlib import closing
from functools import partial
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.memetic.gateway import Gateway, _digest, borrowed_client, check_reservation, simulation_permit


@pytest.fixture
def rig(tmp_path, monkeypatch):
    backend_dir = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(backend_dir / "vendor"))
    monkeypatch.syspath_prepend(str(backend_dir / "tests"))
    import fixtures_020 as fake
    from wqtool import simulation_queue as queue, run_service
    from wqtool.katyusha_bridge.client import RemoteClient
    with fake.offline(tmp_path) as clock:
        brain = fake.FakeBrain()
        gateway = Gateway(brain, brain.account, 4, authorize=partial(check_reservation, tmp_path, brain.account))
        peer = SimpleNamespace(call=lambda op, body, timeout: json.loads(
            json.dumps(gateway(op, body), allow_nan=False)))
        remote = RemoteClient(peer, brain.account, 4, run_id="test-run")
        yield SimpleNamespace(root=tmp_path, brain=brain, remote=remote, clock=clock, gateway=gateway,
                              queue=queue, state=run_service.RunStore(tmp_path), run_service=run_service)


def _payload(rig, expr="rank(close)"):
    return rig.remote.simulation_payload(expr, "USA", "TOP3000", 1, "INDUSTRY", decay=3)


def _reserve(rig, *, controller="katyusha"):
    owner, run = rig.brain.account, rig.remote.run_id
    rig.state.enqueue(owner, {"rounds": 1, "seeds": 1}, [], run_id=run)
    rig.state.status(run, "RUNNING")
    round_id = rig.state.round_id(run, 1, "fixture_a")
    with rig.state.db(write=True) as db:
        db.execute("INSERT INTO katyusha_runs(run_id,preview_id,owner,origin,controller,"
                   "schema_version,config_digest,control_revision) VALUES (?,?,?,?,?,?,?,?)",
                   (run, "preview", owner, "katyusha", controller, 1, rig.state.get(run)["digest"], 1))
    q = rig.queue.SimulationQueue(rig.root, rig.remote, "profile", clock=rig.clock,
                                  sleep=rig.clock.sleep, run_rounds=[round_id])
    phase = round_id + ":terms"
    q.plan(phase, [_payload(rig)], 1)
    return q, q._groups(phase)[0]


def test_borrowed_session_cannot_be_closed():
    session, ace = Mock(), Mock()
    client = borrowed_client(session, ace, "verified")
    client.close()
    assert session.mock_calls == []
    assert client.account == "verified"


def test_preview_allows_reading_catalog_but_not_posting(rig):
    cli = rig.remote
    cli.run_id = ""
    args = ("USA", "TOP3000", 1)
    assert cli.settings_catalog() == rig.brain.settings_catalog()
    assert cli.datasets(*args) == rig.brain.datasets(*args)
    assert cli.fields("fixture_a", *args) == rig.brain.fields("fixture_a", *args)
    assert cli.regular_operators() == rig.brain.regular_operators()
    assert cli.active() == rig.brain.active()
    assert _payload(rig)["settings"]["nanHandling"] == "ON"
    with pytest.raises((RuntimeError, ValueError)):
        cli.post_reserved([_payload(rig)], group_id="f" * 64, attempt=1, payload_digest="0" * 64)
    for url in ("https://example.org/simulations/abc", "/simulations/abc?cookie=a", "/alphas/test/submit"):
        with pytest.raises(ValueError):
            cli.bounded_get(url, rig.clock() + 5, rig.clock)
    assert not rig.brain.posts


def test_session_or_controller_change_and_bad_operation_fail_closed(rig):
    gateway = rig.gateway
    body = dict(account_scope=rig.brain.account, session_epoch=4, controller_revision=1,
                run_id=rig.remote.run_id, args={})
    for changed in (dict(account_scope="other"), dict(session_epoch=3), dict(controller_revision=2)):
        assert gateway("brain.settings", body | changed).get("error")
    assert gateway("brain.submit", body).get("error")
    assert gateway("brain.poll", body | {"args": {"url": "https://example.org/"}}).get("error")
    old = Gateway(rig.brain, rig.brain.account, 4, authorize=lambda *_: True,
                  current_scope=lambda: (rig.brain.account, 5))
    assert old("brain.settings", body).get("error")
    assert not rig.brain.posts


def test_reads_headers_and_daily_pnl_round_trip(rig):
    from wqtool.client import parse_pnl
    q, row = _reserve(rig)
    with closing(q):
        original = rig.brain.post_simulations

        def send(items):
            response = original(items)
            response.headers.update({"Set-Cookie": "DO_NOT_COPY", "X-Ratelimit-Remaining": "19"})
            return response

        rig.brain.post_simulations = send
        assert q._post(row)
        saved = q._groups(row["phase"])[0]
        assert saved["status"] == "polling" and saved["due"] == rig.clock() + 1
        assert q.db.execute("SELECT remaining FROM throttle").fetchone()[0] == "19"
        cli = rig.remote
        aid = cli.simulation_status(saved["receipt"]).json()["alpha"]
        assert cli.alpha_result(aid) == rig.brain.alpha_result(aid)
        assert cli.check(aid) == rig.brain.check(aid)
        assert cli.pnl_status(aid, rig.clock(), rig.clock) is None
        raw = cli.pnl_status(aid, rig.clock() + 2, rig.clock)
        days, daily = parse_pnl(raw.json())
        expected_days, expected_daily = cli.pnl(aid)
        assert expected_days == days and (daily == expected_daily).all()
        assert len(rig.brain.posts) == 1


@pytest.mark.parametrize("fault", ["digest", "attempt", "owner", "kind", "group", "stopped", "controller"])
def test_bad_reservation_denied_before_transport(rig, fault):
    q, row = _reserve(rig, controller="other" if fault == "controller" else "katyusha")
    with closing(q):
        with q.db:
            q.db.execute("UPDATE groups SET status='sending', posts=1")
        payloads = json.loads(row["payloads"])
        if fault == "kind":
            payloads[0]["type"] = "SUPER"
        if fault == "owner":
            rig.remote.account = "other"
        if fault == "stopped":
            rig.state.status(rig.remote.run_id, "CANCELLED")
        with pytest.raises((RuntimeError, ValueError)):
            rig.remote.post_reserved(payloads, group_id="f"*64 if fault == "group" else row["id"],
                                     attempt=2 if fault == "attempt" else 1,
                                     payload_digest="0"*64 if fault == "digest" else rig.queue.digest(payloads))
        assert not rig.brain.posts


def test_lost_reply_is_not_a_rejected_post_or_replayable_after_restart(rig):
    q, row = _reserve(rig)
    with closing(q):
        original = rig.brain.post_simulations

        def disconnected(items):
            original(items)
            raise TimeoutError("DO_NOT_COPY")

        rig.brain.post_simulations = disconnected
        assert q._post(row)
        saved = q._groups(row["phase"])[0]
        assert saved["status"] == "reconcile" and saved["posts"] == 1
        assert "DO_NOT_COPY" not in saved["note"]
        # Even a crash before 'reconcile' was persisted must not free this attempt.
        with q.db:
            q.db.execute("UPDATE groups SET status='sending'")
        assert not check_reservation(rig.root, rig.brain.account, rig.remote.run_id, row["id"],
                                     1, rig.queue.digest(json.loads(row["payloads"])))
        assert len(rig.brain.posts) == 1


def test_native_and_memetic_do_not_share_account_slot(rig):
    account, root = rig.brain.account, rig.root
    with rig.run_service.account_lock(root, account), pytest.raises(RuntimeError):
        with simulation_permit(root, account):
            pytest.fail("notebook lock ignored")
    q, row = _reserve(rig)
    with closing(q):
        with pytest.raises(RuntimeError), simulation_permit(root, account):
            pytest.fail("RUNNING ignored")
        rig.state.status(rig.remote.run_id, "CANCELLED")
        with q.db:
            q.db.execute("UPDATE groups SET status='reconcile' WHERE id=?", (row["id"],))
        with pytest.raises(RuntimeError), simulation_permit(root, account):
            pytest.fail("unresolved attempt ignored")
        with simulation_permit(root, "other"):
            pass

def test_quarantined_native_singleton_cannot_be_replayed_in_another_batch(tmp_path):
    old = {"type": "REGULAR", "regular": "rank(close)"}
    fresh = {"type": "REGULAR", "regular": "rank(open)"}
    account, session = "verified", object()
    with simulation_permit(tmp_path, account) as issue:
        directory = issue.directory
    directory.mkdir()
    digest = _digest([old])
    pending = directory / f"{digest}.pending"
    pending.touch()
    with pytest.raises(RuntimeError, match="require reconciliation"), simulation_permit(tmp_path, account):
        pytest.fail("unresolved pending marker ignored")

    archived = pending.with_suffix(".unverified-single")
    review = pending.with_suffix(".quarantine-approved.json")
    evidence = dict(outcome="unverified", batch_size=1, fingerprint=digest,
                    marker_mtime_ns=pending.stat().st_mtime_ns)
    review.write_text(json.dumps(evidence | {"marker_mtime_ns": 0}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="require reconciliation"), simulation_permit(tmp_path, account):
        pytest.fail("review of a different marker ignored")
    review.write_text(json.dumps(evidence), encoding="utf-8")
    submit = Mock(return_value=[{"alpha_id": "fresh-result"}])
    with simulation_permit(tmp_path, account) as issue:
        for batch in ([old], [fresh, old]):
            with pytest.raises(RuntimeError, match="BRAIN outcome is unverified"):
                issue(submit, session, batch)
        submit.assert_not_called()
        assert issue(submit, session, [fresh]) == [{"alpha_id": "fresh-result"}]
    submit.assert_called_once_with(session, [fresh])
    assert set(directory.iterdir()) == {archived, review}
    assert archived.stat().st_mtime_ns == evidence["marker_mtime_ns"]


def test_m4_recheck_only_uses_one_get_from_borrowed_session(monkeypatch):
    import requests
    from requests import Response
    transport=[]
    def send(self,prepared,**kw):
        assert not kw["allow_redirects"]
        transport.append((prepared.method,prepared.url))
        fake=Response()
        fake.status_code=429
        fake.headers["Retry-After"]="91"
        return fake
    monkeypatch.setattr(requests.Session,"send",send)
    with requests.Session() as session:
        session.trust_env=False
        client=borrowed_client(session,Mock(),"verified")
        assert client.recheck("a0").headers["Retry-After"]=="91"
        client.close()
    assert transport==[("GET","https://api.worldquantbrain.com/alphas/a0/check")]


def test_m4_jobs_only_exposes_matching_live_regular_run(rig):
    from app.memetic.runtime import Runtime, regular_job
    from fixtures_020 import FakeBrain,OTHER
    rt=Runtime.fixture(rig.root,rig.brain)
    assert regular_job(rt) is None
    rid=rig.state.enqueue(rig.brain.account,{"seeds":10,"rounds":1},[])
    assert regular_job(rt)["run_id"]==rid
    assert regular_job(Runtime.fixture(rig.root,FakeBrain(OTHER))) is None
    rig.state.status(rid,"COMPLETED")
    assert regular_job(rt) is None
    assert not rig.brain.posts

