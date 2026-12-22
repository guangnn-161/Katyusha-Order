"""Brain engine adapter.

Reuses the battle-tested engine that already lives in `studio/` (ace_lib,
session_manager, wqb_data, keys) rather than duplicating ~2000 lines, and rebuilds only
the thin caching / session / retry layer the v2 HTTP modules need. The shared session
lives in `<repo>/session.pkl`, so v2 uses whatever session the user already has.

Everything here is import-safe: no network call happens at import time, and the engine
never triggers an interactive login (a headless server must fail cleanly instead).
"""

from __future__ import annotations

import os
import sys
import threading
import time
import json
import re
import uuid
from collections import OrderedDict
from contextvars import ContextVar
from pathlib import Path

from app.core.config import get_settings
from app.brain.vendor_path import ensure_vendor_path, resolve_secrets_dir

_settings = get_settings()
# Runtime modules live under backend/vendor.
_VENDOR = ensure_vendor_path()

# Persist the BRAIN session in the configured secrets dir (ACE_SECRETS_DIR or ~/secrets by default)
# so it survives app updates / folder swaps and is NEVER committed to git. Set this BEFORE importing
# session_manager (it reads the path at import time).
#
# IMPORTANT: ACE deliberately does NOT migrate a legacy session.pkl into this location. A missing
# canonical session is a normal signed-out state. Authentication may only begin from the explicit
# user login endpoints/buttons; startup must never resurrect or create a session implicitly.
_SECRETS = resolve_secrets_dir()
try:
    _SECRETS.mkdir(parents=True, exist_ok=True)
except Exception:
    pass
_SESSION = _SECRETS / "session.pkl"
os.environ.setdefault("ACE_SESSION_FILE", str(_SESSION))
import ace_lib as ace            # noqa: E402
import session_manager as sm     # noqa: E402
import wqb_data                  # noqa: E402
import keys as keymgr            # noqa: E402


def _no_interactive_login(*_a, **_k):
    raise RuntimeError("BRAIN session expired. Log in again from Settings, then retry.")


# In a headless server we must never fall into ace.start_session()'s input()/biometrics.
ace.start_session = _no_interactive_login
keymgr.load_into_env()


class SessionExpired(Exception):
    """Raised when an operation needs a session and none is valid."""


_lock = threading.Lock()
_FIELD_CACHE_MAX = max(1, min(16, int(os.environ.get("ACE_FIELD_CACHE_ENTRIES", "4") or 4)))
_cache: dict = {"operators": None, "fields": OrderedDict(), "options": None}
_OPTIONS_FILE = _settings.data_dir / "wqb_options.json"
_UI_SESSION_FILE = _SECRETS / "session-status.json"
_PROFILE_FILE = _SECRETS / "brain-profile.json"


def _file_has_content(path: Path) -> bool:
    """Race-safe existence/size check used for volatile session files.

    A session file can disappear between two filesystem syscalls (for example while the user
    clicks Sign out & lock and the UI is polling /session/status).  Missing, unreadable, replaced,
    or empty files are all a normal signed-out condition and must never escape as FileNotFoundError.
    One stat() call avoids the exists()->stat() TOCTOU window entirely.
    """
    try:
        return path.stat().st_size > 0
    except (FileNotFoundError, PermissionError, OSError):
        return False


def _signed_out_status() -> dict:
    return {
        "ok": False,
        "state": "none",
        "remaining": 0,
        "remaining_human": "",
        "status": "Session: none (login required)",
    }


def _load_ui_session_cache() -> dict:
    """Load only non-authorizing session state from an earlier process.

    A cached user id or a previously valid countdown is useful display metadata, but neither can
    prove that the current BRAIN token is still accepted. A new backend process must perform one
    live validation before returning ``ok: true`` to the workspace.
    """
    try:
        saved = json.loads(_UI_SESSION_FILE.read_text(encoding="utf-8"))
        if isinstance(saved, dict) and saved.get("state") in {"unknown", "expired"}:
            saved["ok"] = False
            return saved
    except Exception:
        pass
    return {}


def _save_ui_session_cache(state: dict) -> None:
    """Persist only status/expiry metadata; the authenticated session remains in session.pkl."""
    try:
        payload = {k: v for k, v in state.items() if k in {
            "ok", "state", "remaining", "remaining_human", "status", "_cached_at"
        }}
        tmp = _UI_SESSION_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, _UI_SESSION_FILE)
    except Exception:
        pass


_ui_session_cache: dict = _load_ui_session_cache()
_ui_session_refreshing = False
_session_generation_namespace = uuid.uuid4()


# ── session ──────────────────────────────────────────────────────────────────────────

def session_status() -> dict:
    """Lenient status for the UI: {ok, state, remaining, remaining_human}."""
    u = sm.ui_session()
    return {**u, "status": sm.status_line(),
            "remaining_human": sm.format_time(u.get("remaining", 0))}


def user_profile() -> dict:
    """Return the authenticated account identity without exposing credentials."""
    try:
        cached = json.loads(_PROFILE_FILE.read_text(encoding="utf-8"))
        session_mtime = _SESSION.stat().st_mtime
        if cached.get("session_mtime") == session_mtime and cached.get("user_id"):
            return {"user_id": cached["user_id"], "display_name": cached.get("display_name", "")}
    except Exception:
        pass
    s = require_session()
    response = s.get(f"{ace.brain_api_url}/users/self", timeout=15)
    response.raise_for_status()
    raw = response.json() if response.content else {}
    profile = {
        "user_id": str(raw.get("id") or raw.get("userId") or raw.get("username") or ""),
        "display_name": str(raw.get("name") or raw.get("displayName") or ""),
    }
    try:
        _PROFILE_FILE.write_text(json.dumps({**profile, "session_mtime": _SESSION.stat().st_mtime}), encoding="utf-8")
    except Exception:
        pass
    return profile


def result_owner(session) -> str:
    """Bind newly saved results to the authenticated session that created them."""
    import re

    try:
        response = session.get(f"{ace.brain_api_url}/users/self", timeout=12, allow_redirects=False)
        if response.status_code == 200:
            profile = response.json()
            owner = profile.get("id") or profile.get("userId")
            if isinstance(owner, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", owner):
                return owner
    except Exception:
        pass
    return ""


def cached_user_profile() -> dict:
    """Read identity metadata only when it belongs to the current session file."""
    try:
        cached = json.loads(_PROFILE_FILE.read_text(encoding="utf-8"))
        if cached.get("session_mtime") == _SESSION.stat().st_mtime:
            return {"user_id": cached.get("user_id", ""), "display_name": cached.get("display_name", "")}
    except Exception:
        pass
    return {}


def get_session_generation() -> str | None:
    """Identify the current session generation offline without reading its credentials."""
    try:
        session = _SESSION.stat()
    except OSError:
        return None
    if not session.st_size:
        return None
    fingerprint = f"{session.st_dev}:{session.st_ino}:{session.st_ctime_ns}:{session.st_mtime_ns}"
    with _lock:
        return str(uuid.uuid5(_session_generation_namespace, fingerprint))


def _advance_session_generation() -> None:
    global _session_generation_namespace
    with _lock:
        _session_generation_namespace = uuid.uuid4()


def ui_session_status(*, allow_refresh=True) -> dict:
    """Return instantly during startup when a persisted session exists.

    The network validation runs once in a daemon thread and replaces the optimistic
    state. This keeps the shell responsive when BRAIN's authentication endpoint is slow.
    """
    global _ui_session_refreshing
    now = time.time()
    # The non-secret timing cache must never manufacture a session after session.pkl was removed.
    if not _file_has_content(_SESSION):
        # The file may have been removed by explicit logout, external cleanup, or another process
        # while this request was starting. Clear local UI state and report signed out normally.
        _ui_session_cache.clear()
        return _signed_out_status()
    stale_answer = None
    if _ui_session_cache:
        answer = dict(_ui_session_cache)
        answer.pop("_generation", None)
        age = max(0, int(now - float(answer.pop("_cached_at", now))))
        if answer.get("state") == "valid":
            answer["remaining"] = max(0, int(answer.get("remaining") or 0) - age)
            answer["remaining_human"] = sm.format_time(answer["remaining"])
            if answer["remaining"] <= 0:
                answer["ok"] = False
                answer["state"] = "expired"
                answer["status"] = "Session: expired (login required)"
        if age < 30:
            return answer
        stale_answer = answer
    # Unknown is deliberately locked. A persisted session file is not sufficient authorization
    # until the background validator confirms it. The landing page shows a brief "checking" state.
    optimistic = {"ok": False, "state": "unknown", "remaining": 0,
                  "remaining_human": "checking…", "status": "Session: checking in background"}
    if not allow_refresh:
        return stale_answer or optimistic
    if not _ui_session_refreshing:
        _ui_session_refreshing = True
        def refresh_status():
            global _ui_session_refreshing
            try:
                generation = get_session_generation()
                fresh = session_status()
                if generation != get_session_generation():
                    return
                _ui_session_cache.clear()
                _ui_session_cache.update(fresh, _cached_at=time.time(), _generation=generation)
                _save_ui_session_cache(_ui_session_cache)
            finally:
                _ui_session_refreshing = False
        threading.Thread(target=refresh_status, daemon=True).start()
    return stale_answer or optimistic


def accept_authenticated_session(remaining: int, *, renewed=False) -> None:
    """Replace the engine-level UI cache immediately after a successful login."""
    from app.memetic.runtime import suspend_regular
    _advance_session_generation()
    if not renewed:
        suspend_regular()
    remaining = max(0, int(remaining or 0))
    fresh = {"ok": True, "state": "valid", "remaining": remaining,
             "remaining_human": sm.format_time(remaining),
             "status": f"Session: valid, {sm.format_time(remaining)} remaining",
             "_cached_at": time.time(), "_generation": get_session_generation()}
    _ui_session_cache.clear(); _ui_session_cache.update(fresh)
    _save_ui_session_cache(fresh)


def session_restart() -> dict:
    from app.core.jobs import jobs
    jobs.cancel_kinds({"super-adaptive"}, "Session reset")
    from app.memetic.runtime import suspend_regular
    suspend_regular()
    with _lock:
        _cache["operators"] = None
        _cache["fields"].clear()
        _cache["options"] = None
        _ui_session_cache.clear()
        try:
            _UI_SESSION_FILE.unlink(missing_ok=True)
        except Exception:
            pass
    result = sm.soft_reset()
    _advance_session_generation()
    return result


def session_logout() -> dict:
    """Destroy the local persisted BRAIN session and lock ACE Studio.

    This endpoint is deliberately non-interactive: it never authenticates or probes
    BRAIN.  It clears local session caches/profile metadata and removes both the
    canonical session.pkl and any known legacy repo/cwd copies that could otherwise
    be migrated back into ``~/secrets`` on the next process start.
    """
    from app.memetic.runtime import suspend_regular
    suspend_regular()
    from app.core.jobs import jobs

    # Ask BRAIN-dependent workers to stop before invalidating the shared session.
    protected = {
        "simulate", "batch-queue", "cross-region-sweep", "walk-forward",
        "evolution-study", "robustness-plan", "super-adaptive",
        "research-controller", "catalog-sync", "catalog-global-category",
    }
    cancelled = jobs.cancel_kinds(
        protected,
        "Stopped safely: user signed out of ACE Studio. Log in again before resuming.",
    )

    result = sm.hard_logout()
    if not result.get("ok"):
        return {**result, "cancelled_jobs": cancelled}
    _advance_session_generation()

    with _lock:
        _cache["operators"] = None
        _cache["fields"].clear()
        _cache["options"] = None
        _ui_session_cache.clear()
        for path in (_UI_SESSION_FILE, _PROFILE_FILE):
            try:
                path.unlink(missing_ok=True)
            except Exception:
                pass

    # Defensive legacy cleanup.  Old ACE versions persisted session.pkl in the repo
    # or current working directory; leaving one behind would allow startup migration
    # to silently recreate the canonical file after a user explicitly signed out.
    legacy_paths = {_settings.repo_root / "session.pkl", Path("session.pkl").resolve()}
    removed_legacy = 0
    for path in legacy_paths:
        try:
            if path != _SESSION and path.exists():
                path.unlink()
                removed_legacy += 1
        except Exception:
            # Canonical deletion already succeeded.  Surface a warning rather than
            # claiming the legacy path was deleted.
            result.setdefault("warnings", []).append(f"Could not remove legacy session file: {path}")

    return {
        **result,
        "cancelled_jobs": cancelled,
        "removed_legacy_session_files": removed_legacy,
    }


def session_or_none():
    try:
        return sm.get_session(login=False)
    except sm.SessionExpired:
        return None


def require_session():
    s = session_or_none()
    if s is None:
        raise SessionExpired("No active BRAIN session. Log in from Settings, then retry.")
    return s


def require_session_window(min_seconds: int = 600):
    """Refuse long BRAIN work when too little authenticated time remains."""
    state = session_status()
    remaining = int(state.get("remaining") or 0)
    if not state.get("ok") or remaining < min_seconds:
        raise SessionExpired(
            f"Your BRAIN session has {state.get('remaining_human') or 'less than 10 minutes'} remaining. "
            "Log in again before starting a simulation batch."
        )
    return require_session()


# ── retry wrapper ────────────────────────────────────────────────────────────────────

_TRACE_ID: ContextVar[str] = ContextVar("ace_trace_id", default="")

def set_trace_id(trace_id: str = "") -> None:
    """Attach an application/job trace; ContextVar propagates through FastAPI thread workers."""
    _TRACE_ID.set(str(trace_id or ""))

def current_trace_id() -> str:
    return str(_TRACE_ID.get() or "")

def _classify_brain_error(exc: Exception) -> str:
    """Stable, non-sensitive failure class used for retry policy and observability."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    text = str(exc).lower()
    if status in {401, 403} or any(x in text for x in ("unauthorized", "forbidden", "session expired", "login")):
        return "authentication"
    if status == 429 or "rate limit" in text or "too many requests" in text:
        return "rate_limit"
    if status and int(status) >= 500:
        return "platform_transient"
    if any(x in text for x in ("timeout", "timed out", "connection", "temporar", "try again")):
        return "platform_transient"
    if status and 400 <= int(status) < 500:
        return "platform_rejection"
    return "unknown"

def _redacted_error_summary(exc: Exception) -> str:
    """Keep diagnostics useful without persisting URLs, tokens, e-mails or payloads."""
    text = str(exc).replace("\n", " ")[:300]
    text = re.sub(r"https?://\S+", "<url>", text)
    text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "<email>", text)
    text = re.sub(r"(?i)(token|api[_ -]?key|authorization|bearer)[=: ]+\S+", r"\1=<redacted>", text)
    return text

def _record_brain_call(call_id: str, operation: str, status: str, attempts: int, duration_ms: float, error: Exception | None = None) -> None:
    """Best-effort ledger write. Observability must never make the platform call fail."""
    try:
        from app.db.base import SessionLocal
        from app.db.models import BrainCall
        with SessionLocal() as db:
            db.add(BrainCall(call_id=call_id, trace_id=current_trace_id(), operation=str(operation or "brain")[:160],
                             status=status, attempts=int(attempts), duration_ms=float(duration_ms),
                             error_class=_classify_brain_error(error) if error else "",
                             error_summary=_redacted_error_summary(error) if error else "", created_at=time.time()))
            db.commit()
    except Exception:
        pass

def brain_call(what: str, fn, *args, tries: int = 3, **kwargs):
    """Call BRAIN with typed retry behavior and durable, payload-free call telemetry."""
    call_id = "bc_" + uuid.uuid4().hex
    started = time.perf_counter(); last = None; attempts = 0
    tries = max(1, int(tries or 1))
    for attempt in range(tries):
        attempts = attempt + 1
        try:
            result = fn(*args, **kwargs)
            _record_brain_call(call_id, what, "ok", attempts, (time.perf_counter()-started)*1000.0)
            return result
        except Exception as e:  # noqa: BLE001
            last = e
            klass = _classify_brain_error(e)
            # Authentication and deterministic 4xx rejections cannot improve by retrying.
            if klass in {"authentication", "platform_rejection"}:
                break
            if attempt < tries - 1:
                time.sleep(1.0 * (attempt + 1))
    _record_brain_call(call_id, what, "error", attempts, (time.perf_counter()-started)*1000.0, last)
    klass = _classify_brain_error(last) if last else "unknown"
    if klass == "authentication":
        raise SessionExpired("BRAIN authentication is no longer valid. Log in again from Settings, then retry.") from last
    if klass == "rate_limit":
        raise RuntimeError(f"BRAIN rate-limited the {what} request after {attempts} attempt(s). Retry after capacity recovers.") from last
    if klass == "platform_rejection":
        raise RuntimeError(f"BRAIN rejected the {what} request. Check the experiment configuration before retrying.") from last
    raise RuntimeError(f"Could not load {what} from BRAIN after {attempts} attempt(s). Please try again in a moment.") from last


# ── options (instrument / region / delay / universe / neutralization) ────────────────

_campaign_catalog_scope: tuple | None = None


def verified_local_session() -> tuple[dict | None, str | None]:
    """Offline identity check. Neither the session file nor a cached profile proves validity."""
    generation = get_session_generation()
    cache = dict(_ui_session_cache)
    if not generation:
        return None, "SESSION_MISSING"
    if cache.get("state") == "expired":
        return None, "SESSION_EXPIRED"
    if not cache.get("ok") or cache.get("state") != "valid":
        return None, "SESSION_UNVERIFIED"
    if cache.get("_generation") != generation:
        return None, "SESSION_CHANGED"
    expiry = float(cache.get("_cached_at", 0)) + int(cache.get("remaining") or 0)
    if expiry <= time.time():
        return None, "SESSION_EXPIRED"
    account = cached_user_profile().get("user_id")
    if not isinstance(account, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", account):
        return None, "PROFILE_MISSING"
    if generation != get_session_generation():
        return None, "SESSION_CHANGED"
    return {"generation": generation, "account": account, "expires_at": expiry}, None


def campaign_scope_state() -> tuple[dict | None, str | None]:
    """Only a matrix fetched for this verified session can grant campaign access."""
    session, reason = verified_local_session()
    if not session:
        return None, reason
    scope = _campaign_catalog_scope
    if not scope:
        return None, "SNAPSHOT_MISSING"
    generation, account, regions = scope
    if session["generation"] != generation:
        return None, "SNAPSHOT_STALE"
    if session["account"] != account:
        return None, "ACCOUNT_CHANGED"
    if not regions:
        return None, "SNAPSHOT_EMPTY"
    return {**session, "regions": regions}, None


def campaign_scope_snapshot() -> dict | None:
    return campaign_scope_state()[0]


def get_options(refresh: bool = False) -> dict:
    global _campaign_catalog_scope
    generation = get_session_generation()
    if not refresh and _cache["options"] is not None:
        return _cache["options"]
    if not refresh and _OPTIONS_FILE.exists():
        try:
            import json
            _cache["options"] = json.loads(_OPTIONS_FILE.read_text())
            return _cache["options"]
        except Exception:
            pass
    owner = cached_user_profile().get("user_id")
    s = require_session()
    df = brain_call("options", ace.get_instrument_type_region_delay, s)
    records = []
    for _, r in df.iterrows():
        records.append({
            "instrument": str(r["InstrumentType"]),
            "region": str(r["Region"]),
            "delay": int(r["Delay"]),
            "universes": [str(u) for u in (r["Universe"] or [])],
            "neutralizations": [str(n) for n in (r["Neutralization"] or [])],
        })
    data = {"records": records}
    if generation != get_session_generation() or owner != cached_user_profile().get("user_id"):
        raise SessionExpired("The BRAIN session changed while refreshing market options.")
    if owner and generation:
        regions = {r["region"] for r in records if r["instrument"] == "EQUITY" and r["region"]}
        _campaign_catalog_scope = (generation, owner, tuple(sorted(regions)))
    try:
        import json
        _OPTIONS_FILE.write_text(json.dumps(data, indent=2))
    except Exception:
        pass
    _cache["options"] = data
    return data


_options_sync = {"done": False, "lock": threading.Lock(), "result": None}


def sync_options_once(force: bool = False) -> dict:
    """Refresh region/delay/universe options once per verified owner and session generation.

    The local file used to be written once and never refreshed, so regions or universes added to an
    account later never appeared. The fetched matrix replaces the local one only when it differs.
    """
    import json
    with _options_sync["lock"]:
        key = (get_session_generation(), cached_user_profile().get("user_id"))
        if _options_sync["done"] and _options_sync.get("key") == key and not force:
            return {**(_options_sync["result"] or {}), "cached": True}
        def canonical(data):
            rows = sorted((r["instrument"], r["region"], int(r["delay"]), tuple(sorted(r["universes"])),
                           tuple(sorted(r["neutralizations"]))) for r in (data or {}).get("records", []))
            return json.dumps(rows)
        local = None
        try:
            local = json.loads(_OPTIONS_FILE.read_text()) if _OPTIONS_FILE.exists() else None
        except Exception:
            local = None
        fresh = get_options(refresh=True)          # writes the file and cache
        changed = canonical(fresh) != canonical(local)
        _options_sync["key"] = key
        _options_sync["done"] = True
        _options_sync["result"] = {"changed": changed, "records": fresh.get("records", []),
                                   "regions": len({r["region"] for r in fresh.get("records", [])})}
        return dict(_options_sync["result"])


def valid_combo(instrument_type: str, region: str, delay, universe: str):
    """Correct (delay, universe) to a combination that actually exists for this instrument+region,
    using the fetched options. So a fetch works even when the selected universe/delay isn't valid
    for the region (e.g. JPN doesn't have TOP3000) — we snap to a real one instead of erroring."""
    try:
        delay = int(delay)
    except (TypeError, ValueError):
        delay = 1
    try:
        recs = [r for r in get_options().get("records", [])
                if r["instrument"] == instrument_type and r["region"] == region]
    except Exception:
        return region, delay, universe
    if not recs:
        return region, delay, universe            # unknown region — let the call try as-is
    delays = sorted({r["delay"] for r in recs})
    if delay not in delays:
        delay = delays[0]
    universes = [u for r in recs if r["delay"] == delay for u in r["universes"]]
    if universe not in universes and universes:
        universe = universes[0]
    return region, delay, universe


def valid_universes(instrument_type: str, region: str, delay: int | None = None) -> list[str]:
    """Universes BRAIN actually offers for the active instrument/region and, when provided, delay.
    Returns [] when options are unavailable so callers can preserve their current fallback behavior."""
    try:
        recs = [r for r in get_options().get("records", [])
                if r["instrument"] == instrument_type and r["region"] == region]
        if delay is not None:
            recs = [r for r in recs if int(r.get("delay", -999)) == int(delay)]
    except Exception:
        return []
    out=[]
    for r in recs:
        for u in r.get("universes", []):
            u=str(u)
            if u and u not in out: out.append(u)
    return out


def valid_neutralizations(instrument_type: str, region: str, delay: int | None = None) -> set:
    """The neutralizations BRAIN actually offers for the active instrument+region. When delay is
    provided, restrict to that exact market context. Empty set means 'unknown' (options not loaded),
    so callers should preserve their existing fallback instead of rejecting everything."""
    try:
        recs = [r for r in get_options().get("records", [])
                if r["instrument"] == instrument_type and r["region"] == region]
        if delay is not None:
            recs = [r for r in recs if int(r.get("delay", -999)) == int(delay)]
    except Exception:
        return set()
    return {str(n) for r in recs for n in r.get("neutralizations", [])}


# ── operators (cached) ───────────────────────────────────────────────────────────────

def operators_df():
    if _cache["operators"] is None:
        s = require_session()
        _cache["operators"] = brain_call("operators", ace.get_operators, s)
    return _cache["operators"]


# ── datasets ─────────────────────────────────────────────────────────────────────────

def _fetch_all_datasets(s, instrument_type, region, delay, universe, theme=None):
    """Every dataset BRAIN lists for a context, across all pages.

    BRAIN's /data-sets ``theme`` flag is a filter, not a preference: ``theme=false`` returns only
    datasets that are NOT in the current theme. Themes rotate, so filtering silently hid whole
    categories (all of 'fundamental' from October 2026). Discovery therefore never filters by theme.
    """
    import pandas as pd
    base = (ace.brain_api_url + "/data-sets?"
            + f"instrumentType={instrument_type}&region={region}&delay={delay}&universe={universe}")
    if theme is not None:
        base += f"&theme={'true' if theme else 'false'}"
    first = s.get(base); ace._check_rate_limit(first)
    body = first.json(); rows = list(body.get("results") or [])
    total = int(body.get("count") or 0)
    if total > len(rows):
        # Paginated response: collect the remaining pages, stopping if a page adds nothing new.
        seen = {r.get("id") for r in rows}; limit = 50
        while len(rows) < total:
            page = s.get(f"{base}&limit={limit}&offset={len(rows)}"); ace._check_rate_limit(page)
            fresh = [r for r in (page.json().get("results") or []) if r.get("id") not in seen]
            if not fresh:
                break
            rows.extend(fresh); seen.update(r.get("id") for r in fresh)
    if not rows:
        return pd.DataFrame()
    return ace.expand_dict_columns(pd.DataFrame(rows))


def get_datasets(region="USA", universe="TOP3000", delay=1, instrument_type="EQUITY",
                 theme=None, coverage_min=0.0, value_min=0.0, category="") -> list:
    import re
    import pandas as pd
    s = require_session()
    # Snap to a valid delay/universe for this region so the fetch doesn't fail on a mismatch.
    region, delay, universe = valid_combo(instrument_type, region, delay, universe)
    try:
        df = brain_call("datasets", _fetch_all_datasets, s, instrument_type=instrument_type,
                        region=region, delay=delay, universe=universe, theme=theme)
    except RuntimeError as e:
        # BRAIN returns nothing for a region/combo with no datasets -> pandas 'No objects to
        # concatenate'. That's an empty result, not a server error.
        if "No objects to concatenate" in str(e) or "concatenate" in str(e):
            return []
        raise
    if df is None or df.empty:
        return []
    # Ensure category_id/category_name are populated regardless of how BRAIN shaped the field. The
    # generic dict-expander only makes category_id when the FIRST row's category is a dict (a null
    # first row drops the whole column, and it can leave NaN on other rows), so when the raw
    # `category` object column is present we ALWAYS re-derive from it.
    def _cat(c, key):
        if isinstance(c, dict):
            return str(c.get(key) or "")
        return str(c) if (key == "id" and c is not None and str(c) != "nan") else ""
    if "category" in df.columns:
        df["category_id"] = df["category"].apply(lambda c: _cat(c, "id"))
        df["category_name"] = df["category"].apply(lambda c: _cat(c, "name"))
    else:
        if "category_id" not in df.columns:
            src = next((c for c in ("categoryId", "category.id", "categoryName", "category.name") if c in df.columns), None)
            if src:
                df["category_id"] = df[src].astype(str)
    if "coverage" in df.columns and coverage_min > 0:
        df = df[pd.to_numeric(df["coverage"], errors="coerce").fillna(0) >= coverage_min]
    if "valueScore" in df.columns and value_min > 0:
        df = df[pd.to_numeric(df["valueScore"], errors="coerce").fillna(0) >= value_min]
    if category:
        cats = {c.strip().lower() for c in re.split(r"[,\s]+", category) if c.strip()}
        cat_cols = [c for c in ("category_id", "category_name", "category",
                                "subcategory_id", "subcategory_name") if c in df.columns]
        if cats and cat_cols:
            mask = None
            for col in cat_cols:
                m = df[col].astype(str).str.lower().isin(cats)
                mask = m if mask is None else (mask | m)
            df = df[mask]
    if "valueScore" in df.columns:
        df = df.sort_values("valueScore", ascending=False)
    cols = [c for c in ["id", "name", "description", "coverage", "valueScore", "alphaCount",
                        "delay", "category_id", "category_name"] if c in df.columns]
    return _json_safe(df[cols].to_dict(orient="records"))


def datafields_present(region, delay, universe, instrument_type, ids, data_type="ALL") -> set:
    """Which of `ids` are REAL datafields in this region+universe, confirmed by BRAIN's
    region-specific /data-fields search (exact id match). Used by the cross-region sweep to
    verify data exists BEFORE simulating, instead of letting a doomed simulation fail. Snaps to a
    valid universe/delay for the region first, so the check uses the same combo the sim will."""
    want = {str(i).strip() for i in ids if str(i).strip()}
    if not want:
        return set()
    s = require_session()
    region, delay, universe = valid_combo(instrument_type, region, delay, universe)
    found = set()
    for fid in want:
        try:
            df = brain_call(f"datafield {fid}", ace.get_datafields, s,
                            instrument_type=instrument_type, region=region, delay=delay,
                            universe=universe, data_type=data_type, search=fid)
        except Exception:
            continue
        if df is not None and not getattr(df, "empty", True) and "id" in df.columns:
            if (df["id"].astype(str) == fid).any():
                found.add(fid)
    return found


# ── datafields (cached, deduped) ─────────────────────────────────────────────────────

def _dedup_fields(df):
    if df is None or getattr(df, "empty", True) or "id" not in df.columns:
        return df
    ids = df["id"].astype(str).str.strip()
    df = df[ids.ne("") & ids.ne("nan") & df["id"].notna()]
    return df.drop_duplicates(subset="id", keep="first").reset_index(drop=True)


def _fields_key(ids, region, universe, delay, itype, data_type, search):
    return f"{itype}|{region}|{universe}|{delay}|{data_type}|{search}|{','.join(sorted(ids))}"


FIELD_PAGE_SIZE = 50


def _throttled(response) -> int:
    """Number of HTTP 429 responses the session's automatic retry absorbed for this request."""
    history = getattr(getattr(getattr(response, "raw", None), "retries", None), "history", None) or ()
    return sum(1 for h in history if getattr(h, "status", None) == 429)


def fetch_dataset_fields(dataset_id: str, region="USA", universe="TOP3000", delay=1,
                         instrument_type="EQUITY", count_only: bool = False) -> dict:
    """Fetch one dataset's datafields for one exact context in a single pass.

    ``ace_lib.get_datafields`` requests page 0 once to read ``count`` and again for its rows, so
    every dataset cost one extra call (two calls for the majority that fit on one page). Page 0
    carries both. ``count_only`` returns after page 0, which is enough to verify a field set.
    Returns rows (id, description, type, coverage, dateCoverage, alphaCount, is_virgin,
    dataset_id), the reported count, and request/throttle counters.
    """
    s = require_session()
    region, delay, universe = valid_combo(instrument_type, region, delay, universe)
    base = (f"{ace.brain_api_url}/data-fields?instrumentType={instrument_type}&region={region}"
            f"&delay={int(delay)}&universe={universe}&dataset.id={dataset_id}&limit={FIELD_PAGE_SIZE}&offset=")
    stats = {"requests": 0, "throttled": 0}

    def page(offset: int) -> dict:
        for attempt in range(5):
            response = s.get(base + str(offset), headers={"Accept": "application/json;version=4.0"}, timeout=60)
            stats["requests"] += 1; stats["throttled"] += _throttled(response)
            response.raise_for_status()
            body = response.json() if response.content else {}
            if isinstance(body, dict) and "results" in body:
                return body
            time.sleep(2 * (attempt + 1))      # occasional body without results: same as ace_lib's retry
        raise RuntimeError(f"BRAIN returned no datafield results for {dataset_id} at offset {offset}")

    first = brain_call("datafields", page, 0)
    count = int(first.get("count") or 0)
    items = list(first.get("results") or [])
    if not count_only:
        for offset in range(FIELD_PAGE_SIZE, count, FIELD_PAGE_SIZE):
            items.extend(brain_call("datafields", page, offset).get("results") or [])
    rows, seen = [], set()
    for item in items:
        fid = str(item.get("id") or "").strip()
        if not fid or fid in seen:
            continue
        seen.add(fid)
        ds = item.get("dataset")
        alpha_count = item.get("alphaCount")
        rows.append({"id": fid, "description": item.get("description") or "", "type": item.get("type") or "MATRIX",
                     "coverage": item.get("coverage"), "dateCoverage": item.get("dateCoverage"),
                     "alphaCount": alpha_count, "is_virgin": alpha_count == 0,
                     "dataset_id": (ds.get("id") if isinstance(ds, dict) else ds) or dataset_id})
    return {"rows": [] if count_only else _json_safe(rows), "count": count, **stats}


def fetch_fields(dataset_ids, region="USA", universe="TOP3000", delay=1,
                 instrument_type="EQUITY", data_type="ALL", search="", inter_dataset_sleep: float | None = None):
    import pandas as pd
    if not dataset_ids:
        return pd.DataFrame(), 0
    # Snap to a valid delay/universe for the region so a mismatch doesn't fail the fetch.
    region, delay, universe = valid_combo(instrument_type, region, delay, universe)
    key = _fields_key(dataset_ids, region, universe, delay, instrument_type, data_type, search)
    if key in _cache["fields"]:
        # Small LRU only: the durable catalog DB is the source of truth.  Keeping every fetched
        # DataFrame alive made long catalog/research sessions grow without bound.
        df = _cache["fields"].pop(key)
        _cache["fields"][key] = df
        return df, int(df.attrs.get("raw_count", len(df)))
    s = require_session()
    try:
        # wqb_data historically sleeps 2 seconds *after every dataset*. ACE normally calls this
        # helper with one dataset at a time, so that sleep had no rate-limit benefit at all: there
        # was no next request inside the helper to pace. Avoid the artificial delay for single-ID
        # catalog tasks; retain a small caller-configurable pause only when a caller intentionally
        # batches multiple dataset IDs in one invocation.
        if inter_dataset_sleep is None:
            inter_dataset_sleep = 0.0 if len(dataset_ids) <= 1 else 0.25
        df = brain_call("datafields", wqb_data.fetch_datafields, dataset_ids, s=s,
                        instrument_type=instrument_type, region=region, delay=delay,
                        universe=universe, data_type=data_type, search=search,
                        sleep_time=max(0.0, float(inter_dataset_sleep)))
    except RuntimeError as e:
        if "concatenate" in str(e):
            return pd.DataFrame(), 0
        raise
    raw_n = 0 if (df is None or getattr(df, "empty", True)) else len(df)
    df = _dedup_fields(df)
    try:
        df.attrs["raw_count"] = raw_n
    except Exception:
        pass
    _cache["fields"][key] = df
    while len(_cache["fields"]) > _FIELD_CACHE_MAX:
        _cache["fields"].popitem(last=False)
    return df, raw_n


# ── alpha PnL / yearly stats (for the Results equity curve) ──────────────────────────

def alpha_pnl(alpha_id: str) -> dict:
    """Cumulative-PnL series for an alpha, plus max drawdown, for the equity curve."""
    s = require_session()
    try:
        df = brain_call("alpha PnL", ace.get_alpha_pnl, s, alpha_id)
    except Exception:
        return {"points": [], "max_drawdown": 0.0}
    if df is None or getattr(df, "empty", True):
        return {"points": [], "max_drawdown": 0.0}
    cols = list(df.columns)
    pnl_col = next((c for c in cols if str(c).lower() == "pnl"), None) or \
        next((c for c in cols if "pnl" in str(c).lower()), cols[-1])
    date_col = next((c for c in cols if "date" in str(c).lower()), cols[0])
    pts, peak, dd = [], -1e18, 0.0
    for _, r in df.iterrows():
        try:
            v = float(r[pnl_col])
        except (TypeError, ValueError):
            continue
        pts.append({"date": str(r[date_col])[:10], "pnl": round(v, 2)})
        peak = max(peak, v)
        dd = min(dd, v - peak)
    daily = [pts[i]["pnl"] - pts[i - 1]["pnl"] for i in range(1, len(pts))]
    import statistics
    wins = sum(1 for x in daily if x > 0)
    losses = sum(1 for x in daily if x < 0)
    longest_loss = cur = 0
    for x in daily:
        cur = cur + 1 if x < 0 else 0; longest_loss = max(longest_loss, cur)
    vol = statistics.pstdev(daily) if len(daily) > 1 else 0.0
    mean = statistics.fmean(daily) if daily else 0.0
    pnl_sharpe = (mean / vol * (252 ** .5)) if vol else None
    dates = [p["date"] for p in pts if p.get("date")]
    years = len({d[:4] for d in dates})
    return {"points": pts, "max_drawdown": round(dd, 2), "diagnostics": {
        "observations": len(daily), "start": dates[0] if dates else "", "end": dates[-1] if dates else "",
        "calendar_years": years, "positive_days": round(wins / len(daily), 4) if daily else None,
        "negative_days": round(losses / len(daily), 4) if daily else None,
        "longest_loss_streak": longest_loss, "daily_mean_pnl": round(mean, 4),
        "daily_pnl_volatility": round(vol, 4), "pnl_implied_sharpe": round(pnl_sharpe, 3) if pnl_sharpe is not None else None}}


def alpha_correlations(alpha_id: str, threshold: float = .7) -> dict:
    """Return signed min/max correlation distributions and submission checks for one alpha."""
    s = require_session()
    def summary(kind, fn, min_col, max_col):
        try: df = brain_call(f"{kind} correlation", fn, s, alpha_id)
        except Exception as e: return {"min": None, "max": None, "focus": None, "error": str(e).splitlines()[0][:160]}
        if df is None or getattr(df, "empty", True): return {"min": None, "max": None, "focus": None}
        def val(col):
            try: return _json_safe(float(df[col].iloc[0])) if col in df.columns else None
            except Exception: return None
        lo, hi = val(min_col), val(max_col)
        return {"min": lo, "max": hi, "focus": hi}
    self_corr = summary("self", ace.get_self_corr, "alpha_min_self_corr", "alpha_max_self_corr")
    prod_corr = summary("production", ace.get_prod_corr, "alpha_min_prod_corr", "alpha_max_prod_corr")
    try:
        tests_df = brain_call("submission checks", ace.get_check_submission, s, alpha_id)
        tests = _json_safe(tests_df.to_dict(orient="records")) if tests_df is not None and not getattr(tests_df, "empty", True) else []
    except Exception as e:
        tests = [{"test": "SUBMISSION_CHECKS", "result": "ERROR", "message": str(e).splitlines()[0][:160]}]
    return {"alpha_id": alpha_id, "threshold": threshold, "self": self_corr, "production": prod_corr,
            "submission_tests": tests}


def prod_corr(alpha_id: str, threshold: float = 0.7) -> dict:
    """The alpha's PRODUCTION correlation — its max correlation against the production/OS pool.
    This is the real submission gate: an alpha is only submittable when this is below the
    threshold (0.70). Returns {value, result, submittable}. value is None when BRAIN has no
    prod-corr yet (e.g. the alpha isn't finished computing)."""
    s = require_session()
    try:
        df = brain_call("prod correlation", ace.check_prod_corr_test, s, alpha_id, threshold)
    except Exception as e:  # noqa: BLE001
        return {"alpha_id": alpha_id, "value": None, "result": "ERROR",
                "submittable": False, "error": str(e).splitlines()[0][:160]}
    if df is None or getattr(df, "empty", True):
        return {"alpha_id": alpha_id, "value": None, "result": "NONE", "submittable": False}
    row = df.iloc[0].to_dict()
    val = _json_safe(row.get("value"))
    res = str(row.get("result") or "")
    return {"alpha_id": alpha_id, "value": val, "result": res,
            "threshold": threshold, "submittable": (res == "PASS")}


def alpha_yearly(alpha_id: str) -> list:
    """Per-year statistics for an alpha (Sharpe/returns/turnover by year)."""
    s = require_session()
    try:
        df = brain_call("yearly stats", ace.get_alpha_yearly_stats, s, alpha_id)
    except Exception:
        return []
    if df is None or getattr(df, "empty", True):
        return []
    return _json_safe(df.to_dict(orient="records"))


# ── json safety ──────────────────────────────────────────────────────────────────────

def _json_safe(x):
    import math
    if isinstance(x, float):
        return None if (math.isnan(x) or math.isinf(x)) else x
    if isinstance(x, dict):
        return {k: _json_safe(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_json_safe(v) for v in x]
    if isinstance(x, (str, bytes, bool, int)) or x is None:
        return x
    if hasattr(x, "item"):
        try:
            return _json_safe(x.item())
        except Exception:
            return str(x)
    return x
