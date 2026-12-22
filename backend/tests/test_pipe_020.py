"""020 local IPC contract. No worker, HTTP, account files, or service launcher."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.memetic import protocol

BASE = Path(__file__).resolve().parents[1]
RUNNER = BASE / "vendor"
WINDOWS = pytest.mark.skipif(sys.platform != "win32", reason="Windows named pipe")
CONTEXT = {"account_scope": "fake-A", "session_epoch": 7, "controller_revision": 1}


@pytest.fixture
def pipe_dir():
    directory = Path(tempfile.gettempdir()) / ("pipe-020-" + uuid.uuid4().hex)
    directory.mkdir()
    try:
        yield directory
    finally:
        directory.rmdir()


def test_protocol_contract():
    examples = json.loads((BASE / "tests/fixtures/020/protocol.json").read_text("utf-8"))
    for valid in examples["accepted"]:
        raw = protocol.encode(valid)
        assert protocol.decode(raw, now=examples["now"]) == valid
    for invalid in examples["rejected"]:
        with pytest.raises(ValueError):
            protocol.decode(json.dumps(invalid).encode(), now=examples["now"])
    with pytest.raises(ValueError):
        protocol.decode(b"x" * (16 * 1024**2 + 1))
    with pytest.raises(ValueError):
        protocol.encode({"x": float("nan")})
    with pytest.raises(ValueError):
        protocol.decode(b'{"a":0,"a":1}')


def _client():
    from wqtool.katyusha_bridge.transport import connect

    params = json.loads(sys.stdin.readline())
    if params.pop("version_skew"):
        protocol.VERSION += 1
    ready = threading.Event()

    def handle(op, body):
        assert ready.wait(5)
        if op == "start":
            return peer.call("brain.post_group", {**CONTEXT, "run_id": "fake-1", "args": body}, timeout=5)
        if op == "preview":
            raise ValueError("fake sensitive detail")
        if op == "catalog":
            time.sleep(0.2)
        return body

    try:
        peer = connect(**params, handler=handle, timeout=4)
    except (ValueError, OSError) as exc:
        print(type(exc).__name__, getattr(exc, "winerror", None), file=sys.stderr)
        return 2
    ready.set()
    for _ in range(1000):
        if peer.closed:
            try:
                peer.call("brain.settings", {**CONTEXT, "args": {}, "run_id": ""})
            except OSError:
                return 0
            return 3
        time.sleep(0.01)
    peer.close()
    return 4


def _spawn(tmp_path, server, fault=None):
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "PATH", "WINDIR") if k in os.environ}
    env.update({k: str(tmp_path) for k in ("USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP")})
    env.update(PYTHONPATH=os.pathsep.join(map(str, (BASE, RUNNER))),
               PYTHONIOENCODING="utf-8", ACE_DATA_DIR=str(tmp_path / "data"),
               ACE_SESSION_FILE=str(tmp_path / "none.pkl"))
    child = subprocess.Popen([sys.executable, "-B", __file__], cwd=tmp_path, env=env,
                             stdin=subprocess.PIPE, text=True)
    params = {"address": server.address, "parent_pid": os.getpid() + int(fault == "parent"),
              "secret": "f" * 64 if fault == "secret" else server.secret,
              "version_skew": fault == "version"}
    child.stdin.write(json.dumps(params) + "\n")
    child.stdin.close()
    return child


@WINDOWS
@pytest.mark.parametrize("fault", ["parent", "child", "secret", "version", "sid"])
def test_handshake_denied(pipe_dir, fault, monkeypatch):
    from app.memetic.bridge import PipeServer

    server = PipeServer(lambda *_: pytest.fail("unverified peer"), **CONTEXT)
    child = _spawn(pipe_dir, server, fault)
    if fault == "sid":
        actual_sid = protocol.process_sid
        monkeypatch.setattr(protocol, "process_sid", lambda pid: "other" if pid == child.pid else actual_sid(pid))
    try:
        with pytest.raises((ValueError, OSError)) as refused:
            server.accept(child.pid + int(fault == "child"), timeout=8)
        assert not isinstance(refused.value, TimeoutError)
    finally:
        server.close()
    assert child.wait(6) == 2


@WINDOWS
def test_bidirectional_commands_while_sending_and_disconnect(pipe_dir):
    from app.memetic.bridge import PipeServer

    received, release = threading.Event(), threading.Event()
    calls = []

    def gateway(op, body):
        calls.append((op, body))
        received.set()
        assert release.wait(5)
        return {"receipt": "sim-0001"}

    server = PipeServer(gateway, **CONTEXT)
    child = _spawn(pipe_dir, server)
    peer = server.accept(child.pid, timeout=9)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(peer.call, "start", {"number": 1}, timeout=5)
            assert received.wait(3)
            assert peer.call("status", {"cmd": "đọc"}, timeout=2) == {"cmd": "đọc"}
            release.set()
            assert first.result() == {"receipt": "sim-0001"}
        assert calls == [("brain.post_group", {**CONTEXT, "run_id": "fake-1", "args": {"number": 1}})]
        for op in ("brain.settings", "brain.submit", "probe_test", "http", "super"):
            with pytest.raises(ValueError):
                peer.call(op, {})
        for body in ({"session_epoch": 6}, {"account_scope": "fake-B"}, {"controller_revision": 0}):
            with pytest.raises(ValueError):
                peer.call("start", body)
        with pytest.raises(RuntimeError) as caught:
            peer.call("preview", {})
        assert "sensitive" not in str(caught.value)
        with pytest.raises(TimeoutError):
            peer.call("catalog", {}, timeout=0.05)
        time.sleep(0.25)
        big = {"data": "x" * 500_000}
        assert peer.call("status", big) == big
        with pytest.raises(ValueError):
            peer.call("status", {"data": "x" * (16 * 1024**2)})
    finally:
        release.set()
        peer.close()
        server.close()
    assert child.wait(5) == 0
    assert len(calls) == 1


@WINDOWS
def test_connect_is_bounded_and_local_only(monkeypatch):
    from app.memetic.bridge import PipeServer

    monkeypatch.syspath_prepend(str(RUNNER))
    from wqtool.katyusha_bridge.transport import connect

    with pytest.raises(ValueError):
        connect(r"\\other\pipe\evil", "a" * 64, os.getpid(), lambda *_: {})
    server = PipeServer(lambda *_: {}, **CONTEXT)
    try:
        with pytest.raises(TimeoutError):
            server.accept(os.getpid(), timeout=0.05)
    finally:
        server.close()


if __name__ == "__main__":
    sys.exit(_client())
