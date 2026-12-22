"""Single-use Windows pipe listener owned by one Katyusha process."""
from __future__ import annotations

import ctypes as ct
import os
import secrets
import time

from .protocol import PIPE_PREFIX, Handler, Peer, handshake, process_sid, verify_peer


class _SecurityAttributes(ct.Structure):
    _fields_ = [("size", ct.c_ulong), ("descriptor", ct.c_void_p), ("inherit", ct.c_int)]


def _listen(address: str):
    import _winapi as win

    # Protected ACL granting only the process user access. No inherited handles.
    sddl = f"D:P(A;;GA;;;{process_sid(os.getpid())})"
    descriptor = ct.c_void_p()
    sec = ct.WinDLL("advapi32", use_last_error=True)
    if not sec.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ct.byref(descriptor), None):
        raise PermissionError("cannot secure pipe")
    try:
        attrs = _SecurityAttributes(ct.sizeof(_SecurityAttributes), descriptor, 0)
        reject_remote = 0x00000008
        return win.CreateNamedPipe(
            address, win.PIPE_ACCESS_DUPLEX | win.FILE_FLAG_OVERLAPPED | win.FILE_FLAG_FIRST_PIPE_INSTANCE,
            win.PIPE_TYPE_MESSAGE | win.PIPE_READMODE_MESSAGE | win.PIPE_WAIT | reject_remote,
            1, 65536, 65536, 0, ct.addressof(attrs),
        )
    finally:
        ct.windll.kernel32.LocalFree(descriptor)


class PipeServer:
    def __init__(self, handler: Handler, *, account_scope="", session_epoch=0,
                 controller_revision=1, offline=False):
        if os.name != "nt":
            raise OSError("Windows named pipes required")
        self.address = PIPE_PREFIX + secrets.token_hex(16)
        self.secret = secrets.token_hex(32)
        self._handler = handler
        self._scope = dict(account_scope=account_scope, session_epoch=session_epoch,
                           controller_revision=controller_revision, offline=offline)
        self._handle = _listen(self.address)

    def accept(self, child_pid: int, timeout: float = 30) -> Peer:
        import _winapi as win
        from multiprocessing.connection import PipeConnection

        if self._handle is None:
            raise ConnectionError("listener closed")
        conn = PipeConnection(self._handle)
        self._handle = None  # ownership transferred to Peer
        until = time.monotonic() + timeout
        try:
            ov = win.ConnectNamedPipe(conn.fileno(), overlapped=True)
            try:
                if win.WaitForSingleObject(ov.event, int(timeout * 1000)) != win.WAIT_OBJECT_0:
                    raise TimeoutError("runner connection timed out")
            except BaseException:
                ov.cancel()
                raise
            finally:
                _, err = ov.GetOverlappedResult(True)
            if err:
                raise ConnectionError("runner connection failed")
            verify_peer(conn.fileno(), child_pid, server=True)
            session = handshake(conn, self.secret, until, scope=self._scope)
            return Peer(conn, self._handler, session, server=True)
        except BaseException:
            conn.close()
            raise

    def close(self):
        if self._handle is not None:
            import _winapi as win
            win.CloseHandle(self._handle)
            self._handle = None
