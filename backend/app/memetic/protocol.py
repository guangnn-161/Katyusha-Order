"""Shared 020 JSON transport. This module deliberately has no app or worker dependencies."""
from __future__ import annotations

import ctypes as ct
import hashlib
import hmac
import json
import math
import os
import queue
import re
import secrets
import threading
import time
from concurrent.futures import Future
from contextlib import ExitStack
from typing import Callable

VERSION = 20
MAX_BYTES = 16 * 1024 * 1024
PIPE_PREFIX = "\\\\.\\pipe\\katyusha-020-"
COMMANDS = frozenset({"capabilities", "catalog", "preview", "start", "status", "control", "recover", "results", "rechecks", "telegram", "shutdown"})
CALLBACKS = frozenset(
    "brain." + name for name in (
        "settings", "operators", "datasets", "fields", "payload", "post_group",
        "poll", "alpha", "pnl", "pnl_status", "check", "recheck", "active",
        "quality_preflight", "quality_refinements",
    )
)
CONTEXT = ("account_scope", "session_epoch", "controller_revision")
_FIELDS = {"version", "request_id", "operation", *CONTEXT, "deadline", "run_id", "body", "kind"}
_PRIVATE = {"cookie", "cookies", "set-cookie", "authorization", "session_cookie",
            "access_token", "password", "headers"}
Handler = Callable[[str, dict], dict]


def _unique(pairs):
    result = {}
    for k, v in pairs:
        if k in result or k.lower() in _PRIVATE:
            raise ValueError("invalid JSON field")
        result[k] = v
    return result


def encode(message: dict) -> bytes:
    try:
        raw = json.dumps(message, ensure_ascii=False, allow_nan=False,
                         separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise ValueError("invalid pipe data") from None
    if len(raw) > MAX_BYTES:
        raise ValueError("message too large")
    return raw


def _json(raw: bytes) -> dict:
    if not 0 < len(raw) <= MAX_BYTES:
        raise ValueError("invalid message size")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        # Also catch non-JSON NaN, infinity, exponent overflow and bad surrogates.
        encode(data)
    except (ValueError, RecursionError):
        raise ValueError("invalid pipe JSON") from None
    if not isinstance(data, dict):
        raise ValueError("expected JSON object")
    return data


def _context_valid(data):
    return (isinstance(data.get("account_scope"), str) and len(data["account_scope"]) <= 256
            and all(type(data.get(k)) is int and data[k] >= 0 for k in CONTEXT[1:]))


def _check_body(data):
    body = data["body"]
    if not isinstance(body, dict) or not isinstance(data["run_id"], str):
        raise ValueError("invalid message body")
    if data["kind"] == "request":
        for k in (*CONTEXT, "run_id"):
            if k in body and (type(body[k]) is not type(data[k]) or body[k] != data[k]):
                raise ValueError("stale request")
        if data["operation"] in CALLBACKS and not (
            {*CONTEXT, "run_id", "args"} <= body.keys() and isinstance(body["args"], dict)
        ):
            raise ValueError("missing callback scope")
    elif data["kind"] == "error" and body != {"code": "handler_failed"}:
        raise ValueError("unknown transport error")


def decode(raw: bytes, *, now: float | None = None) -> dict:
    msg = _json(raw)
    if (set(msg) != _FIELDS or type(msg["version"]) is not int or msg["version"] != VERSION
            or msg["kind"] not in ("request", "response", "error")
            or not isinstance(msg["operation"], str)
            or msg["operation"] not in COMMANDS | CALLBACKS | {"probe_test"}
            or not _context_valid(msg) or not isinstance(msg["request_id"], str)
            or not re.fullmatch("[1-9][0-9]{0,18}", msg["request_id"])
            or type(msg["deadline"]) not in (float, int)
            or not (time.time() if now is None else now) < msg["deadline"]):
        raise ValueError("invalid or expired envelope")
    _check_body(msg)
    return msg


def process_sid(pid: int) -> str:
    """Read the kernel process token, never an identity supplied by the peer."""
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    sec = ct.WinDLL("advapi32", use_last_error=True)
    kernel.OpenProcess.restype = ct.c_void_p
    with ExitStack() as cleanup:
        proc = ct.c_void_p(kernel.OpenProcess(0x1000, False, pid))  # QUERY_LIMITED_INFORMATION
        if not proc:
            raise PermissionError("process unavailable")
        cleanup.callback(kernel.CloseHandle, proc)
        token, size = ct.c_void_p(), ct.c_ulong()
        if not sec.OpenProcessToken(proc, 8, ct.byref(token)):  # TOKEN_QUERY
            raise PermissionError("token unavailable")
        cleanup.callback(kernel.CloseHandle, token)
        sec.GetTokenInformation(token, 1, None, 0, ct.byref(size))  # TokenUser
        buf = ct.create_string_buffer(size.value)
        if not size.value or not sec.GetTokenInformation(token, 1, buf, size, ct.byref(size)):
            raise PermissionError("token identity unavailable")
        sid = ct.c_wchar_p()
        if not sec.ConvertSidToStringSidW(ct.c_void_p.from_buffer(buf), ct.byref(sid)):
            raise PermissionError("unknown SID")
        cleanup.callback(kernel.LocalFree, sid)
        return sid.value


def _launched_by(pid: int, expected: int) -> bool:
    """Windows venv python.exe is a redirector. Its direct child owns the pipe."""
    class ProcessEntry(ct.Structure):
        _fields_ = [
            ("size", ct.c_ulong), ("usage", ct.c_ulong), ("pid", ct.c_ulong),
            ("heap", ct.c_size_t), ("module", ct.c_ulong), ("threads", ct.c_ulong),
            ("parent", ct.c_ulong), ("priority", ct.c_long), ("flags", ct.c_ulong),
            ("name", ct.c_wchar * 260),
        ]

    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = ct.c_void_p
    snapshot = ct.c_void_p(kernel.CreateToolhelp32Snapshot(2, 0))  # TH32CS_SNAPPROCESS
    if snapshot.value == ct.c_void_p(-1).value:
        return False
    try:
        entry = ProcessEntry(size=ct.sizeof(ProcessEntry))
        found = kernel.Process32FirstW(snapshot, ct.byref(entry))
        while found:
            if entry.pid == pid:
                return entry.parent == expected and entry.name.lower() in ("python.exe", "pythonw.exe")
            found = kernel.Process32NextW(snapshot, ct.byref(entry))
        return False
    finally:
        kernel.CloseHandle(snapshot)


def verify_peer(handle, pid: int, *, server: bool):
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    get_pid = kernel.GetNamedPipeClientProcessId if server else kernel.GetNamedPipeServerProcessId
    actual = ct.c_ulong()
    if (not get_pid(ct.c_void_p(handle), ct.byref(actual))
            or (actual.value != pid and not (server and _launched_by(actual.value, pid)))
            or process_sid(pid) != process_sid(os.getpid()) or process_sid(actual.value) != process_sid(os.getpid())):
        raise PermissionError("unexpected pipe peer")


def _proof(secret: str, role: str, params: dict) -> str:
    if not re.fullmatch("[a-f0-9]{64}", secret):
        raise PermissionError("invalid session key")
    return hmac.new(bytes.fromhex(secret), role.encode() + encode(params), hashlib.sha256).hexdigest()


def handshake(conn, secret: str, until: float, *, scope: dict | None = None):
    """Mutual challenge using an ephemeral key inherited via stdin, never sent in JSON."""
    def receive():
        if not conn.poll(max(0, until - time.monotonic())):
            raise TimeoutError("handshake timed out")
        return _json(conn.recv_bytes(4096))

    try:
        if scope is not None:
            params = {"version": VERSION, "nonce": secrets.token_hex(32), **scope}
            conn.send_bytes(encode({"hello": params, "mac": _proof(secret, "backend", params)}))
            if not hmac.compare_digest(receive().get("mac", ""), _proof(secret, "runner", params)):
                raise PermissionError("runner authentication failed")
        else:
            hello = receive()
            params = hello["hello"]
            if (params["version"] != VERSION or not _context_valid(params)
                    or type(params["offline"]) is not bool
                    or not hmac.compare_digest(hello["mac"], _proof(secret, "backend", params))):
                raise PermissionError("backend authentication failed")
            conn.send_bytes(encode({"mac": _proof(secret, "runner", params)}))
    except (KeyError, TypeError, EOFError, ValueError):
        raise PermissionError("pipe authentication failed") from None
    return params


class Peer:
    """One reader and one writer, with requests dispatched independently of replies."""

    def __init__(self, conn, handler: Handler, session: dict, *, server: bool):
        self._conn, self._handler = conn, handler
        self._scope = {k: session[k] for k in CONTEXT}
        self.account_scope, self.session_epoch, self.controller_revision = self._scope.values()
        commands = COMMANDS | {"probe_test"} if session["offline"] else COMMANDS
        self._in, self._out = (CALLBACKS, commands) if server else (commands, CALLBACKS)
        self._lock = threading.Lock()
        self._pending = {}
        self._writes = queue.Queue(64)
        self._workers = threading.BoundedSemaphore(16)
        self._next_id = 0
        self._last_in = 0
        self._closed = threading.Event()
        for fn in (self._reader, self._writer):
            threading.Thread(target=fn, daemon=True, name="memetic-020-" + fn.__name__).start()

    @property
    def closed(self):
        return self._closed.is_set()

    def close(self):
        with self._lock:
            if self.closed:
                return
            self._closed.set()
            for _, future in self._pending.values():
                future.set_exception(ConnectionError("pipe closed"))
            self._pending.clear()
        self._conn.close()

    def call(self, operation: str, body: dict, timeout: float = 60) -> dict:
        if operation not in self._out or not isinstance(body, dict):
            raise ValueError("operation not permitted")
        if not math.isfinite(timeout) or timeout <= 0:
            raise TimeoutError("expired request")
        deadline = time.time() + timeout
        future = Future()
        with self._lock:
            if self.closed:
                raise ConnectionError("pipe closed")
            self._next_id += 1
            rid = str(self._next_id)
            meta = {"version": VERSION, "request_id": rid, "operation": operation, **self._scope,
                    "deadline": deadline, "run_id": body.get("run_id", "")}
            request = {**meta, "kind": "request", "body": body}
            _check_body(request)
            self._queue(request)
            self._pending[rid] = meta, future
        try:
            return future.result(timeout=max(0, deadline - time.time()))
        finally:
            with self._lock:
                self._pending.pop(rid, None)

    def _queue(self, msg):
        raw = encode(msg)
        _json(raw)
        try:
            self._writes.put_nowait((msg["deadline"], raw))
        except queue.Full:
            raise ConnectionError("pipe busy") from None

    def _writer(self):
        try:
            while not self.closed:
                try:
                    deadline, raw = self._writes.get(timeout=0.25)
                except queue.Empty:
                    continue
                if not self.closed and deadline > time.time():
                    self._conn.send_bytes(raw)
        except (OSError, ValueError, TypeError):
            self.close()

    def _reader(self):
        try:
            while not self.closed:
                if not self._conn.poll(0.25):
                    continue
                # Validate expired frames too, but ignore late replies without breaking other calls.
                msg = decode(self._conn.recv_bytes(MAX_BYTES), now=0)
                if any(msg[k] != self._scope[k] for k in CONTEXT):
                    raise ValueError("wrong session")
                if msg["kind"] != "request":
                    self._resolve(msg)
                    continue
                seq = int(msg["request_id"])
                if seq <= self._last_in or msg["operation"] not in self._in:
                    raise ValueError("unexpected command")
                self._last_in = seq
                if msg["deadline"] <= time.time():
                    continue
                if not self._workers.acquire(blocking=False):
                    raise ConnectionError("too many in-flight messages")
                threading.Thread(target=self._dispatch, args=(msg,), daemon=True).start()
        except (EOFError, OSError, ValueError, TypeError):
            pass
        finally:
            self.close()

    def _resolve(self, msg):
        with self._lock:
            entry = self._pending.get(msg["request_id"])
            if entry is None or msg["deadline"] <= time.time():
                return
            meta, future = entry
            if future.done() or any(msg[k] != v for k, v in meta.items()):
                raise ValueError("invalid response")
            self._pending.pop(msg["request_id"])
            if msg["kind"] == "error":
                future.set_exception(RuntimeError("remote handler failed"))
            else:
                future.set_result(msg["body"])

    def _dispatch(self, msg):
        try:
            if self.closed or msg["deadline"] <= time.time():
                return
            result = self._handler(msg["operation"], msg["body"])
            if not isinstance(result, dict):
                raise ValueError("invalid response")
            self._queue({**msg, "kind": "response", "body": result})
        except Exception:
            try:
                self._queue({**msg, "kind": "error", "body": {"code": "handler_failed"}})
            except ConnectionError:
                self.close()
        finally:
            self._workers.release()
