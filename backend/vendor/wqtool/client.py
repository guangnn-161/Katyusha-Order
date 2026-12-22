"""Authorized BRAIN research transport; deliberately no submit/PATCH API."""
from __future__ import annotations

import getpass
import math
import re
import threading
import time
import warnings
from datetime import date
from urllib.parse import urljoin, urlsplit

import numpy as np
import requests
from urllib3.util import Timeout

API = "https://api.worldquantbrain.com"


class BrainUnavailable(RuntimeError):
    """A bounded read could not reach BRAIN."""


class BrainRateLimited(BrainUnavailable):
    """A bounded read exhausted the provider retry window."""
    status = 429


class SessionGone(RuntimeError):
    def __init__(self, message, *, status=None):
        super().__init__(message)
        self.status = status


def api_url(value):
    absolute = urljoin(API + "/", value)
    u = urlsplit(absolute)
    if u.scheme != "https" or u.netloc.lower() != "api.worldquantbrain.com" or u.fragment:
        raise ValueError("BRAIN returned an unexpected API location.")
    return absolute


def persona_url(value):
    url = api_url(value)
    path = urlsplit(url).path
    if (not re.fullmatch(r"/authentication/[A-Za-z0-9_./~-]+", path)
            or any(part in {".", ".."} for part in path.split("/"))):
        raise ValueError("BRAIN returned an unexpected biometric challenge location.")
    return url


def session_vault_stamp(directories):
    from wqb_sub.vault import SessionVault

    stamp = []
    for directory in directories:
        try:
            info = SessionVault(directory).path.stat()
            stamp.append((info.st_mtime_ns, info.st_size))
        except OSError:
            stamp.append(None)
    return tuple(stamp)


def _profile(client):
    try:
        profile = client.get("/users/self").json()
    except ValueError:
        raise RuntimeError("BRAIN did not confirm the signed-in account.") from None
    if not isinstance(profile, dict) or not isinstance(profile.get("id"), str) or not profile["id"]:
        raise RuntimeError("BRAIN did not confirm the signed-in account.")
    return profile


def _restore_consultant(ace, expected_account, directories=()):
    from wqb_sub.brain import BrainClient, WQBError
    from wqb_sub.service import default_state_dir

    for state_dir in dict.fromkeys((*directories, default_state_dir())):
        if not (state_dir / "session.dpapi").is_file():
            continue
        client = WQ(requests.Session(), ace)
        restored = False
        try:
            BrainClient(state_dir, session=client.s)
            if not client.s.cookies:
                continue
            client.account = _profile(client)["id"]
            restored = expected_account is None or client.account == expected_account
            if restored:
                return client
        except SessionGone as error:
            if error.status != 401:
                raise
        except WQBError as error:
            if error.code != "SESSION_STORAGE":
                raise
        finally:
            if not restored:
                client.close()
    return None


def _notebook_account_config():
    from wqb_sub.vault import VaultError

    from .run_service import private_vault

    try:
        config = private_vault("config").load()
    except VaultError:
        return {}
    if config and config.get("version") == 1 and isinstance(config.get("account"), str) and config["account"]:
        return config
    return {}


def ensure_consultant_session(ace, current=None, *, force_login=False):
    """Use an active API session before asking for interactive authentication."""
    if ace.brain_api_url.rstrip("/") != API:
        raise RuntimeError("ACE must point to the official WorldQuant BRAIN API.")
    if current is not None and not force_login:
        try:
            account = _profile(current)["id"]
        except SessionGone as error:
            if error.status not in (None, 401):
                raise
        else:
            if account != current.account:
                raise RuntimeError("BRAIN returned a different account. Use step 1 to switch accounts.")
            return current

    from wqb_sub.vault import VaultError

    from .run_service import brain_session_vault, private_vault

    configured = _notebook_account_config()
    expected = None if force_login else (current.account if current is not None else configured.get("account"))
    directories = []
    if expected:
        directories.append(brain_session_vault(expected).state_dir)
    directories.append(private_vault("notebook_brain").state_dir)
    if expected:
        directories.append(private_vault("brain").state_dir)

    replacement = None if force_login else _restore_consultant(ace, expected, directories)
    if replacement is None:
        email, password = configured.get("email"), configured.get("password")
        if expected and expected == configured.get("account") and all(
            isinstance(value, str) and value for value in (email, password)
        ):
            replacement = login_consultant(ace, credentials=(email, password))
        else:
            replacement = login_consultant(ace)
        if expected and replacement.account != expected:
            replacement.close()
            raise RuntimeError("BRAIN trả về tài khoản khác. Dùng bước 1 nếu muốn đổi tài khoản.")
        vault = (brain_session_vault(replacement.account) if replacement.account == configured.get("account")
                 else private_vault("notebook_brain"))
        try:
            RunnerAuth.save_session(vault, replacement)
        except VaultError:
            warnings.warn("Không lưu được phiên API để dùng sau khi khởi động lại kernel.", RuntimeWarning,
                          stacklevel=2)
    if current is not None:
        current.close()
    return replacement


def login_consultant(ace, *, credentials=None, session_factory=requests.Session,
                     ask=input, secret=getpass.getpass, show=print):
    """Follow the ACE authentication handshake with a fresh, in-memory session."""
    if ace.brain_api_url.rstrip("/") != API:
        raise RuntimeError("ACE must point to the official WorldQuant BRAIN API.")
    session = session_factory()
    session.trust_env = False
    session.auth = None
    session.headers.pop("Authorization", None)
    try:
        if credentials is None:
            email = ask("Email tài khoản BRAIN Consultant: ").strip()
            password = secret("Mật khẩu BRAIN: ")
        else:
            email, password = credentials
        if not email or not password:
            raise ValueError("Email and password are required.")
        try:
            r = session.post(API + "/authentication", auth=(email, password), timeout=30, allow_redirects=False)
        except requests.RequestException:
            raise RuntimeError("Could not reach BRAIN authentication.") from None
        finally:
            del password
        if r.status_code == 401 and r.headers.get("WWW-Authenticate", "").strip().lower() == "persona":
            location = r.headers.get("Location")
            if not location:
                raise RuntimeError("BRAIN did not supply a biometric challenge location.")
            try:
                url = persona_url(location)
            except ValueError:
                raise RuntimeError("BRAIN returned an unexpected biometric challenge location.") from None
            show("Mở link BRAIN và tự hoàn tất xác minh khuôn mặt:")
            show(url)
            for _ in range(3):
                if ask("Xác minh xong bấm Enter. Nhập cancel để hủy: ").strip():
                    raise RuntimeError("Authentication cancelled.")
                try:
                    r = session.post(url, timeout=30, allow_redirects=False)
                except requests.RequestException:
                    raise RuntimeError("Could not confirm the BRAIN biometric challenge.") from None
                if r.status_code in (200, 201, 204):
                    break
                if r.status_code == 410:
                    raise RuntimeError("BRAIN biometric challenge expired. Rerun this cell.")
                if r.status_code not in (400, 401, 409):
                    raise RuntimeError(f"BRAIN biometric confirmation failed (HTTP {r.status_code}).")
            else:
                raise RuntimeError("BRAIN did not confirm biometric verification. Rerun this cell.")
        elif r.status_code not in (200, 201):
            raise RuntimeError(f"BRAIN authentication failed (HTTP {r.status_code}).")
        client = WQ(session, ace)
        profile = _profile(client)
        if "email" in profile and (
            not isinstance(profile["email"], str) or profile["email"].strip().casefold() != email.casefold()
        ):
            raise RuntimeError("BRAIN returned a profile with a different email.")
        client.account = profile["id"]
        return client
    except BaseException:
        session.cookies.clear()
        session.close()
        raise


class RunnerAuth:
    """Run the ACE handshake without blocking for terminal input."""

    def __init__(self, ace, account, vault, *, credentials=None, fallback_dirs=(), session_factory=requests.Session):
        if ace.brain_api_url.rstrip("/") != API:
            raise ValueError("Runner authentication requires the official BRAIN API.")
        self.ace, self.account, self.vault = ace, account, vault
        self.credentials, self.session_factory = credentials, session_factory
        self.fallback_dirs = fallback_dirs
        self.client = self.session = self.link = None
        self._saved_stamp = None

    @staticmethod
    def save_session(vault, client):
        with client._lock:
            cookies = [
                {key: getattr(cookie, key) for key in ("name", "value", "domain", "path", "secure", "expires")}
                for cookie in client.s.cookies
                if cookie.domain in {"", "api.worldquantbrain.com", ".api.worldquantbrain.com",
                                     "worldquantbrain.com", ".worldquantbrain.com"}
            ]
        if cookies:
            vault.save({"version": 1, "cookies": cookies})

    def clear(self):
        if self.session is not None:
            self.session.cookies.clear()
            self.session.close()
        self.client = self.session = self.link = None

    def _new_session(self):
        self.clear()
        self.session = self.session_factory()
        self.session.trust_env = False
        self.session.auth = None
        self.session.headers.pop("Authorization", None)
        return self.session

    def _request(self, method, path, **kwargs):
        try:
            return self.session.request(method, api_url(path), allow_redirects=False, timeout=20, **kwargs)
        except requests.RequestException:
            return None

    @staticmethod
    def _outcome(response, *, confirming=False):
        from .simulation_queue import delay_header

        if response is None:
            return "rate", 30
        if response.status_code == 429 or response.status_code >= 500:
            return "rate", delay_header(response.headers.get("Retry-After"), time.time(), 30)
        if response.status_code == 410:
            return "expired", 0
        if confirming and response.status_code in (200, 400, 401, 409):
            return "pending", 0
        return "denied", 0

    def _verify(self, *, restoring=False):
        from wqb_sub.vault import VaultError

        auth = self._request("GET", "/authentication")
        if auth is None:
            return self._outcome(auth)
        if auth.status_code in (204, 401):
            return "pending", 0
        if auth.status_code != 200:
            return self._outcome(auth)
        try:
            expiry = float(auth.json()["token"]["expiry"])
            if not math.isfinite(expiry) or expiry <= 0:
                return "pending", 0
        except (KeyError, ValueError, TypeError, OverflowError):
            return "denied", 0
        profile = self._request("GET", "/users/self")
        if profile is not None and profile.status_code == 401:
            return "pending", 0
        if profile is None or profile.status_code != 200:
            return self._outcome(profile)
        try:
            if profile.json()["id"] != self.account:
                return ("pending" if restoring else "denied"), 0
        except (KeyError, TypeError, ValueError):
            return "denied", 0
        self.client = WQ(self.session, self.ace)
        self.client.account = self.account
        self.link = None
        try:
            self.save_session(self.vault, self.client)
        except VaultError:
            warnings.warn("Phiên BRAIN đã xác thực nhưng không lưu được vào kho phiên.", RuntimeWarning,
                          stacklevel=2)
        return "verified", 0

    def _saved_directories(self):
        from wqb_sub.service import default_state_dir

        return tuple(dict.fromkeys((self.vault.state_dir, *self.fallback_dirs, default_state_dir())))

    def restore(self):
        from wqb_sub.brain import BrainClient, WQBError

        directories = self._saved_directories()
        self._saved_stamp = session_vault_stamp(directories)
        for directory in directories:
            session = self._new_session()
            try:
                BrainClient(directory, session=session)
            except WQBError as error:
                if error.code != "SESSION_STORAGE":
                    raise
                continue
            if session.cookies:
                outcome, delay = self._verify(restoring=True)
                if outcome != "pending":
                    if outcome == "rate":
                        self._saved_stamp = None
                    if outcome != "verified":
                        self.clear()
                    return outcome, delay
        self.clear()
        return "local", 0

    def open(self):
        outcome, delay = self.restore()
        if outcome != "local" or not self.credentials:
            return outcome, delay
        self._new_session()
        response = self._request("POST", "/authentication", auth=self.credentials)
        if response is None:
            return self._outcome(response)
        if response.status_code in (200, 201):
            return self._verify()
        if response.status_code == 401 and response.headers.get("WWW-Authenticate", "").strip().lower() == "persona":
            try:
                url = persona_url(response.headers.get("Location") or "")
            except ValueError:
                return "local", 0
            self.link = url
            return "pending", 0
        return self._outcome(response)

    def _restore_during_challenge(self):
        # Keep the original challenge session until a replacement has proved its identity.
        saved = RunnerAuth(self.ace, self.account, self.vault, fallback_dirs=self.fallback_dirs,
                           session_factory=self.session_factory)
        try:
            outcome, delay = saved.restore()
            self._saved_stamp = saved._saved_stamp
            if outcome == "verified":
                self.clear()
                self.session, self.client = saved.session, saved.client
                saved.session = saved.client = None
            return outcome, delay
        finally:
            saved.clear()

    def refresh_saved(self):
        if self._saved_stamp == session_vault_stamp(self._saved_directories()):
            return None
        return self._restore_during_challenge()

    def confirm(self):
        if not self.link:
            return self.restore()
        outcome, delay = self._verify()
        if outcome != "pending":
            return outcome, delay
        outcome, delay = self._restore_during_challenge()
        if outcome in {"verified", "rate"}:
            return outcome, delay

        response = self._request("POST", self.link)
        if response is not None and response.status_code in (200, 201, 204):
            return self._verify()
        return self._outcome(response, confirming=True)


def parse_pnl(body):
    if not isinstance(body, dict):
        return None
    schema = body.get("schema")
    if not isinstance(schema, dict) or not isinstance(schema.get("properties"), list):
        return None
    columns = [item.get("name") if isinstance(item, dict) else None for item in schema["properties"]]
    try:
        day_index, pnl_index = columns.index("date"), columns.index("pnl")
        pairs = sorted((date.fromisoformat(row[day_index]).isoformat(), float(row[pnl_index]))
                       for row in body.get("records") or [])
    except (ValueError, TypeError, IndexError, KeyError):
        return None
    if len(pairs) < 2 or len({day for day, _ in pairs}) != len(pairs):
        return None
    dates, cumulative = zip(*pairs)
    daily = np.diff(cumulative)
    return (list(dates[1:]), daily) if np.isfinite(daily).all() else None


class WQ:
    def __init__(self, session, ace):
        self.s = session
        self.ace = ace
        self._lock = threading.Lock()
        self.account = None
        self._closed = False

    def close(self):
        with self._lock:
            self._closed = True
            self.s.cookies.clear()
            self.s.close()

    def req(self, method, path, *, raw_status=False, **kwargs):
        url = api_url(path)
        endpoint = urlsplit(url).path
        if method != "GET" and (method not in {"OPTIONS", "POST"} or endpoint != "/simulations"):
            raise ValueError("Research notebook cannot submit or modify alphas.")
        if endpoint.rstrip("/").lower().endswith("/submit"):
            raise ValueError("Submission endpoints are disabled.")
        kwargs.setdefault("timeout", 45)
        for attempt in range(5):
            try:
                with self._lock:
                    if self._closed:
                        raise SessionGone("BRAIN session closed.")
                    r = self.s.request(method, url, allow_redirects=False, **kwargs)
            except requests.RequestException:
                if method == "POST":
                    raise RuntimeError("Simulation POST outcome uncertain; inspect BRAIN before retrying.") from None
                if attempt == 4:
                    raise BrainUnavailable("BRAIN request failed after bounded retries.") from None
                time.sleep(2 ** attempt)
                continue
            if r.status_code in (401, 403):
                raise SessionGone(
                    f"BRAIN access denied or session expired (HTTP {r.status_code}).",
                    status=r.status_code,
                )
            if 300 <= r.status_code < 400:
                raise RuntimeError("Unexpected BRAIN redirect.")
            if raw_status:
                return r
            if method != "POST" and (r.status_code == 429 or r.status_code >= 500):
                if attempt < 4:
                    try:
                        wait = max(1.0, min(60.0, float(r.headers.get("Retry-After", 2 ** attempt))))
                    except ValueError:
                        wait = 2 ** attempt
                    time.sleep(wait)
                    continue
            if method != "POST" and r.status_code == 429:
                raise BrainRateLimited("BRAIN query rate limited.")
            if method != "POST" and not r.ok:
                raise RuntimeError(f"BRAIN query failed (HTTP {r.status_code}).")
            return r
        raise RuntimeError("BRAIN temporarily unavailable.")

    def get(self, path, **kw):
        return self.req("GET", path, **kw)

    def bounded_get(self, path, deadline, clock):
        """One read. Let the caller schedule retries without holding the session lock."""
        url = api_url(path)
        if urlsplit(url).path.rstrip("/").lower().endswith("/submit"):
            raise ValueError("Submission endpoints are disabled.")
        remaining = deadline - clock()
        if remaining <= 0 or not self._lock.acquire(timeout=remaining):
            return None
        try:
            remaining = min(45, deadline - clock())
            if remaining <= 0:
                return None
            if self._closed:
                raise SessionGone("BRAIN session closed.")
            response = self.s.request("GET", url, allow_redirects=False,
                                      timeout=Timeout(total=remaining, connect=min(10, remaining)))
        except requests.RequestException:
            return None
        finally:
            self._lock.release()
        if response.status_code in (401, 403):
            raise SessionGone(f"BRAIN access denied or session expired (HTTP {response.status_code}).",
                              status=response.status_code)
        return response

    def options(self, path, **kw):
        return self.req("OPTIONS", path, **kw)

    def settings_catalog(self):
        try:
            rows = self.ace.get_instrument_type_region_delay(self)
            return rows.loc[rows["InstrumentType"] == "EQUITY"].to_dict("records")
        except (KeyError, TypeError, ValueError):
            raise RuntimeError("BRAIN returned an unrecognized simulation options catalog.") from None

    def operators_by_scope(self, scope: str) -> set[str]:
        if scope not in {"REGULAR", "SELECTION", "COMBO"}:
            raise ValueError(f"Unsupported BRAIN operator scope: {scope!r}")
        try:
            rows = self.ace.get_operators(self)
            names = set(rows.loc[rows["scope"] == scope, "name"].dropna())
        except (KeyError, TypeError, ValueError):
            raise RuntimeError("BRAIN returned an unrecognized operator catalog.") from None
        if not names or any(not isinstance(name, str) for name in names):
            raise RuntimeError(f"BRAIN did not return a valid {scope} operator catalog.")
        return names

    def regular_operators(self):
        return self.operators_by_scope("REGULAR")

    def datasets(self, region, universe, delay):
        return self._catalog("/data-sets", region, universe, delay)

    def fields(self, dataset: str, region: str, universe: str, delay: int) -> list[dict]:
        return self._catalog("/data-fields", region, universe, delay, **{"dataset.id": dataset})

    def _catalog(self, path, region, universe, delay, **filters):
        rows = {}
        offset, limit = 0, 50
        while True:
            data = self.get(path, params={"instrumentType": "EQUITY", "region": region,
                            "universe": universe, "delay": delay, "limit": limit, "offset": offset,
                            **filters}).json()
            page = data.get("results") if isinstance(data, dict) else None
            if not isinstance(page, list) or any(
                not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"] for row in page
            ):
                raise RuntimeError(f"Unexpected BRAIN catalog format for {path}.")
            count = data.get("count")
            offset += len(page)
            done = offset >= count if type(count) is int else len(page) < limit and not data.get("next")
            if not done and (not page or all(row["id"] in rows for row in page)):
                raise RuntimeError(f"BRAIN catalog pagination stopped making progress for {path}.")
            rows.update((row["id"], row) for row in page)
            if done:
                return list(rows.values())

    def simulation_payload(self, expr, region, universe, delay, neutralization, *, decay=0):
        return self.ace.generate_alpha(
            regular=expr, region=region, universe=universe, delay=delay,
            neutralization=neutralization, decay=decay, nan_handling="ON",
        )

    def post_simulations(self, payloads):
        return self.req("POST", "/simulations", json=payloads[0] if len(payloads) == 1 else payloads)

    def simulation_status(self, location):
        return self.req("GET", simulation_receipt(location), raw_status=True)

    def alpha_result(self, alpha_id):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", alpha_id):
            raise ValueError("Invalid Alpha ID.")
        return self.get(f"/alphas/{alpha_id}").json()

    def simulate(self, expr, region, universe, delay, neutralization, *, decay=0, max_wait=1800) -> dict:
        body = self.simulation_payload(expr, region, universe, delay, neutralization, decay=decay)
        t0 = time.time()
        while True:
            r = self.req("POST", "/simulations", json=body)
            if r.status_code == 429:           # concurrent-simulation limit: wait for a slot
                if time.time() - t0 > max_wait:
                    return {"error": "no simulation slot"}
                time.sleep(20)
                continue
            if r.status_code not in (200, 201):
                return {"error": f"simulation start HTTP {r.status_code}"}
            break
        loc = r.headers.get("Location")
        if not loc:
            return {"error": "no Location"}
        while time.time() - t0 < max_wait:
            p = self.get(loc)
            ra = min(60.0, float(p.headers.get("Retry-After", 0) or 0))
            if ra:
                time.sleep(ra)
                continue
            j = p.json()
            aid = j.get("alpha")
            if not aid:
                return {"error": (j.get("message") or j.get("status") or str(j))[:300]}
            a = self.get(f"/alphas/{aid}").json()
            if (a.get("regular") or {}).get("code", "").strip() != expr.strip():
                return {"error": "code mismatch"}
            return a
        return {"error": "timeout"}

    def pnl(self, aid: str) -> tuple[list[str], np.ndarray] | None:
        for _ in range(30):
            r = self.req("GET", f"/alphas/{aid}/recordsets/pnl", raw_status=True)
            ra = min(60.0, float(r.headers.get("Retry-After", 0) or 0))
            if ra:
                time.sleep(ra)
                continue
            if not r.ok:
                return None
            return parse_pnl(r.json())
        return None

    def pnl_status(self, aid, deadline, clock):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", aid):
            raise ValueError("Invalid Alpha ID.")
        return self.bounded_get(f"/alphas/{aid}/recordsets/pnl", deadline, clock)

    # ---------- check / submit ----------
    def check(self, aid: str, max_wait: int = 45) -> list[dict] | None:
        t0 = time.time()
        latest = None
        while time.time() - t0 < max_wait:
            r = self.get(f"/alphas/{aid}/check", timeout=120)
            ra = min(60.0, float(r.headers.get("Retry-After", 0) or 0))
            if ra:
                time.sleep(ra)
                continue
            if r.ok:
                checks = ((r.json().get("is") or {}).get("checks")) or []
                if checks:
                    latest = checks
                    if not any(c.get("result") == "PENDING" for c in checks):
                        return checks
            time.sleep(10)
        return latest

    def active(self) -> list[dict]:
        out, off = [], 0
        while True:
            j = self.get("/users/self/alphas", params={"status": "ACTIVE", "type": "REGULAR", "limit": 100,
                                                       "offset": off, "order": "-dateSubmitted"}).json()
            out += j.get("results", [])
            off += 100
            if off >= j.get("count", 0):
                return out


def simulation_receipt(value):
    if not isinstance(value, str) or not value:
        raise ValueError("BRAIN returned no simulation receipt.")
    url = api_url(value)
    parts = urlsplit(url)
    if parts.query or not re.fullmatch(r"/simulations/[A-Za-z0-9_-]+/?", parts.path):
        raise ValueError("BRAIN returned an invalid simulation receipt.")
    return url
