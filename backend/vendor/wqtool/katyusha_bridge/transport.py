"""Runner endpoint for Katyusha 020. No network or local credential fallback."""
from __future__ import annotations

import os
import re
import time

from app.memetic.protocol import PIPE_PREFIX, Handler, Peer, handshake, verify_peer


def connect(address: str, secret: str, parent_pid: int, handler: Handler, timeout: float = 30) -> Peer:
    if os.name != "nt":
        raise OSError("Windows named pipes required")
    if not re.fullmatch(re.escape(PIPE_PREFIX) + "[0-9a-f]{32}", address):
        raise ValueError("expected local pipe")

    import _winapi as win
    from multiprocessing.connection import PipeConnection

    until = time.monotonic() + timeout
    # Identification only, never grant the server an impersonation token.
    security_identification = 0x00100000 | 0x00010000
    handle = win.CreateFile(address, win.GENERIC_READ | win.GENERIC_WRITE, 0, win.NULL,
                            win.OPEN_EXISTING, win.FILE_FLAG_OVERLAPPED | security_identification, win.NULL)
    conn = PipeConnection(handle)
    try:
        win.SetNamedPipeHandleState(handle, win.PIPE_READMODE_MESSAGE, None, None)
        verify_peer(handle, parent_pid, server=False)
        session = handshake(conn, secret, until)
        return Peer(conn, handler, session, server=False)
    except BaseException:
        conn.close()
        raise
