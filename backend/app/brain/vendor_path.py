"""Lightweight bootstrap for vendored runtime modules and external WorldQuant BRAIN client.

Several vendored modules keep their historical top-level import names
(`validator`, `ace_lib`, `keys`, ...). WorldQuant BRAIN's official Python client
files (`ace_lib.py` and `helpful_functions.py`) are intentionally NOT bundled
in this portable repository. Users provide their own copy either by:

1. Copying `ace_lib.py` and `helpful_functions.py` into `backend/vendor/`, or
2. Setting `BRAIN_CLIENT_DIR=/path/to/brain_client` in `.env` (or the environment).

When those client files are not yet installed, `ensure_brain_client_importable()`
registers a lightweight lazy proxy so FastAPI and offline checks can still start
cleanly while any live WorldQuant BRAIN call raises a clear bilingual setup error.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import types
from pathlib import Path


def repo_root() -> Path:
    # backend/app/brain/vendor_path.py -> parents[3] == repo root
    return Path(__file__).resolve().parents[3]


def vendor_dir() -> Path:
    # backend/app/brain/vendor_path.py -> parents[2] == backend
    return Path(__file__).resolve().parents[2] / "vendor"


def _read_dotenv_value(key: str) -> str:
    env_file = repo_root() / ".env"
    if not env_file.is_file():
        return ""
    try:
        for raw in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


def resolve_secrets_dir() -> Path:
    """Resolve the writable secrets directory (supports ACE_SECRETS_DIR for full portability)."""
    raw = os.environ.get("ACE_SECRETS_DIR", "").strip() or _read_dotenv_value("ACE_SECRETS_DIR")
    if raw:
        p = Path(os.path.expanduser(raw))
        return p if p.is_absolute() else (repo_root() / p).resolve()
    return Path(os.path.expanduser("~")) / "secrets"


def configured_brain_client_dir() -> Path | None:
    raw = os.environ.get("BRAIN_CLIENT_DIR", "").strip() or _read_dotenv_value("BRAIN_CLIENT_DIR")
    if not raw:
        return None
    p = Path(os.path.expanduser(raw))
    resolved = p if p.is_absolute() else (repo_root() / p).resolve()
    return resolved if resolved.is_dir() else None


def missing_brain_client_message() -> str:
    return (
        "WorldQuant BRAIN client library (ace_lib.py & helpful_functions.py) is not installed.\n"
        "Download your own copy from WorldQuant BRAIN and either:\n"
        "  1) Copy ace_lib.py and helpful_functions.py into backend/vendor/, OR\n"
        "  2) Set BRAIN_CLIENT_DIR=/path/to/brain_client in .env\n"
        "(VN: Chưa có thư viện client của WorldQuant BRAIN. Hãy tự tải ace_lib.py và helpful_functions.py "
        "từ tài khoản BRAIN rồi chép vào backend/vendor/ hoặc khai báo BRAIN_CLIENT_DIR trong .env — xem README.md.)"
    )


def _has_real_module(name: str) -> bool:
    existing = sys.modules.get(name)
    if existing is not None:
        if getattr(existing, "__brain_client_missing__", False):
            return False
        return True
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def brain_client_available() -> bool:
    ensure_vendor_path(install_stub=False)
    return _has_real_module("ace_lib") and _has_real_module("helpful_functions")


class _MissingBrainClientModule(types.ModuleType):
    __brain_client_missing__ = True

    def __getattr__(self, name: str):
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)

        def _missing(*_args, **_kwargs):
            raise RuntimeError(missing_brain_client_message())

        _missing.__name__ = name
        return _missing


def ensure_brain_client_importable() -> bool:
    """Return True if real ace_lib is available; otherwise register a helpful lazy stub."""
    if _has_real_module("ace_lib"):
        return True
    if "ace_lib" not in sys.modules:
        stub = _MissingBrainClientModule("ace_lib")
        stub.__file__ = str(vendor_dir() / "ace_lib.py")
        sys.modules["ace_lib"] = stub
    return False


def ensure_vendor_path(*, install_stub: bool = True) -> Path:
    path = vendor_dir()
    text = str(path)
    if text not in sys.path:
        sys.path.insert(0, text)
    ext = configured_brain_client_dir()
    if ext is not None:
        ext_text = str(ext)
        if ext_text not in sys.path:
            sys.path.insert(0, ext_text)
    if install_stub:
        ensure_brain_client_importable()
    return path


# Safe and intentionally side-effect-light: updates sys.path and allows clean startup without external BRAIN client files.
ensure_vendor_path()
