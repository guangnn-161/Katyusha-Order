"""A single local peer per verified session. No service startup on status queries."""
from __future__ import annotations

import atexit
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sqlite3
import sys
import threading
import time

from app.ops_center.jobs import JobCenterError, resolve_dispatch

from .bridge import PipeServer
from .gateway import Gateway, borrowed_client, check_reservation
from .identity import AccountScope, BACKEND, GO, epoch, grand_root, verified_session, windows_sid
from .protocol import VERSION


def grand_order():
    source = BACKEND / "vendor"
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))
    from wqtool.katyusha_bridge import readonly
    if not Path(readonly.__file__).resolve().is_relative_to(source.resolve()):
        raise RuntimeError("Unexpected Memetic worker package")
    return readonly


def _reserved(root, owner):
    path = root / "telegram_runs.sqlite"
    if not path.is_file():
        return False
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    try:
        return db.execute("SELECT 1 FROM runs WHERE account=? AND status IN "
                          "('READY','RUNNING','WAITING_AUTH','PAUSED')", (owner,)).fetchone() is not None
    finally:
        db.close()


def _presence(root, owner):
    path = root / ("telegram_presence_" + hashlib.sha256(owner.encode()).hexdigest()[:16] + ".lock")
    if not path.exists():
        return False
    try:
        import msvcrt
        with path.open("r+b") as handle:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return False
    except (ImportError, OSError):
        return True


class _DispatchGateway(Gateway):
    def __init__(self, *args, dispatch_resolver, **kwargs):
        super().__init__(*args, **kwargs)
        self.dispatch_resolver = dispatch_resolver

    def _handle(self, op, run_id, args):
        handle = super()._handle
        if op != "post_group":
            return handle(op, run_id, args)
        dispatch = resolve_dispatch(self.dispatch_resolver, {"run_id": run_id, **args})
        if dispatch.scope.account_id != self.account:
            raise JobCenterError("AUTH_REQUIRED", "The Memetic attempt belongs to another account.")
        payloads = args["payloads"]
        payload = payloads[0] if len(payloads) == 1 else payloads
        return dispatch.send("MEMETIC", payload, lambda: handle(op, run_id, args))


class Runtime:
    def __init__(self, scope, root, client, *, enabled, offline=False, current_scope=None, dispatch_resolver=None):
        self.scope, self.root, self.client = scope, Path(root), client
        self.offline, self.enabled = offline, enabled
        self.current_scope = current_scope or (lambda: (scope.account, scope.session_epoch))
        self.dispatch_resolver = dispatch_resolver
        self.python = Path(sys.executable)
        self.peer = self.process = None
        self.lock = threading.RLock()
        self.revoked = threading.Event()
        self.monitor_stop = threading.Event()
        self.watching = False
        self.recovery_limited = False
        self.deadline = float("inf")
        self.task = None
        self.coordinator = None
        self._alpha_history = None

    def alpha_history(self, query=None):
        self.verify()
        with self.lock:
            if self._alpha_history is None:
                grand_order()
                from wqtool.result_reader import RegularResults

                self._alpha_history = RegularResults(self.root, self.scope.account)
            reader = self._alpha_history
        if query is None:
            return reader.matches({})
        result = reader.gen1_history(query)
        self.verify()
        return result

    @classmethod
    def fixture(cls, root, client):
        if client.account not in ("fixture-owner-a", "fixture-owner-b"):
            raise ValueError("Synthetic owner required")
        return cls(AccountScope(client.account, 7, windows_sid(), time.time()), root, client,
                   enabled=True, offline=True)

    def verify(self):
        if self.revoked.is_set() or time.time() >= self.deadline or self.current_scope() != (self.scope.account, self.scope.session_epoch):
            raise PermissionError("Session changed")

    def snapshot(self, run_id=None):
        self.verify()
        return grand_order().katyusha_snapshot(self.root, self.scope.account, run_id)

    def capabilities(self):
        self.verify()
        ok = (os.name == "nt" and self.python.is_file() and (BACKEND / "run_memetic.py").is_file()
              and (BACKEND / "vendor/wqtool/katyusha_bridge/runner.py").is_file())
        if self.task is None:
            grand_order()
            from wqtool.windows_runner import task_state
            self.task = "simulated" if self.offline else task_state(GO)
        run = self.snapshot()
        occupied = _presence(self.root, self.scope.account)
        if run:
            run["owner_health"] = ("present" if occupied else "saved")
        reserved = _reserved(self.root, self.scope.account)
        busy = occupied or reserved
        connected = self.peer is not None and not self.peer.closed
        runner = ("connected" if connected else "external" if occupied else
                  "ready" if ok and self.enabled else "read_only")
        return dict(offline=self.offline, can_run=bool(ok and self.enabled and not busy),
                    can_read=True, runner=runner, version=VERSION, run=run,
                    owner=self.owner_key, auto_recovery=self.enabled,
                    scheduler=self.task, restart_limited=self.recovery_limited,
                    grand_order_runner=self._grand_order_status(occupied, reserved))

    @property
    def owner_key(self):
        return hashlib.sha256(self.scope.account.encode()).hexdigest()[:8]

    def _grand_order_status(self, occupied, reserved):
        grand_order()
        from wqtool.legacy_pause import pause_requested

        paused = pause_requested(self.root, self.scope.account)
        return dict(occupied=occupied, pause_requested=paused,
                    can_pause=self.enabled and not reserved and not paused,
                    can_resume=self.enabled and paused)

    def set_grand_order_runner(self, *, owner_key, paused):
        from .launch import Conflict

        with self.lock:
            self.verify()
            if not self.enabled or owner_key != self.owner_key:
                raise Conflict("forbidden")
            grand_order()
            from wqtool.legacy_pause import set_paused

            owner = self.scope.account
            if paused and _reserved(self.root, owner):
                raise Conflict("runner_busy")
            set_paused(self.root, owner, paused)
            return self._grand_order_status(_presence(self.root, owner), _reserved(self.root, owner))

    def reserve_start(self, *, now=None):
        grand_order()
        from wqtool.windows_runner import reserve_scheduled_start
        self.root.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(self.scope.account.encode()).hexdigest()[:16]
        with self.lock:
            self.recovery_limited = not reserve_scheduled_start(
                self.root / ("katyusha_starts_" + key + ".json"), now=now)
            return not self.recovery_limited

    def suspend(self):
        # Revoke the gateway first. No late simulation may borrow the new web session.
        self.revoked.set()
        path = self.root / "telegram_runs.sqlite"
        if self.enabled and path.is_file():
            from contextlib import closing
            with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=rw", uri=True, timeout=2)) as db, db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='katyusha_runs'").fetchone():
                    db.execute("UPDATE runs SET status='WAITING_AUTH',detail='SESSION_REQUIRED',due=0,updated=? "
                               "WHERE account=? AND (status IN ('RUNNING','READY') OR (status='PAUSED' AND due>0)) "
                               "AND id IN (SELECT run_id FROM katyusha_runs WHERE owner=? AND controller='katyusha')",
                               (time.time(), self.scope.account, self.scope.account))

    def supervise(self):
        with self.lock:
            if self.watching or not self.enabled or self.revoked.is_set():
                return
            self.monitor_stop = threading.Event()
            self.watching = True
        threading.Thread(target=self._monitor, daemon=True, name="memetic-monitor").start()

    def _monitor(self):
        stopped = self.monitor_stop
        while not stopped.wait(2):
            if not self.revoked.is_set():
                try:
                    self.verify()
                    self.recover_once()
                except (PermissionError, FileNotFoundError):
                    self.suspend()
                except (OSError, RuntimeError, sqlite3.Error, ValueError):
                    pass
            try:
                from .auth import tick
                tick(self)
            except Exception:
                continue  # Preserve the web login path if the bot or bridge is unavailable.

    def recover_once(self):
        self.verify()
        row = grand_order().katyusha_snapshot(self.root, self.scope.account, summary=True)
        if not row or row["controller"] != "katyusha" or not (
                row["state"] in ("READY", "RUNNING") or (row["state"] == "PAUSED" and row["due"])):
            return False
        if self.monitor_stop.is_set() or _presence(self.root, self.scope.account) or not self.reserve_start():
            return False
        result = self.call("recover", {"run_id":row["run_id"]})
        return result.get("run_id") == row["run_id"]

    def _scope(self):
        if self.revoked.is_set() or time.time() >= self.deadline:
            return None
        return self.current_scope()

    def check_peer(self, peer):
        hello = peer.call("capabilities", {})
        if hello != dict(version=VERSION, continuous=True, regular=True, offline=self.offline, isolated=self.offline):
            raise PermissionError("Incompatible runner")

    def _open(self):
        scope = self.scope
        options = dict(current_scope=self._scope,
                       authorize=lambda *args: check_reservation(self.root, scope.account, *args),
                       quality_root=None if self.offline else self.root, actor_id=scope.windows_user)
        if self.dispatch_resolver is None:
            gateway = Gateway(self.client, scope.account, scope.session_epoch, **options)
        else:
            gateway = _DispatchGateway(self.client, scope.account, scope.session_epoch,
                                       dispatch_resolver=self.dispatch_resolver, **options)
        server = PipeServer(gateway, account_scope=scope.account, session_epoch=scope.session_epoch,
                            offline=self.offline)
        try:
            from app.core.config import get_settings
            boot = dict(address=server.address, secret=server.secret, parent_pid=os.getpid(), offline=self.offline,
                        telegram=self.enabled and not self.offline and not get_settings().telegram_enabled)
            env = dict(os.environ, ACE_MEMETIC_DATA_DIR=str(self.root))
            if self.offline:
                lab = Path.cwd().resolve()
                if not lab.name.startswith("k020-") or self.root.resolve().parent != lab:
                    raise PermissionError("Invalid fixture root")
                boot["lab"] = str(lab)
                boot["folder"] = self.root.name
            self.process = subprocess.Popen(
                [str(self.python), "-B", str(BACKEND / "run_memetic.py")],
                executable=str(self.python), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=None if self.offline else subprocess.DEVNULL,
                cwd=Path.cwd() if self.offline else BACKEND.parent, env=env, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            with self.process.stdin as pipe:
                pipe.write(json.dumps(boot).encode() + b"\n")
            self.peer = server.accept(self.process.pid)
            self.check_peer(self.peer)
        except Exception:
            self.close(keep_monitor=True)
            raise
        finally:
            server.close()

    def telegram(self, body):
        from app.core.config import get_settings

        if not self.offline and get_settings().telegram_enabled:
            from .studio_telegram import dispatch
            return dispatch(self.scope.account, body)
        if self.peer is None or self.peer.closed:
            return {}
        return self.peer.call("telegram", body, timeout=8)

    def call(self, operation, body):
        self.verify()
        if operation == "telegram" and not self.offline:
            from app.core.config import get_settings
            if get_settings().telegram_enabled:
                return self.telegram(body)
        with self.lock:
            if not self.enabled and operation!="results":
                raise ConnectionError("Disabled")
            if self.peer is None or self.peer.closed:
                self.close(keep_monitor=True)
                self._open()
            peer = self.peer
        result = peer.call(operation, body, timeout=90)
        if operation in ("start", "control") and "failure" not in result:
            if operation == "start":
                self.reserve_start()
            self.supervise()
        return result

    def close(self, *, keep_monitor=False):
        with self.lock:
            if not keep_monitor:
                self.monitor_stop.set()
                self.watching = False
            if self.peer is not None:
                self.peer.close()
                self.peer = None
            if self.process is not None:
                try:
                    self.process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    # The control loop exits after checkpointing. Never kill a worker mid-POST.
                    pass
                self.process = None


_lock = threading.Lock()
_runtime = None


def recheck_runtime():
    """Reuse the verified epoch for GET progress polling, including the session deadline."""
    from app.core.config import get_settings
    rt = _runtime
    if rt is None or rt.enabled != get_settings().memetic_enabled:
        return current_runtime()
    try:
        rt.verify()
    except (OSError, PermissionError):
        return current_runtime()
    return rt


def regular_job(runtime=None):
    """Read only a previously verified scope. Polling Jobs must never establish a BRAIN session."""
    rt = runtime or _runtime
    if rt is None:
        return None
    rt.verify()
    view = grand_order().katyusha_snapshot(rt.root, rt.scope.account, summary=True)
    rt.verify()
    if view and view["status"] in ("READY", "RUNNING", "WAITING_AUTH", "PAUSED"):
        return {key:view.get(key) for key in ("run_id","status","cycle","cycle_ordinal","dataset")}
    return None


def current_runtime():
    from .auth import LOCK
    with LOCK:
        return _verified_runtime()


def _verified_runtime():
    from app.brain import engine
    from app.core.config import get_settings
    global _runtime
    try:
        scope, session = verified_session(engine)
    except PermissionError:
        expire_regular()
        raise
    remaining = engine.ui_session_status().get("remaining")
    with _lock:
        enabled = get_settings().memetic_enabled
        if _runtime is not None:
            previous = _runtime.scope
            if _runtime.enabled == enabled and not _runtime.revoked.is_set() and (scope.account, scope.session_epoch, scope.windows_user) == (
                    previous.account, previous.session_epoch, previous.windows_user):
                if remaining:
                    _runtime.deadline = time.time() + max(0, int(remaining)-600)
                return _runtime
            _runtime.suspend()
            if _runtime.coordinator:
                _runtime.coordinator.revoke()
            _runtime.close()
            _runtime = None
        client = None
        if enabled:
            grand_order()
            client = borrowed_client(session, engine.ace, scope.account)
        _runtime = Runtime(scope, grand_root(), client, enabled=enabled,
                           current_scope=lambda: (scope.account, epoch(engine)))
        if remaining:
            _runtime.deadline = time.time() + max(0, int(remaining)-600)
        if enabled and _reserved(_runtime.root, scope.account):
            _runtime.supervise()
        return _runtime


def recover_saved_regular():
    """Attach the verified session to an already confirmed Katyusha ca after startup."""
    from contextlib import closing
    from app.brain import engine
    from app.core.config import get_settings

    if not get_settings().memetic_enabled or (_runtime and _runtime.watching and not _runtime.revoked.is_set()):
        return
    path = grand_root() / "telegram_runs.sqlite"
    if not path.is_file():
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='katyusha_runs'").fetchone():
            return
        row = db.execute(
            "SELECT 1 FROM runs r JOIN katyusha_runs k ON k.run_id=r.id AND k.owner=r.account "
            "WHERE k.controller='katyusha' AND r.digest=k.config_digest "
            "AND (r.status IN ('READY','RUNNING') OR (r.status='PAUSED' AND r.due>0))"
        ).fetchone()
    if row:
        state = engine.ui_session_status()
        if state.get("ok") and int(state.get("remaining") or 0) >= 600:
            current_runtime()


def regular_running():
    if _runtime and _runtime.enabled and not _runtime.revoked.is_set():
        row = grand_order().katyusha_snapshot(_runtime.root, _runtime.scope.account, summary=True)
        return bool(row and row["controller"] == "katyusha" and
                    (row["state"] in ("READY","RUNNING") or row["state"] == "PAUSED" and row["due"]))
    return False


def expire_regular():
    # Revoke simulation access while preserving the existing, narrow auth channel.
    with _lock:
        if _runtime is not None and not _runtime.revoked.is_set():
            _runtime.suspend()


def suspend_regular():
    from .auth import LOCK
    global _runtime
    with LOCK, _lock:
        rt, _runtime = _runtime, None
        if rt is not None:
            try:
                rt.suspend()
                if rt.coordinator:
                    rt.coordinator.revoke()
                if rt.enabled and rt.peer and not rt.peer.closed:
                    try:
                        rt.peer.call("telegram",{"op":"clear"},timeout=2)
                    except Exception:
                        pass
            finally:
                rt.close()


@atexit.register
def _close():
    if _runtime is not None:
        _runtime.close()
