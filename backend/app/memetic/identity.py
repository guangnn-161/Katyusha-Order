"""Bind commands to a verified session, never to the dashboard's display profile."""
from dataclasses import dataclass
from pathlib import Path
import re
import time

BACKEND = Path(__file__).resolve().parents[2]
GO = BACKEND.parent / "data" / "memetic"


def grand_root():
    from app.core.config import get_settings

    settings = get_settings()
    if settings.memetic_data_dir is not None:
        return settings.memetic_data_dir.resolve()
    return settings.data_dir / "memetic"


@dataclass(frozen=True)
class AccountScope:
    account: str
    session_epoch: int
    windows_user: str
    checked_at: float


def windows_sid():
    import os
    from .protocol import process_sid
    return process_sid(os.getpid())


def epoch(engine):
    stat = engine._SESSION.stat()
    return stat.st_mtime_ns ^ stat.st_size


def verified_session(engine=None):
    if engine is None:
        from app.brain import engine
    try:
        version = epoch(engine)
        session = engine.require_session_window(600)
        response = session.get("https://api.worldquantbrain.com/users/self",
                               timeout=15, allow_redirects=False)
        if response.status_code != 200 or epoch(engine) != version:
            raise PermissionError
        raw = response.json()
        account = raw.get("id") or raw.get("userId")
        if not isinstance(account, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", account):
            raise PermissionError
        return AccountScope(account, version, windows_sid(), time.time()), session
    except Exception:
        raise PermissionError("Verified session required") from None
