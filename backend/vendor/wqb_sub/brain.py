"""Bounded HTTP adapter for the supplied WorldQuant BRAIN API contract.

Credentials exist only for an explicit authentication POST. Cookies and pending
Persona challenges are stored with current-user Windows DPAPI. Raw upstream
errors, headers, authentication bodies and exception messages are never exposed.
"""

from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
from pathlib import Path
import time
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import requests

from .vault import SessionVault, VaultError


ORIGIN = "https://api.worldquantbrain.com"


class WQBError(Exception):
    def __init__(self, code: str, message: str, retry_after: float | None = None, status: int | None = None):
        self.code = code
        self.message = message
        self.retry_after = retry_after
        self.status = status
        super().__init__(message)

    def to_dict(self) -> dict:
        result = {"code": self.code, "message": self.message}
        if self.retry_after is not None:
            result["retry_after"] = self.retry_after
        if self.status is not None:
            result["status"] = self.status
        return result


def _safe_url(path: str) -> str:
    if not isinstance(path, str) or not path or "\\" in path or any(ord(c) < 33 or ord(c) == 127 for c in path):
        raise WQBError("INVALID_URL", "Only unambiguous BRAIN API URLs are allowed.")
    if path.startswith("//"):
        raise WQBError("INVALID_URL", "Only BRAIN API URLs are allowed.")
    try:
        parts = urlsplit(urljoin(ORIGIN + "/", path))
        if (parts.scheme != "https" or parts.hostname != "api.worldquantbrain.com"
                or parts.port not in (None, 443) or parts.username is not None
                or parts.password is not None or parts.fragment):
            raise ValueError
    except ValueError:
        raise WQBError("INVALID_URL", "Only HTTPS URLs on the BRAIN API origin are allowed.") from None
    return urlunsplit(("https", "api.worldquantbrain.com", parts.path, parts.query, ""))


def _retry_after(headers) -> float:
    value = headers.get("Retry-After")
    if value is None:
        return 0.0
    try:
        seconds = float(value)
        if not math.isfinite(seconds):
            return 0.0
        return max(0.0, seconds)
    except (TypeError, ValueError):
        try:
            date = parsedate_to_datetime(str(value))
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(0.0, (date - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0.0


class BrainClient:
    MAX_INLINE_WAIT = 5.0
    RETRY_STATUSES = {429, 500, 502, 503, 504}

    def __init__(self, state_dir: Path, session=None, timeout=30, retries=3):
        if not 0 < timeout <= 300 or not isinstance(retries, int) or not 0 <= retries <= 10:
            raise ValueError("timeout must be in (0, 300] and retries must be between 0 and 10.")
        self.session = session if session is not None else requests.Session()
        self.timeout = timeout
        self.retries = retries
        self.vault = SessionVault(Path(state_dir))
        self._challenge: str | None = None
        self._vault_revision = None
        # requests otherwise applies .netrc credentials and environment proxies.
        self.session.trust_env = False
        self.session.auth = None
        for name in list(self.session.headers):
            if name.lower() in {"authorization", "proxy-authorization"}:
                del self.session.headers[name]
        self.session.headers.update({"Accept": "application/json", "User-Agent": "WQB_Sub/0.1"})
        self.reload_session(force=True)

    def _revision(self):
        try:
            return self.vault.revision()
        except VaultError:
            raise WQBError("SESSION_STORAGE", "The encrypted session metadata could not be read.") from None

    def reload_session(self, *, force=False) -> bool:
        """Notice a local CLI login/logout without restarting the running service.

        The application service serializes use of this client. Atomic file
        replacement plus a before/after revision check avoids adopting a partial
        update. A corrupt replacement clears stale in-memory authentication.
        """
        revision = self._revision()
        if not force and revision == self._vault_revision:
            return False
        try:
            for _ in range(3):
                revision = self._revision()
                stored = self.vault.load()
                if revision == self._revision():
                    break
            else:
                raise VaultError("Session storage changed during reload.")
            self.session.cookies.clear()
            self._challenge = None
            if stored:
                self._restore(stored)
            self._vault_revision = revision
            return True
        except (VaultError, WQBError):
            self.session.cookies.clear()
            self._challenge = None
            raise WQBError("SESSION_STORAGE", "The encrypted session cannot be read; sign in again after removing it.") from None

    def _restore(self, stored: dict):
        if stored.get("version") != 1 or not isinstance(stored.get("cookies"), list):
            raise VaultError("Unsupported encrypted session format.")
        if len(stored["cookies"]) > 200:
            raise VaultError("Unsupported encrypted session format.")
        for item in stored["cookies"]:
            if not isinstance(item, dict):
                raise VaultError("Unsupported encrypted session format.")
            domain = item.get("domain", "")
            if domain not in {"", "api.worldquantbrain.com", ".api.worldquantbrain.com", "worldquantbrain.com", ".worldquantbrain.com"}:
                continue
            if not all(isinstance(item.get(key), str) and len(item[key]) <= 8192 for key in ("name", "value")):
                raise VaultError("Unsupported encrypted session format.")
            try:
                self.session.cookies.set_cookie(requests.cookies.create_cookie(
                    name=item["name"], value=item["value"], domain=domain,
                    path=item.get("path", "/"), secure=bool(item.get("secure", True)),
                    expires=item.get("expires"), rest=item.get("rest", {}),
                ))
            except (ValueError, TypeError, KeyError):
                raise VaultError("Unsupported encrypted session format.") from None
        challenge = stored.get("challenge")
        if challenge:
            self._challenge = self._challenge_url(challenge)

    def _persist(self):
        if self._revision() != self._vault_revision:
            # A different process completed a newer local login while this
            # request was in flight. Adopt it, never overwrite it with old cookies.
            self.reload_session(force=True)
            return
        cookies = []
        for cookie in self.session.cookies:
            cookies.append({"name": cookie.name, "value": cookie.value, "domain": cookie.domain,
                            "path": cookie.path, "secure": cookie.secure, "expires": cookie.expires,
                            "rest": cookie._rest})
        try:
            self.vault.save({"version": 1, "cookies": cookies, "challenge": self._challenge},
                            expected_revision=self._vault_revision)
            # A failed conditional write or an immediate later replacement both
            # mean adopting current storage instead of retaining stale cookies.
            self.reload_session(force=True)
        except VaultError:
            raise WQBError("SESSION_STORAGE", "The authentication session could not be saved securely.") from None

    def _request(self, method: str, path: str, *, params=None, payload=None, auth=None):
        self.reload_session()
        url = _safe_url(path)
        # Credentials may only be attached to this single explicit POST.
        if auth is not None and (method != "POST" or url != ORIGIN + "/authentication"):
            raise WQBError("AUTH_BOUNDARY", "Credentials may only be used at the authentication endpoint.")
        attempts = self.retries + 1 if method == "GET" else 1
        for attempt in range(attempts):
            kwargs = {"timeout": self.timeout, "allow_redirects": False}
            if params is not None:
                kwargs["params"] = params
            if payload is not None:
                kwargs["json"] = payload
            if auth is not None:
                kwargs["auth"] = auth
            try:
                response = self.session.request(method, url, **kwargs)
            except (requests.RequestException, ValueError, UnicodeError):
                if method == "POST" and url == ORIGIN + "/simulations":
                    raise WQBError("SUBMISSION_UNCERTAIN", "The simulation POST outcome is unknown. Reconcile it before retrying.") from None
                if method == "GET" and attempt + 1 < attempts:
                    time.sleep(min(2 ** attempt, self.MAX_INLINE_WAIT))
                    continue
                raise WQBError("RETRY_LATER", "The BRAIN API could not be reached.", retry_after=5.0) from None
            status = response.status_code
            if 300 <= status < 400:
                raise WQBError("REDIRECT_REFUSED", "The BRAIN API returned a redirect that was not followed.", status=status)
            if method == "POST" and url == ORIGIN + "/simulations" and status >= 500:
                raise WQBError("SUBMISSION_UNCERTAIN", "The simulation POST outcome is unknown. Reconcile it before retrying.", status=status)
            if method == "GET" and status in self.RETRY_STATUSES:
                delay = (_retry_after(response.headers) if response.headers.get("Retry-After") is not None
                         else float(min(2 ** attempt, self.MAX_INLINE_WAIT)))
                if attempt + 1 < attempts and delay <= self.MAX_INLINE_WAIT:
                    time.sleep(delay)
                    continue
                code = "RATE_LIMITED" if status == 429 else "RETRY_LATER"
                raise WQBError(code, "The BRAIN API requested a later retry.", retry_after=delay, status=status)
            return response
        raise AssertionError("Unreachable HTTP retry state")

    def _check_response(self, response):
        status = response.status_code
        if 200 <= status < 300:
            return
        if status == 401:
            raise WQBError("AUTH_REQUIRED", "Sign in or complete the pending authentication challenge.", status=status)
        if status == 403:
            raise WQBError("AUTH_DENIED", "The BRAIN API denied access to this operation.", status=status)
        if status == 429:
            raise WQBError("RATE_LIMITED", "The BRAIN API rate limit was reached.", retry_after=_retry_after(response.headers) or 5.0, status=status)
        raise WQBError("UPSTREAM_ERROR", "The BRAIN API rejected this request.", status=status)

    def _json(self, response):
        self._check_response(response)
        try:
            body = response.json()
        except (ValueError, TypeError):
            raise WQBError("INVALID_RESPONSE", "The BRAIN API returned an invalid JSON response.", status=response.status_code) from None
        if not isinstance(body, (dict, list)):
            raise WQBError("INVALID_RESPONSE", "The BRAIN API returned an unexpected JSON response.", status=response.status_code)
        return body

    def get_json(self, path, params=None):
        return self._json(self._request("GET", path, params=params))

    def options(self) -> dict:
        body = self._json(self._request("OPTIONS", "/simulations"))
        if not isinstance(body, dict):
            raise WQBError("INVALID_RESPONSE", "The simulation settings response must be an object.")
        return body

    def start_simulation(self, payload) -> str:
        response = self._request("POST", "/simulations", payload=payload)
        self._check_response(response)
        location = response.headers.get("Location")
        try:
            if not location:
                raise ValueError
            result = _safe_url(location)
            if not urlsplit(result).path.startswith("/simulations/"):
                raise ValueError
            return result
        except (WQBError, ValueError):
            raise WQBError("SUBMISSION_UNCERTAIN", "The simulation POST returned no usable receipt. Reconcile it before retrying.", status=response.status_code) from None

    def poll_simulation(self, url) -> dict:
        safe = _safe_url(url)
        if not urlsplit(safe).path.startswith("/simulations/"):
            raise WQBError("INVALID_URL", "A simulation progress URL is required.")
        response = self._request("GET", safe)
        body = self._json(response)
        if not isinstance(body, dict):
            raise WQBError("INVALID_RESPONSE", "The simulation progress response must be an object.")
        return {"body": body, "retry_after": _retry_after(response.headers)}

    def alpha(self, alpha_id) -> dict:
        response = self._request("GET", "/alphas/" + quote(str(alpha_id), safe=""))
        self._check_response(response)
        delay = _retry_after(response.headers)
        if delay:
            raise WQBError("RESULT_PENDING", "The alpha result is still being prepared.", retry_after=delay, status=response.status_code)
        body = self._json(response)
        if not isinstance(body, dict):
            raise WQBError("INVALID_RESPONSE", "The alpha response must be an object.")
        return body

    def recordset(self, alpha_id, name) -> dict:
        path = "/alphas/" + quote(str(alpha_id), safe="") + "/recordsets/" + quote(str(name), safe="")
        response = self._request("GET", path)
        self._check_response(response)
        delay = _retry_after(response.headers)
        if delay:
            raise WQBError("RESULT_PENDING", "The recordset is still being prepared.", retry_after=delay, status=response.status_code)
        body = self._json(response)
        if not isinstance(body, dict):
            raise WQBError("INVALID_RESPONSE", "The alpha recordset response must be an object.")
        return body

    def _challenge_url(self, location) -> str:
        url = _safe_url(location)
        if not urlsplit(url).path.startswith("/authentication/"):
            raise WQBError("INVALID_URL", "The authentication challenge URL is invalid.")
        return url

    def _auth_result(self, response) -> dict:
        if response.status_code == 401:
            if "persona" in response.headers.get("WWW-Authenticate", "").lower():
                location = response.headers.get("Location")
                if location:
                    self._challenge = self._challenge_url(location)
                    self._persist()
            result = {"status": "AUTH_REQUIRED"}
            if self._challenge:
                result["challenge_url"] = self._challenge
            return result
        if response.status_code == 403:
            return {"status": "AUTH_DENIED"}
        self._check_response(response)
        self._challenge = None
        self._persist()
        return {"status": "AUTHENTICATED"}

    def login(self, email: str, password: str) -> dict:
        if not isinstance(email, str) or not isinstance(password, str) or not email or not password:
            raise WQBError("INVALID_CREDENTIALS", "Email and password must both be provided for sign-in.")
        self._challenge = None
        self.session.cookies.clear()
        try:
            self.vault.clear()
            self._vault_revision = None
        except VaultError:
            raise WQBError("SESSION_STORAGE", "The previous authentication session could not be removed securely.") from None
        response = self._request("POST", "/authentication", auth=(email, password))
        if response.status_code == 401 and "persona" not in response.headers.get("WWW-Authenticate", "").lower():
            return {"status": "AUTH_DENIED"}
        return self._auth_result(response)

    def auth_status(self) -> dict:
        response = self._request("GET", "/authentication")
        if 200 <= response.status_code < 300:
            # The supplied ACE contract checks token.expiry at this endpoint.
            # A generic successful HTML/proxy response is insufficient evidence.
            body = self._json(response)
            try:
                expiry = float(body["token"]["expiry"])
                if not math.isfinite(expiry):
                    raise ValueError
            except (TypeError, KeyError, ValueError):
                raise WQBError("INVALID_RESPONSE", "The authentication status response has no valid session expiry.") from None
            if expiry <= 0:
                return {"status": "AUTH_REQUIRED"}
        return self._auth_result(response)

    def complete_authentication(self) -> dict:
        self.reload_session()
        if not self._challenge:
            return {"status": "AUTH_REQUIRED"}
        response = self._request("POST", self._challenge)
        if 200 <= response.status_code < 300 and response.status_code != 201:
            return {"status": "AUTH_REQUIRED", "challenge_url": self._challenge}
        return self._auth_result(response)
