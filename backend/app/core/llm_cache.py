"""Small bounded disk-backed cache for idempotent LLM calls.

Generation calls are deliberately never cached.  This cache exists only for deterministic-ish
classification/naming/review prompts where replaying the same input is useful.  Both RAM and disk
are bounded so long ACE sessions cannot accumulate an ever-growing Python dictionary.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
import threading
import time

from app.core.config import get_settings

_LOCK = threading.Lock()
_MEM: OrderedDict[str, dict] = OrderedDict()
_LOADED = False
_TTL = 24 * 3600
_MAX_ENTRIES = 128
_MAX_BYTES = 1_500_000


def _path():
    return get_settings().data_dir / "llm_cache.json"


def _prune(now: float | None = None) -> None:
    now = float(now or time.time())
    for key in list(_MEM.keys()):
        entry = _MEM.get(key) or {}
        if now - float(entry.get("t") or 0) >= _TTL:
            _MEM.pop(key, None)
    while len(_MEM) > _MAX_ENTRIES:
        _MEM.popitem(last=False)


def _ensure_loaded():
    global _LOADED
    if _LOADED:
        return
    try:
        raw = json.loads(_path().read_text())
        if isinstance(raw, dict):
            for key, value in raw.items():
                if isinstance(value, dict):
                    _MEM[str(key)] = value
        _prune()
    except Exception:
        pass
    _LOADED = True


def _key(prompt: str, n) -> str:
    return hashlib.sha256((f"{n}|" + prompt).encode("utf-8", "ignore")).hexdigest()


def _save() -> None:
    _prune()
    # Drop oldest entries until the serialized file is within the bound.
    while _MEM:
        blob = json.dumps(_MEM, separators=(",", ":"))
        if len(blob.encode("utf-8")) <= _MAX_BYTES:
            _path().write_text(blob)
            return
        _MEM.popitem(last=False)


def cached_generate_list(chain, prompt: str, n=None):
    """Like MultiLLM(chain).generate_list, but for explicitly idempotent calls only."""
    import llm_providers as L
    _ensure_loaded()
    k = _key(prompt, n)
    with _LOCK:
        e = _MEM.get(k)
        if e and (time.time() - float(e.get("t") or 0) < _TTL):
            _MEM.move_to_end(k)
            v = e["v"]
            return type("Cached", (), {"expressions": list(v.get("expressions", [])),
                                       "provider": v.get("provider", "cache"), "model": v.get("model", "")})()
    res = L.MultiLLM(chain).generate_list(prompt, n=n)
    try:
        with _LOCK:
            _MEM[k] = {"t": time.time(), "v": {"expressions": list(res.expressions),
                                                  "provider": res.provider, "model": res.model}}
            _MEM.move_to_end(k)
            _save()
    except Exception:
        pass
    return res
