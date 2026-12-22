"""Install network guards before importing the application in a test process."""
import os
import socket
from pathlib import Path


class OfflineNetwork:
    def __init__(self):
        self.attempts = []

    def install(self, patch):
        connect, connect_ex, getaddrinfo = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo

        def check(address):
            if not isinstance(address, tuple) or address[0] not in {"127.0.0.1", "::1", "localhost"}:
                self.attempts.append("external")
                raise AssertionError("External connection attempted in offline acceptance")

        def guarded_connect(sock, addr):
            check(addr)
            return connect(sock, addr)

        def guarded_connect_ex(sock, addr):
            check(addr)
            return connect_ex(sock, addr)

        def guarded_dns(host, *args, **kwargs):
            check((host,))
            return getaddrinfo(host, *args, **kwargs)

        patch.setattr(socket.socket, "connect", guarded_connect)
        patch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
        patch.setattr(socket, "getaddrinfo", guarded_dns)


def configure(root: Path, repo: Path):
    owned = root.resolve()
    owned.mkdir(exist_ok=False, parents=True)
    for key in tuple(os.environ):
        if key.startswith(("ACE_", "BRAIN_", "WQB_", "TELEGRAM_", "OPENAI_", "ANTHROPIC_", "GOOGLE_API_")):
            os.environ.pop(key)
    # All settings reads run from a fresh directory with no inherited .env.
    os.chdir(owned)
    os.environ.update(
        ACE_REPO_ROOT=str(repo), ACE_DATA_DIR=str(owned / "data"),
        ACE_MEMETIC_DATA_DIR=str(owned / "memetic"), ACE_SESSION_FILE=str(owned / "unused.pkl"),
        ACE_TELEGRAM_ENABLED="false", ACE_EVOLUTION_LIVE_ENABLED="false",
        ACE_CAMPAIGN_LIVE_ENABLED="false",
    )
