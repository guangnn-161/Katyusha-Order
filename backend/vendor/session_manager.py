"""
session_manager.py — Single source of truth for the WorldQuant BRAIN session.

The rules enforced here (and nowhere else):

  1. session.pkl is the ONE persisted session. A missing/unreadable file is a normal
     signed-out state, never an exception and never a reason to auto-authenticate.
  2. The session is probed for validity with retries, so a transient network
     error is never mistaken for an expired token.
  3. Login is EXPLICIT-USER-ACTION ONLY through begin_login()/complete_login().
     Startup, polling, workers, get_session(), and recovery paths NEVER log in.
  4. An in-process single-flight lock + atomic pkl writes prevent duplicate user-initiated
     logins or corrupted persistence.
  5. Workers call require_session(): it returns the current session and NEVER
     logs in. If the token has genuinely expired mid-run it raises
     SessionExpired so the caller can pause and ask the human to re-authenticate.

Notebook usage (replaces the old try/except session block):

    import session_manager as sm
    s = sm.get_session()          # reuses a persisted session; never starts login
    print(sm.status_line())

Worker usage (never logs in):

    s = sm.require_session()      # raises SessionExpired if the token is dead
"""

from __future__ import annotations

import json
import logging
import os
import pickle
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urljoin

try:
    from app.brain.vendor_path import ensure_vendor_path, resolve_secrets_dir
    ensure_vendor_path()
    _DEFAULT_SECRETS = resolve_secrets_dir()
except Exception:
    _DEFAULT_SECRETS = Path(os.path.expanduser("~")) / "secrets"

import ace_lib as ace

logger = logging.getLogger("ace.session")

# The ONE persisted session. Defaults to ACE_SECRETS_DIR or ~/secrets; ACE_SESSION_FILE overrides it.
SESSION_FILE = os.environ.get("ACE_SESSION_FILE") or str(_DEFAULT_SECRETS / "session.pkl")

# Refresh proactively when a valid session has less than this many seconds left,
# but only on the login-capable path (get_session). Workers never refresh.
MIN_REMAINING_SECONDS = int(os.environ.get("ACE_MIN_REMAINING_SECONDS", "600"))

# How hard to probe before deciding a 0/blip is real. A genuinely expired token
# returns 401 immediately; only ambiguous (network/5xx) responses are retried.
PROBE_RETRIES = int(os.environ.get("ACE_PROBE_RETRIES", "3"))
PROBE_BACKOFF = float(os.environ.get("ACE_PROBE_BACKOFF", "3.0"))
PROBE_TIMEOUT = float(os.environ.get("ACE_PROBE_TIMEOUT", "30.0"))
UI_PROBE_TIMEOUT = float(os.environ.get("ACE_UI_PROBE_TIMEOUT", "8.0"))
LOGIN_REQUEST_TIMEOUT = float(os.environ.get("ACE_LOGIN_REQUEST_TIMEOUT", "30.0"))
# How long a VALID probe result is trusted before we ask BRAIN again. Between probes the UI's
# status polling computes the remaining time LOCALLY from the stored expiry (like reusing a
# session in a notebook), so /session/status polls no longer hit BRAIN on every tick.
PROBE_TTL = float(os.environ.get("ACE_PROBE_TTL", "300.0"))

# Probe states
VALID = "VALID"        # authenticated; seconds-remaining is meaningful
EXPIRED = "EXPIRED"    # server said unauthorized — a real re-login is required
UNKNOWN = "UNKNOWN"    # could not determine (network/5xx) — DO NOT re-login


class SessionExpired(Exception):
    """Raised on the worker path when the token is genuinely expired."""


_login_lock = threading.Lock()          # single-flight: only one login at a time
_state = {"session": None, "signed_out": False}


def _adopt_session(s, remaining: int) -> None:
    """Install a freshly authenticated session and replace every cached expiry value.

    Login already receives the authoritative lifetime from BRAIN.  Recording it here makes the
    next UI status request local and prevents the previous session's five-minute probe cache from
    leaking into the new countdown.
    """
    now = time.time()
    remaining = max(0, int(remaining or 0))
    _state.update(session=s, signed_out=False, last_state=VALID, last_probe_ts=now,
                  expiry_epoch=now + remaining, last_remaining=remaining)


# ─────────────────────────────────────────────────────────────────────────────
# Formatting
# ─────────────────────────────────────────────────────────────────────────────

def format_time(seconds) -> str:
    seconds = max(0, int(seconds or 0))
    hours, rem = divmod(seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes}m {seconds}s"
    if minutes > 0:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


# ─────────────────────────────────────────────────────────────────────────────
# Probe — the one place that distinguishes "expired" from "unreachable"
# ─────────────────────────────────────────────────────────────────────────────

def _probe(s, *, retries: int | None = None, timeout: float | None = None) -> tuple[str, int]:
    """
    Return (state, seconds_remaining).

    A 401 means the token is genuinely dead -> EXPIRED (login is warranted).
    A 2xx with a token.expiry means VALID. Anything else (timeout, connection
    error, 5xx) is treated as UNKNOWN after PROBE_RETRIES, so a network blip
    never forces a re-login.
    """
    url = ace.brain_api_url + "/authentication"
    attempts = PROBE_RETRIES if retries is None else max(1, int(retries))
    request_timeout = PROBE_TIMEOUT if timeout is None else max(1.0, float(timeout))
    for attempt in range(attempts):
        try:
            r = s.get(url, timeout=request_timeout)
        except Exception as e:  # noqa: BLE001 - any transport error is "unknown"
            logger.debug("Session probe attempt %d transport error: %s", attempt + 1, e)
            if attempt + 1 < attempts:
                time.sleep(PROBE_BACKOFF * (attempt + 1))
            continue

        if r.status_code == 401:
            return (EXPIRED, 0)

        if r.status_code // 100 == 2:
            try:
                expiry = int(r.json()["token"]["expiry"])
                return (VALID, expiry)
            except Exception as e:  # noqa: BLE001
                logger.debug("Session probe 2xx but unparseable body: %s", e)
                if attempt + 1 < attempts:
                    time.sleep(PROBE_BACKOFF * (attempt + 1))
                continue

        # 5xx / unexpected status — treat as transient
        logger.debug("Session probe attempt %d got status %s", attempt + 1, r.status_code)
        if attempt + 1 < attempts:
            time.sleep(PROBE_BACKOFF * (attempt + 1))

    return (UNKNOWN, 0)


def _cached_probe(s) -> tuple[str, int]:
    """Like _probe, but reuses a recent VALID result so the UI polling /session/status every 30s
    does NOT re-hit BRAIN's /authentication endpoint each time. Between probes the remaining time
    is computed locally from the stored expiry — exactly how a notebook reuses one session. We
    re-probe only when there is no cached result, it's older than PROBE_TTL, or time is running low."""
    now = time.time()
    exp = _state.get("expiry_epoch")
    last = _state.get("last_probe_ts", 0.0)
    if _state.get("last_state") == VALID and exp is not None:
        remaining = int(exp - now)
        if remaining > 90 and (now - last) < PROBE_TTL:
            return (VALID, remaining)            # served locally — no BRAIN request
    # UI status must stay responsive. One bounded request distinguishes an explicit 401 from a
    # transient network problem; UNKNOWN keeps the saved session and can be retried later.
    state, remaining = _probe(s, retries=1, timeout=UI_PROBE_TIMEOUT)
    _state["last_probe_ts"] = now
    if state == VALID:
        _state["last_state"] = VALID
        _state["expiry_epoch"] = now + remaining
    elif state == EXPIRED:
        _state["last_state"] = EXPIRED
        _state["expiry_epoch"] = None
    elif _state.get("last_state") == VALID and exp is not None and exp > now:
        # A timeout or BRAIN 5xx cannot revoke an earlier successful probe. Keep the
        # verified session until its known expiry, and retry soon rather than replacing
        # it with UNKNOWN and ejecting the user from an active workspace.
        _state["last_probe_ts"] = now - max(0.0, PROBE_TTL - 30.0)
        return (VALID, int(exp - now))
    else:
        _state["last_state"] = UNKNOWN
    return (state, remaining)


# ─────────────────────────────────────────────────────────────────────────────
# pkl I/O (atomic)
# ─────────────────────────────────────────────────────────────────────────────

def _load_pkl():
    """Load the persisted session without ever failing because the file disappeared.

    Logout and status polling can run concurrently, so existence + size checks are deliberately
    avoided. Opening the file is the single source of truth; any missing/empty/unreadable/corrupt
    result is simply treated as signed out.
    """
    try:
        with open(SESSION_FILE, "rb") as f:
            if os.fstat(f.fileno()).st_size <= 0:
                return None
            return pickle.load(f)
    except FileNotFoundError:
        return None
    except (OSError, EOFError, pickle.PickleError) as e:
        logger.warning("Could not read %s (%s); treating as no session.", SESSION_FILE, e)
        return None
    except Exception as e:  # noqa: BLE001 - malformed third-party session objects are non-fatal
        logger.warning("Could not deserialize %s (%s); treating as no session.", SESSION_FILE, e)
        return None


def _save_pkl(s) -> None:
    directory = os.path.dirname(os.path.abspath(SESSION_FILE)) or "."
    os.makedirs(directory, exist_ok=True)   # the home secrets dir may not exist yet
    fd, tmp = tempfile.mkstemp(dir=directory, suffix=".pkl.tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            pickle.dump(s, f)
        os.replace(tmp, SESSION_FILE)  # atomic on the same filesystem
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _login_and_store():
    """Disabled legacy automatic-login hook.

    Kept as a compatibility tripwire for old extensions: authentication is only allowed through
    begin_login()/complete_login(), which are invoked by explicit user actions in the UI.
    """
    raise RuntimeError(
        "Automatic BRAIN login is disabled. Use the user-initiated Sign in to BRAIN action."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────────────────────

def get_session(login: bool = False):
    """Return a reusable existing BRAIN session; never initiate authentication.

    ``login`` is retained only for backwards compatibility with older callers.  It no longer
    grants permission to authenticate.  The *only* authentication entry points are the explicit
    UI-driven :func:`begin_login` and :func:`complete_login` functions.

    VALID and UNKNOWN sessions are reused. Missing or genuinely expired sessions raise
    :class:`SessionExpired` so the UI can remain locked until the user chooses Sign in.
    """
    with _login_lock:
        s = None if _state.get("signed_out") else (_state.get("session") or _load_pkl())

        if s is not None:
            state, remaining = _probe(s)
            if state == VALID:
                _state["session"] = s
                logger.info("Reusing existing session (%s remaining).", format_time(remaining))
                return s
            if state == UNKNOWN:
                logger.warning(
                    "Session state UNKNOWN (network?). Reusing existing session; NOT logging in."
                )
                _state["session"] = s
                return s
            logger.info("Session token is genuinely expired; waiting for explicit user login.")

        if login:
            logger.warning(
                "get_session(login=True) requested automatic authentication, but ACE disables "
                "automatic login. Use the user-initiated login UI instead."
            )
        raise SessionExpired(
            "No valid BRAIN session. Authentication must be initiated explicitly by the user."
        )


def require_session():
    """
    Worker-facing accessor. Returns the current session and NEVER logs in.
    Raises SessionExpired if the token is genuinely dead so the caller can pause
    the run and trigger a human re-auth instead of silently starting a session.
    """
    s = None if _state.get("signed_out") else (_state.get("session") or _load_pkl())
    if s is None:
        raise SessionExpired("No session loaded. Call get_session() first.")
    state, _ = _probe(s)
    if state == EXPIRED:
        raise SessionExpired("Session token expired mid-run. Pause and re-authenticate.")
    # VALID or UNKNOWN -> keep working with what we have.
    _state["session"] = s
    return s


def remaining_seconds() -> int:
    """Best-effort seconds remaining on the current session (0 if unknown/expired)."""
    s = None if _state.get("signed_out") else (_state.get("session") or _load_pkl())
    if s is None:
        return 0
    state, remaining = _probe(s)
    return remaining if state == VALID else 0


def status_line() -> str:
    s = None if _state.get("signed_out") else (_state.get("session") or _load_pkl())
    if s is None:
        return "Session: none (login required)"
    state, remaining = _cached_probe(s)
    if state == VALID:
        return f"Session: valid, {format_time(remaining)} remaining"
    if state == UNKNOWN:
        return "Session: present but unreachable (network); reusing without login"
    return "Session: expired (re-auth required)"


def ui_session() -> dict:
    """Lenient status for the UI: as long as the pkl holds a session that is not
    definitively expired (server 401), report it as present. Network blips
    (UNKNOWN) keep the last-known remaining time instead of dropping to 'none'."""
    s = None if _state.get("signed_out") else (_state.get("session") or _load_pkl())
    if s is None:
        return {"ok": False, "state": "none", "remaining": 0}
    state, remaining = _cached_probe(s)
    if state == VALID:
        _state["session"] = s
        _state["last_remaining"] = remaining
        return {"ok": True, "state": "valid", "remaining": remaining}
    if state == UNKNOWN:
        _state["session"] = s
        exp = _state.get("expiry_epoch")
        rem = max(0, int(exp - time.time())) if exp else _state.get("last_remaining", 0)
        # UNKNOWN is reusable by established backend workers during a transient network failure,
        # but it is not authentication evidence for mounting a new UI workspace. Only a live
        # VALID probe may cross the frontend authentication boundary.
        return {"ok": False, "state": "unknown", "remaining": rem}
    return {"ok": False, "state": "expired", "remaining": 0}


# ─────────────────────────────────────────────────────────────────────────────
# Web-friendly biometrics login (two steps, no blocking input())
#
# Mirrors ace_lib.start_session's persona branch but split so a UI can:
#   1) begin_login() -> get the biometrics URL to open in the browser
#   2) (user completes biometrics)
#   3) complete_login() -> POST confirms (201) and the pkl is written
# ─────────────────────────────────────────────────────────────────────────────

_CRED_FILE = os.path.join(os.path.expanduser("~"), "secrets", "platform-brain.json")
_pending: dict = {"session": None, "location": None}


def _have_credentials() -> bool:
    if os.environ.get("BRAIN_CREDENTIAL_EMAIL") and os.environ.get("BRAIN_CREDENTIAL_PASSWORD"):
        return True
    try:
        return os.path.getsize(_CRED_FILE) > 2
    except OSError:
        return False


def credentials_available() -> bool:
    """Report whether reusable credentials exist without exposing either value."""
    return _have_credentials()


def _write_credentials(email: str, password: str) -> None:
    os.makedirs(os.path.dirname(_CRED_FILE), exist_ok=True)
    with open(_CRED_FILE, "w") as f:
        json.dump({"email": email, "password": password}, f)


def _matches_login_owner(session, expected_owner):
    if expected_owner is None:
        return True
    try:
        response = session.get(ace.brain_api_url + "/users/self", timeout=UI_PROBE_TIMEOUT, allow_redirects=False)
        if response.status_code == 200:
            body = response.json()
            return (body.get("id") or body.get("userId")) == expected_owner
    except Exception:
        pass
    return False


def begin_login(email: str = None, password: str = None, *, credentials=None, expected_owner=None) -> dict:
    """
    Start authentication. Returns one of:
      {"state": "done", "remaining": int}
      {"state": "biometrics", "url": "<open this in the browser>"}
      {"state": "error", "message": str}
    """
    import platform_log as plog
    with _login_lock:
        _pending.update(session=None,location=None,expires_at=float("inf"),expected_owner=expected_owner)
        if email and password:
            _write_credentials(email, password)
            plog.info("session", "Saved local credentials.")
        if credentials is None and not _have_credentials():
            plog.warn("session", "Login attempted with no email/password and no stored credentials.")
            return {"state": "error",
                    "message": "Enter your BRAIN email and password, then click Begin login."}
        plog.info("session", "Authenticating with BRAIN… (this can take 10–30s)")
        t0 = time.time()
        try:
            s = ace.SingleSession()
            s.auth = credentials if credentials is not None else ace.get_credentials()
            r = s.post(ace.brain_api_url + "/authentication", timeout=LOGIN_REQUEST_TIMEOUT, allow_redirects=False)
        except Exception:  # noqa: BLE001
            plog.error("session", "Authentication request failed.")
            return {"state": "error",
                    "message": "Could not reach BRAIN. Check your internet connection and try again."}
        dt = time.time() - t0
        (plog.warn if dt > 20 else plog.info)("session", f"BRAIN responded in {dt:.0f}s (status {r.status_code}).")

        if r.status_code == 201 or r.status_code // 100 == 2:
            if not _matches_login_owner(s, expected_owner):
                s.close()
                return {"state": "error", "message": "BRAIN could not verify the linked account."}
            _save_pkl(s)
            state, remaining = _probe(s, retries=1, timeout=UI_PROBE_TIMEOUT)
            if state != VALID:
                remaining = 3600
            _adopt_session(s, remaining)
            plog.info("session", "Logged in directly — session saved.")
            return {"state": "done", "remaining": remaining}

        if r.status_code == 429:
            wait=r.headers.get("Retry-After","")
            return {"state":"error","message":"Wait before retrying login.",
                    "retry_after":int(wait) if wait.isdecimal() else 60}
        if r.status_code == 401:
            if r.headers.get("WWW-Authenticate") == "persona":
                location = urljoin(r.url, r.headers.get("Location",""))
                # Keep the provider deadline if shorter than the local five-minute window.
                from email.utils import parsedate_to_datetime
                deadline=time.time()+300
                try:
                    if r.headers.get("Expires"):
                        deadline=min(deadline,parsedate_to_datetime(r.headers["Expires"]).timestamp())
                except (TypeError,ValueError,OverflowError):
                    pass
                if deadline<=time.time() or not r.headers.get("Location"):
                    return {"state":"error","message":"Challenge expired or missing."}
                _pending["expires_at"] = deadline
                _pending["session"] = s
                _pending["location"] = location
                plog.info("session", "Biometrics required — open the link, finish it, then click Finish login.")
                return {"state": "biometrics", "url": location, "expires_at":deadline}
            plog.error("session", "Incorrect email or password.")
            return {"state": "error", "message": "Incorrect email or password."}

        plog.error("session", f"Unexpected auth status {r.status_code}.")
        return {"state": "error", "message": f"Unexpected status {r.status_code}. Try again or Restart."}


def complete_login() -> dict:
    """
    Confirm a biometrics login. Call after the user finishes biometrics in the
    browser (the notebook equivalent of pressing Enter). Returns:
      {"state": "done", "remaining": int}   -> pkl written
      {"state": "pending", "message": str}  -> not complete yet, retry
      {"state": "error", "message": str}
    """
    import platform_log as plog
    with _login_lock:
        s = _pending["session"]
        location = _pending["location"]
        if time.time()>=_pending.get("expires_at",float("inf")):
            _pending.clear()
            _pending.update(session=None,location=None)
            return {"state":"error","message":"Challenge expired. Begin login again."}
        if s is None or location is None:
            plog.warn("session", "Finish login clicked but no login is in progress — click Begin login first.")
            return {"state": "error", "message": "No login in progress. Click Begin login first."}
        try:
            r = s.post(location, timeout=LOGIN_REQUEST_TIMEOUT, allow_redirects=False)
        except Exception:  # noqa: BLE001
            plog.error("session", "Biometrics confirmation failed.")
            return {"state": "error", "message": "Confirmation request failed."}
        if r.status_code == 201:
            if not _matches_login_owner(s, _pending.get("expected_owner")):
                _pending.update(session=None, location=None)
                s.close()
                return {"state": "error", "message": "BRAIN could not verify the linked account."}
            _save_pkl(s)
            # The 201 itself proves that biometrics succeeded. Use one short authenticated probe
            # for the exact expiry; if that endpoint is temporarily slow, adopt a conservative
            # lifetime and let normal status polling refine it without trapping the login UI.
            state, remaining = _probe(s, retries=1, timeout=UI_PROBE_TIMEOUT)
            if state != VALID:
                remaining = 3600
            _adopt_session(s, remaining)
            _pending["session"] = None
            _pending["location"] = None
            plog.info("session", "Biometrics confirmed — session saved.")
            return {"state": "done", "remaining": remaining}
        plog.warn("session", "Biometrics not finished yet — complete it in the browser, then click Finish again.")
        return {"state": "pending",
                "message": "Biometrics not complete yet. Finish in the browser, then retry."}


def soft_reset() -> dict:
    """Drop the in-memory session and any half-finished login, then reload from the
    pkl on disk. Fixes a stuck/stale session WITHOUT restarting the process."""
    import platform_log as plog
    with _login_lock:
        _pending["session"] = None
        _pending["location"] = None
        _state["session"] = None
        _state["signed_out"] = False
        _state["session"] = _load_pkl()
    plog.info("session", "Soft restart — in-memory session cleared and reloaded from disk.")
    return ui_session()


def hard_logout() -> dict:
    """Permanently sign out of the current local ACE workspace.

    This is intentionally different from :func:`soft_reset`.  It clears every
    in-process session/login reference and removes the persisted ``session.pkl``
    from disk.  It never starts a login or probes BRAIN.  Research data and saved
    non-session credentials are untouched.

    The delete is verified before returning success so the UI can truthfully warn
    the user that the next ACE use requires a fresh BRAIN login.
    """
    import platform_log as plog

    with _login_lock:
        current = _state.get("session")
        _pending["session"] = None
        _pending["location"] = None
        _state.clear()
        _state["session"] = None
        _state["signed_out"] = True

        # Close the requests.Session when supported.  This is best-effort only;
        # the important security boundary is clearing memory + deleting the pkl.
        try:
            if current is not None and hasattr(current, "close"):
                current.close()
        except Exception:
            pass

        deleted = False
        try:
            os.remove(SESSION_FILE)
            deleted = True
        except FileNotFoundError:
            # Already absent is the desired signed-out state. This also handles a concurrent
            # remover without turning a harmless filesystem race into a logout failure.
            deleted = False
        except OSError as exc:
            plog.error("session", f"Could not remove persisted BRAIN session: {exc}")
            return {
                "ok": False,
                "state": "error",
                "message": "Could not remove the saved BRAIN session. ACE remains locked; close ACE and remove the session file manually before continuing.",
            }

        if os.path.exists(SESSION_FILE):
            plog.error("session", "Persisted BRAIN session still exists after sign-out request.")
            return {
                "ok": False,
                "state": "error",
                "message": "Saved BRAIN session still exists after sign out.",
            }

    plog.info("session", "Signed out — in-memory BRAIN session cleared and persisted session.pkl removed.")
    return {
        "ok": True,
        "state": "signed_out",
        "deleted_session_file": deleted,
        "message": "Signed out. A fresh BRAIN login is required before ACE Studio can be used again.",
    }
