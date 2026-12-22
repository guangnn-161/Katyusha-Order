"""Regular-only bridge entry point. The original worker owns files, locks and queue."""
from __future__ import annotations

from contextlib import ExitStack, closing
import sqlite3
import json
from pathlib import Path
import sys
from threading import Event, Lock, Thread
import time
from uuid import uuid4


def serve(project):
    boot = json.loads(sys.stdin.buffer.readline(4096))
    offline = boot["offline"] is True
    with ExitStack() as stack:
        if offline:
            from app.memetic.offline import guard
            lab = Path(boot["lab"]).resolve(strict=True)
            guard(lab)
            root = (lab / boot["folder"]).resolve()
            if root.parent != lab:
                raise PermissionError
            sys.path.insert(0, str(project / "backend" / "tests"))
            from fixtures_020 import offline as isolated
            clock = stack.enter_context(isolated(root))
        else:
            from ..worker import RUNS
            root, clock = RUNS, time.time

        from .transport import connect
        from .client import RemoteClient
        from app.memetic.protocol import VERSION
        from .. import run_service as runs
        from .. import worker
        from ..client import BrainRateLimited, SessionGone
        from .planning import InsufficientQuota

        if offline:
            # Give fake-clock deadlines and observation stamps a common time base.
            clock.tick = time.time()
        if worker.RUNS.resolve() != root.resolve():
            raise PermissionError
        ready, stop = Event(), Event()
        serial = Lock()
        workers = []
        review_lock = Lock()
        service = None
        bot_service = None
        bot_lock = Lock()

        def telegram(body):
            nonlocal bot_service
            from .telegram import BotService
            with bot_lock:
                if bot_service is None:
                    state=runs.RunStore(root,clock=clock)
                    kwargs={}
                    if offline:
                        from fixtures_020 import telegram_fixture
                        kwargs=telegram_fixture(root,account)
                    bot_service=BotService(state,account,epoch=peer.session_epoch,**kwargs)
                    stack.callback(bot_service.close)
                if body["op"]=="activate":
                    if not offline and bot_service.status()["linked"]:
                        bot_service.start()
                    return {}
                result=bot_service.dispatch(body)
                if offline and body["op"]=="test" and "test_id" in result:
                    bot_service.flush()
                    result.update(bot_service.status())
                if not offline and body["op"] not in ("status","clear") and bot_service.bound() and bot_service.status()["linked"]:
                    bot_service.start()
                return result

        def activate_notifications():
            # Read-only calls (including opening Settings) must not drain the outbox.
            if offline or boot.get("telegram") is not True or bot_service and bot_service.threads:
                return
            try:
                if (root/"telegram_runs.sqlite").is_file():
                    with closing(sqlite3.connect(root/"telegram_runs.sqlite")) as db:
                        linked=db.execute("SELECT 1 FROM kt_bot WHERE owner=? AND state='LINKED'",(account,)).fetchone()
                    if linked:
                        telegram({"op":"activate"})
            except Exception:
                pass  # Bot failures never stop Regular work.

        def dispatch(operation, body):
            nonlocal service
            if not ready.wait(10) or peer.closed:
                raise ConnectionError
            if operation == "capabilities":
                return dict(version=VERSION, continuous=True, regular=True, offline=offline, isolated=offline)
            if operation == "status":
                from ..campaign_progress import regular_view
                if not body.get("run_id"):
                    return {"run": runs.katyusha_snapshot(root, account)}
                view = regular_view(root, account, body["run_id"])
                if view and view["controller"] == "katyusha" and view["state"] in runs.ACTIVE:
                    view["owner_health"] = ("running" if any(t.is_alive() and t.name == body["run_id"]
                                                              for t in workers) else "saved")
                if view and offline:
                    view["observed_at"] = clock()
                return {"run": view}
            if operation=="telegram":
                try:
                    return telegram(body)
                except Exception:
                    return {"failure":"bot_unavailable"}
            if operation == "shutdown":
                stop.set()
                return {}
            if operation in ("start", "recover", "control"):
                activate_notifications()
            remote = RemoteClient(peer, account, peer.session_epoch)
            if operation in ("results","rechecks"):
                from ..alpha_recheck import RecheckService
                with review_lock:
                    if service is None:
                        service = RecheckService(root, remote, clock=clock)
                        stack.callback(service.job.close)
                        if offline:
                            service.job._wait = clock.sleep
                    try:
                        if operation=="results":
                            if "probe_key" in body:
                                return {"items": service.reader.probe_seeds(body["probe_key"])}
                            if "key" in body:
                                return {"item":service.reader.detail(body["key"])}
                            return service.reader.page(**body)
                        action=body["operation"]
                        if action=="preview":
                            return service.preview(body["filters"])
                        if action=="confirm":
                            return service.confirm(body["preview_id"],body["digest"])
                        if action=="status":
                            return service.status(body["id"])
                        if action=="command":
                            return service.command(body["id"],body["action"],body["command_id"])
                        return {"failure":"invalid_config"}
                    except LookupError:
                        return {"failure":"missing"}
                    except (ValueError,TypeError,runs.Timeout):
                        return {"failure":"invalid_config" if operation=="results" or body.get("operation")=="preview"
                                else "changed"}
            try:
                if operation in ("control", "recover"):
                    with serial:
                        rid = remote.run_id = body["run_id"]
                        state = runs.RunStore(root, clock=clock)
                        row = state.get(rid)
                        if not row or row["account"] != account:
                            return {"failure":"missing"}
                        if operation == "control":
                            try:
                                reply = state.apply_control(account, **body)
                            except ValueError:
                                return {"failure":"conflict"}
                            if body["action"] == "stop_new" and state.due_stopped_groups(
                                    account, linked=True, include_future=True):
                                _launch(state, remote, workers, offline)
                            if body["action"] != "resume":
                                return reply
                        else:
                            reply = {"run_id":rid}
                        row = state.get(rid)
                        binding = state.binding(rid)
                        if not binding or binding["owner"] != account or binding["controller"] != "katyusha":
                            return {"failure":"conflict"}
                        if row["status"] in ("READY", "RUNNING") or (row["status"]=="PAUSED" and row["due"]):
                            _launch(state, remote, workers, offline)
                        return reply
                if operation == "probe_test" and offline:
                    with serial:
                        try:
                            return _probe_test(root, clock, remote)
                        except Exception:
                            if not peer.closed:
                                import traceback
                                traceback.print_exc()
                            raise
                from .planning import catalog, prepare
                if operation == "catalog":
                    return catalog(remote, **body)
                if operation == "preview":
                    return prepare(remote, root, body, offline=offline)
                if operation == "start":
                    with serial:
                        return _start(root, clock, remote, body, workers, offline)
            except (BrainRateLimited, InsufficientQuota):
                return {"failure": "rate_limited"}
            except SessionGone as exc:
                return {"failure": "forbidden" if exc.status == 403 else "session_required"}
            except (KeyError, TypeError, ValueError):
                return {"failure": "invalid_config"}
            except PermissionError:
                return {"failure": "forbidden"}
            except (runs.Timeout, runs.TelegramRunActive, runs.SimulationPaused):
                return {"failure": "busy"}
            raise ValueError("Unrecognized operation")

        peer = connect(boot["address"], boot["secret"], boot["parent_pid"], dispatch)
        stack.callback(peer.close)
        account = peer.account_scope
        if not account or (offline and account not in {"fixture-owner-a", "fixture-owner-b"}):
            raise PermissionError
        ready.set()
        while not peer.closed and not stop.wait(.1):
            pass
        with serial:  # allow an in-flight command to commit its local evidence
            pass
        for thread in workers:
            thread.join()


def _probe_test(root, clock, client):
    """Exercise the real durable send path with one fixture and a severed reply."""
    from dataclasses import asdict
    from fixtures_020 import available, settings
    from .. import run_service as runs
    state = runs.RunStore(root, clock=clock)
    owner = client.account
    run_id = client.run_id = uuid4().hex
    config, datasets = asdict(settings("legacy")), available()
    digest = runs.fingerprint(json.dumps(dict(settings=config, datasets=datasets), sort_keys=True))
    state.enqueue(owner, config, datasets, run_id=run_id, katyusha_binding=dict(
        owner=owner, preview_id=uuid4().hex, config_digest=digest))
    state.status(run_id, "RUNNING")
    worker_id = state.round_id(run_id, 1, datasets[0][0], require_running=True)
    with runs.runner_presence_lock(root, owner), runs.account_lock(root, owner):
        queue = runs.SimulationQueue(root, client, "fixture", slots=1, clock=clock, sleep=clock.sleep,
                                     permit=lambda: state.send_permission(run_id, 1))
        try:
            p = client.simulation_payload("rank(fixture_a_000)", "USA", "TOP3000", 1, "INDUSTRY")
            queue.execute(worker_id + ":terms", [p], 1)
        finally:
            queue.close()
            state.status(run_id, "PAUSED", detail="NEEDS_RECONCILIATION")
    return {"run_id": run_id}



def _start(root, clock, client, body, workers, offline):
    from .. import notebook_app, run_service as runs
    from .planning import prepare
    from ..benchmark_native import native_pending

    run_id, preview_id = body["run_id"], body["preview_id"]
    owner = client.account
    if (body.get("expires_at", 0) <= time.time() or not run_id or not preview_id):
        return {"failure": "expired"}
    plan = prepare(client, root, body["draft"], offline=offline)
    if json.loads(json.dumps(plan)) != body["plan"]:
        return {"failure": "changed"}
    client.run_id = run_id
    manifest = plan["manifest"]
    config = notebook_app.Settings.from_saved(manifest["settings"])
    name, _ = notebook_app.worker_profile(owner, config, manifest["datasets"])
    profile = root / name
    pending = profile / "round_pending.json"
    if pending.is_file():
        saved = profile / "state.json"
        completed = json.loads(saved.read_text(encoding="utf-8")).get("completed_run") if saved.exists() else None
        if not completed or json.loads(pending.read_text(encoding="utf-8"))["id"] != completed:
            return {"failure": "checkpoint"}
    if native_pending(owner):
        return {"failure": "busy"}
    if offline and not profile.exists() and not config.field_scope:
        from fixtures_020 import seed_store, available
        if [tuple(row) for row in manifest["datasets"]] == available():
            seed_store(root, config, client)

    state = runs.RunStore(root, clock=clock)
    def admit():
        if body["expires_at"] <= time.time() or client.peer.closed:
            return "expired"
        if state.get(run_id) is not None:
            return "confirming"
        state.enqueue(owner, **manifest, run_id=run_id, katyusha_binding=dict(
            preview_id=preview_id, owner=owner, config_digest=plan["config_digest"]))

    return _launch(state, client, workers, offline, admit)


def _launch(state, client, workers, offline, admit=None):
    from .. import run_service as runs
    rid, owner = client.run_id, client.account
    workers[:] = [t for t in workers if t.is_alive()]
    if any(t.name == rid for t in workers):
        return {"run_id":rid, "status":state.get(rid)["status"]}
    done, result = Event(), {}

    def work():
        try:
            with runs.runner_presence_lock(state.path.parent, owner):
                failure = admit() if admit else None
                if failure:
                    result.update(failure=failure)
                    return
                result.update(run_id=rid, status=state.get(rid)["status"])
                done.set()
                _drive(state, client, offline)
        except (runs.Timeout, runs.TelegramRunActive):
            result.update(failure="busy")
        finally:
            done.set()

    thread = Thread(target=work, name=rid, daemon=False)
    workers.append(thread)
    thread.start()
    if not done.wait(15) or not result:
        raise RuntimeError("Unknown enqueue outcome")
    return result


def _drive(state, client, offline):
    from .. import run_service as runs
    owner, rid, root = client.account, client.run_id, state.path.parent
    clock = state.clock

    def sleep(seconds):
        if offline:
            clock.sleep(seconds)
        else:
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                if client.peer.closed or state.get(rid)["status"] != "RUNNING":
                    raise runs.SimulationPaused("Paused", reason="STOPPED")
                time.sleep(max(0, min(.5, end-time.monotonic())))

    while not client.peer.closed:
        try:
            row = state.get(rid)
            if not row or row["account"] != owner:
                return
            if row["status"] not in runs.ACTIVE:
                # Final state never takes a new POST permit. Only poll acknowledged receipts.
                if (row["status"] != "CANCELLED" or state.current(owner)
                        or not state.due_stopped_groups(owner, linked=True, include_future=True)):
                    return
                due = state.due_stopped_groups(owner, linked=True)
                if due:
                    with runs.account_lock(root, owner), closing(
                            runs.SimulationQueue(root, client, "", clock=clock)) as queue:
                        queue.read_stopped_receipts(due)
                if offline:
                    clock.sleep(5)
                time.sleep(.2 if offline else 3)
                continue
            if row["status"] == "WAITING_AUTH" or (row["status"] == "PAUSED" and
                                                  (not row["due"] or row["due"] > clock())):
                time.sleep(.25 if offline else 1)
                if offline and row["due"]:
                    clock.sleep(min(30, max(0, row["due"]-clock())))
                continue
            if not state.activate(rid, owner):
                if state.get(rid)["status"] in ("RUNNING", "READY"):
                    state.defer(rid, "NEEDS_RECONCILIATION")
                continue
            runs.worker_step(state, state.get(rid), client, sleep=sleep)
        except runs.SessionGone as error:
            state.defer(rid, "ACCESS_BLOCKED" if error.status == 403 else "SESSION_REQUIRED")
            if row["status"] not in runs.ACTIVE:
                return
        except runs.SimulationPaused as error:
            if error.reason != "STOPPED":
                state.defer(rid, error.reason, error.retry_at)
        except runs.BrainUnavailable:
            if not client.peer.closed:
                state.defer(rid, "WAITING_NETWORK", clock()+runs.COOLDOWN)
        except sqlite3.OperationalError as error:
            if runs.sqlite_lock_code(error) is None:
                state.defer(rid, "NEEDS_RECONCILIATION")
                return
            try:
                state.defer(rid, "LOCAL_SQLITE_BUSY", clock()+runs.LOCAL_SQLITE_RETRY_SECONDS)
            except sqlite3.OperationalError:
                time.sleep(1)
        except runs.Timeout:
            time.sleep(.5)
        except Exception:
            state.defer(rid, "NEEDS_RECONCILIATION")
            if offline:
                import traceback
                traceback.print_exc()
            if row["status"] not in runs.ACTIVE:
                return
