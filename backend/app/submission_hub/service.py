"""Account-scoped Submission Hub evidence, persistence, and BRAIN gateway."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal
from secrets import token_bytes
from threading import Lock
from typing import Protocol
from urllib.parse import quote
from uuid import uuid4

import requests
from sqlalchemy import event, func, select, text

from app.db.models import (
    AccountAlphaSnapshot,
    GeniusBoardSnapshot,
    SubmissionAuditEvent,
    SubmissionClassification,
    SubmissionOsPoolSnapshot,
)

from . import genius, os_pool, power_pool

_ERROR_STATUS = {
    "INVALID_INPUT": 400,
    "AUTH_REQUIRED": 401,
    "CAPTCHA_REQUIRED": 403,
    "NOT_FOUND": 404,
    "HASH_MISMATCH": 409,
    "RATE_LIMITED": 429,
    "AMBIGUOUS_SUBMIT": 502,
    "BRAIN_UNAVAILABLE": 503,
}
_PROCESS_CURSOR_KEY = token_bytes(32)
_SQLITE_INIT_LOCK = Lock()
_NATIVE_CORRELATIONS = ("SELF_CORRELATION", "PROD_CORRELATION", "POWER_POOL_CORRELATION")
_TRACKS = ("REGULAR", "POWER_POOL", "ATOM")


class SubmissionHubError(Exception):
    def __init__(self, code: str, message: str, details: dict | None = None, *,
                 status_code: int | None = None, retry_after: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code if status_code is not None else _ERROR_STATUS.get(code, 400)
        self.details = details if details is not None else {}
        self.retry_after = retry_after


def _invalid(message: str) -> SubmissionHubError:
    return SubmissionHubError("INVALID_INPUT", message)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.utcoffset() is None else value.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return _utc(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _timestamp(value: str | datetime) -> datetime:
    if isinstance(value, str) and "T" in value:
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        raise ValueError("Expected an ISO 8601 timestamp.")
    return _utc(value).replace(tzinfo=None)


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON object key.")
        value[key] = item
    return value


def _reject_constant(_value: str) -> None:
    raise ValueError("Non-finite JSON number.")


def parse_strict_json(raw: str | bytes) -> object:
    """Decode UTF-8 JSON without losing decimal precision or accepting duplicate keys."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    return json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant, parse_float=Decimal)


def _canonical_text(obj: object) -> str:
    if isinstance(obj, datetime):
        obj = _iso(obj)
    elif isinstance(obj, date):
        obj = obj.isoformat()

    if isinstance(obj, dict):
        if any(not isinstance(key, str) for key in obj):
            raise ValueError("JSON object keys must be strings.")
        return "{" + ",".join(
            f"{_canonical_text(key)}:{_canonical_text(obj[key])}" for key in sorted(obj)
        ) + "}"
    if isinstance(obj, (tuple, list)):
        return "[" + ",".join(map(_canonical_text, obj)) + "]"
    if isinstance(obj, (Decimal, float)):
        number = obj if isinstance(obj, Decimal) else Decimal(str(obj))
        if not number.is_finite():
            raise ValueError("Non-finite JSON number.")
        if not number:
            return "0"
        rendered = format(number, "f")
        return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def canonical_json_bytes(obj: object) -> bytes:
    """Encode D5 JSON. Callers sort schema-defined sets before encoding."""
    return _canonical_text(obj).encode("utf-8")


def canonical_sha256(obj: object) -> str:
    return hashlib.sha256(canonical_json_bytes(obj)).hexdigest()


def _load_number(value: str) -> float | Decimal:
    number = Decimal(value)
    as_float = float(number)
    return as_float if Decimal(str(as_float)) == number else number


def _project(row, *, exclude=(), rename=None) -> dict:
    rename = rename or {}
    result = {}
    for col in row.__table__.columns:
        name = col.key
        if name in exclude:
            continue
        value = getattr(row, name)
        if name.endswith("_json"):
            value = json.loads(value, parse_float=_load_number)
        elif isinstance(value, datetime):
            value = _iso(value)
        elif isinstance(value, date):
            value = value.isoformat()
        result[rename.get(name, name)] = value
    return result


_SECRET_KEYS = {
    "auth", "authentication", "authheaders", "cookiejar", "credential", "credentials",
    "headers", "httpheaders", "login", "passwd", "requestheaders", "responseheaders",
    "secret", "secrets", "session", "sessiondata", "sessionid", "sessionkey", "sessionmaterial",
    "apikey", "clientsecret", "privatekey",
}


def sanitize_evidence(value):
    """Strip session and transport material recursively before storing evidence."""
    if isinstance(value, dict):
        clean = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("JSON object keys must be strings.")
            name = "".join(char for char in key.casefold() if char.isalnum())
            if name in _SECRET_KEYS or any(part in name for part in (
                "authorization", "cookie", "token", "password", "apikey",
            )):
                continue
            clean[key] = sanitize_evidence(item)
        return clean
    if isinstance(value, (list, tuple)):
        return [sanitize_evidence(item) for item in value]
    return value


def _dump(value: object) -> str:
    return canonical_json_bytes(value).decode("utf-8")


def _identifier(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f"{field} must be a nonempty string.")
    return value


def _region(value: str) -> str:
    try:
        return os_pool.normalize_region(value)
    except ValueError as exc:
        raise _invalid(str(exc)) from None


def _quarter(value: str | date) -> date:
    try:
        value = date.fromisoformat(value) if isinstance(value, str) and len(value) == 10 else value
        if type(value) is date and value.day == 1 and value.month in (1, 4, 7, 10):
            return value
    except ValueError:
        pass
    raise _invalid("quarter_date must be the first day of a quarter in YYYY-MM-DD format.")


def _limit(value: int | None) -> int | None:
    if value is not None and (type(value) is not int or value < 1):
        raise _invalid("limit must be a positive integer.")
    return value


def _enum_filter(value, choices, field):
    if value is not None and value not in choices:
        raise _invalid(f"Invalid {field} filter.")
    return value


def _scoped_row(db, model, account_id, entity_id):
    row = db.scalar(select(model).where(model.account_id == account_id, model.id == entity_id))
    if row is None:
        raise SubmissionHubError("NOT_FOUND", "Submission Hub record was not found.")
    return row


def _set_order(values: list) -> list:
    return sorted(values, key=canonical_json_bytes)


def _snapshot_source(payload: object, fields: set[str], kind: str, account_id: str) -> tuple[dict, str | None]:
    digest = None
    if isinstance(payload, (str, bytes)):
        payload = parse_strict_json(payload)
    if isinstance(payload, dict) and "snapshot" in payload:
        if payload.keys() != {"snapshot", "snapshot_hash"}:
            raise ValueError("Invalid snapshot import envelope.")
        digest, payload = payload["snapshot_hash"], payload["snapshot"]
        if digest is None:
            raise ValueError("snapshot_hash is required.")
    elif isinstance(payload, dict):
        digest = payload.get("snapshot_hash")
    if not isinstance(payload, dict) or not fields <= payload.keys():
        raise ValueError("Snapshot source fields are missing.")
    if payload["account_id"] != account_id:
        raise _invalid("Snapshot account does not match the verified scope.")
    if type(payload["schema_version"]) is not int or payload["schema_version"] != 1 or payload["kind"] != kind:
        raise ValueError("Unsupported snapshot version or kind.")
    source = {key: payload[key] for key in fields}
    clean = sanitize_evidence(source)
    if clean != source:
        raise ValueError("Snapshot contains session material.")
    clean["as_of"] = _iso(_timestamp(clean["as_of"]))
    return clean, digest


def _verify_digest(expected: str | None, actual: str) -> None:
    if expected is None:
        raise _invalid("snapshot_hash is required.")
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise _invalid("snapshot_hash must be a lowercase SHA-256 digest.")
    if not hmac.compare_digest(expected, actual):
        raise SubmissionHubError("HASH_MISMATCH", "The imported snapshot digest does not match its source.")


def _connection_pragmas(dbapi_connection, *_):
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA recursive_triggers=ON")
    finally:
        cursor.close()


def initialize_submission_hub_sqlite(engine) -> None:
    """Initialize WAL outside transactions and cover both new and pooled connections."""
    if engine.dialect.name != "sqlite":
        raise ValueError("Submission Hub requires SQLite.")
    with _SQLITE_INIT_LOCK:
        if event.contains(engine, "checkout", _connection_pragmas):
            return
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar()
        event.listen(engine, "checkout", _connection_pragmas)


@contextmanager
def begin_immediate(session):
    """Commit an atomic mutation or roll it back, using a fresh session."""
    with session.begin():
        session.execute(text("BEGIN IMMEDIATE"))
        yield session


def _record_audit_event(session, *, account_id, actor_id, occurred_at, event_type,
                        status="OK", evidence=None, **references) -> SubmissionAuditEvent:
    row = SubmissionAuditEvent(
        id=str(uuid4()), account_id=account_id, actor_id=_identifier(actor_id, "actor_id"),
        occurred_at=_timestamp(occurred_at), event_type=event_type, status=status,
        evidence_json=_dump(sanitize_evidence(evidence if evidence is not None else {})), **references,
    )
    session.add(row)
    return row


class SubmissionHubGateway(Protocol):
    def resolve_verified_account(self) -> tuple[str, str]: ...
    def reverify_live_account(self) -> tuple[str, str]: ...
    def fetch_os_alphas(self, account_id: str, region: str) -> dict: ...
    def fetch_alpha_pnl(self, account_id: str, alpha_id: str) -> dict: ...
    def fetch_alpha_detail(self, account_id: str, alpha_id: str) -> dict: ...
    def fetch_submission_quota(self, account_id: str, region: str) -> dict: ...
    def submit_alpha(self, account_id: str, region: str, alpha_id: str, track: str, payload: dict) -> dict: ...
    def readback_alpha_submission(self, account_id: str, region: str, alpha_id: str) -> dict: ...
    def fetch_genius_board(self, account_id: str, quarter_date: str) -> dict: ...


class AceSubmissionHubGateway:
    """Borrow ACE authentication and issue bounded requests on a fresh transport."""

    _API = "https://api.worldquantbrain.com"

    def __init__(self, session_provider=None, *, account_provider=None, clock=None):
        if session_provider is None:
            from app.memetic.identity import verified_session

            session_provider = verified_session
        self._session_provider = session_provider
        self._account_provider = account_provider
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._scope = self._session = None

    def resolve_verified_account(self) -> tuple[str, str]:
        if self._account_provider is not None:
            identity = self._account_provider()
            if identity:
                account, actor = identity
                return _identifier(account, "account_id"), _identifier(actor, "actor_id")
        if self._scope is not None:
            return self._scope.account, self._scope.windows_user
        raise SubmissionHubError("AUTH_REQUIRED", "A verified local account is required.")

    def reverify_live_account(self) -> tuple[str, str]:
        try:
            scope, session = self._session_provider()
        except (PermissionError, requests.RequestException):
            raise SubmissionHubError("AUTH_REQUIRED", "A verified BRAIN session is required.") from None
        if self._scope is not None and (
            self._scope.account, self._scope.session_epoch, self._scope.windows_user
        ) != (scope.account, scope.session_epoch, scope.windows_user):
            raise SubmissionHubError("AUTH_REQUIRED", "The verified BRAIN session changed.")
        if self._account_provider is not None and self.resolve_verified_account()[0] != scope.account:
            raise SubmissionHubError("AUTH_REQUIRED", "The live account does not match the verified local scope.")
        self._scope, self._session = scope, session
        return scope.account, scope.windows_user

    def _require_account(self, account_id: str) -> None:
        if self._scope is None:
            self.reverify_live_account()
        if self._scope.account != account_id:
            raise SubmissionHubError("AUTH_REQUIRED", "The verified BRAIN account changed.")

    def _request(self, account_id: str, method: str, path: str, **kwargs):
        self._require_account(account_id)
        url = self._API + path
        try:
            prepared = self._session.prepare_request(requests.Request(method, url, **kwargs))
            options = self._session.merge_environment_settings(url, {}, False, None, None)
            with requests.Session() as transport:
                response = transport.send(prepared, timeout=20, allow_redirects=False, **options)
        except requests.RequestException:
            code = "AMBIGUOUS_SUBMIT" if method == "POST" else "BRAIN_UNAVAILABLE"
            raise SubmissionHubError(code, "BRAIN did not return a response.") from None

        from app.osmosis.service import parse_retry_after

        status = response.status_code
        retry_after = parse_retry_after(response.headers.get("Retry-After"), self._clock())
        details = {"http_status": status}
        if ("captcha" in response.headers.get("WWW-Authenticate", "").lower()
                or "persona" in response.headers.get("Location", "").lower()
                or status in (401, 403) and "captcha" in response.text.lower()):
            raise SubmissionHubError("CAPTCHA_REQUIRED", "BRAIN requires human verification.",
                                     details, retry_after=retry_after)
        code = {401: "AUTH_REQUIRED", 403: "AUTH_REQUIRED", 404: "NOT_FOUND", 429: "RATE_LIMITED"}.get(status)
        if code is None and not 200 <= status < 300:
            if status < 400 or status in (408, 425) or status >= 500:
                code = "AMBIGUOUS_SUBMIT" if method == "POST" else "BRAIN_UNAVAILABLE"
            else:
                code = "INVALID_INPUT"
        if code is not None:
            raise SubmissionHubError(code, "BRAIN rejected or could not complete the request.",
                                     details, retry_after=retry_after)
        if method == "POST":
            # An acceptance is transport evidence. Only verified readback can confirm a submission.
            result = {"http_status": status, "retry_after": retry_after}
            if response.content:
                try:
                    body = parse_strict_json(response.content)
                    if isinstance(body, dict):
                        result["response"] = sanitize_evidence(body)
                except (TypeError, ValueError):
                    pass
            return result
        try:
            result = sanitize_evidence(parse_strict_json(response.content))
            if isinstance(result, (dict, list)):
                return result
        except (TypeError, ValueError):
            pass
        raise SubmissionHubError("BRAIN_UNAVAILABLE", "BRAIN returned invalid evidence.", details)

    def fetch_os_alphas(self, account_id: str, region: str) -> dict:
        rows, pages, count = [], 0, None
        while True:
            try:
                body = self._request(
                    account_id, "GET", "/users/self/alphas",
                    params={"stage": "OS", "settings.region": region, "limit": 50, "offset": len(rows)},
                )
                items = body.get("results") if isinstance(body, dict) else None
                total = body.get("count") if isinstance(body, dict) else None
                if (not isinstance(items, list) or any(not isinstance(row, dict) for row in items)
                        or type(total) is not int or count not in (None, total)
                        or len(rows) + len(items) > total or not items and len(rows) < total):
                    raise SubmissionHubError("BRAIN_UNAVAILABLE", "BRAIN returned invalid OS pagination.")
            except SubmissionHubError as exc:
                if not rows or exc.code in {"AUTH_REQUIRED", "CAPTCHA_REQUIRED"}:
                    raise
                return {"results": rows, "complete": False, "pages_fetched": pages, "count": count,
                        "error_code": exc.code, "retry_after": exc.retry_after}
            rows.extend({"account_id": account_id, **row} for row in items)
            pages += 1
            count = total
            if len(rows) == count:
                return {"results": rows, "complete": not body.get("next"), "pages_fetched": pages, "count": count}

    def fetch_alpha_pnl(self, account_id: str, alpha_id: str) -> dict:
        path = f"/alphas/{quote(alpha_id, safe='')}/recordsets/pnl"
        return {"source": "BRAIN", "recordset": self._request(account_id, "GET", path)}

    def fetch_alpha_detail(self, account_id: str, alpha_id: str) -> dict:
        body = self._request(account_id, "GET", f"/alphas/{quote(alpha_id, safe='')}")
        if not isinstance(body, dict) or body.get("alpha_id", body.get("id")) != alpha_id:
            raise SubmissionHubError("BRAIN_UNAVAILABLE", "BRAIN returned unscoped alpha evidence.")
        return {"account_id": account_id, **body}

    def fetch_submission_quota(self, account_id: str, region: str) -> dict:
        body = self._request(account_id, "GET", "/users/self/alphas/summary", params={"region": region})
        quota = body.get("submissionQuota") if isinstance(body, dict) else None
        if (not isinstance(quota, dict) or quota.get("account_id", account_id) != account_id
                or quota.get("region", region) != region):
            raise SubmissionHubError("BRAIN_UNAVAILABLE", "Verified submission quota is unavailable.")
        return {**quota, "account_id": account_id, "region": region}

    def submit_alpha(self, account_id: str, region: str, alpha_id: str, track: str, payload: dict) -> dict:
        if track not in _TRACKS:
            raise _invalid("Invalid submission track.")
        if self.reverify_live_account()[0] != account_id:
            raise SubmissionHubError("AUTH_REQUIRED", "The verified BRAIN account changed.")
        path = f"/alphas/{quote(alpha_id, safe='')}/submit"
        body = sanitize_evidence(payload)
        return self._request(account_id, "POST", path, **({"json": body} if body else {}))

    def readback_alpha_submission(self, account_id: str, region: str, alpha_id: str) -> dict:
        detail = self.fetch_alpha_detail(account_id, alpha_id)
        _, detail_region = _alpha_scope(detail)
        if detail.get("account_id") != account_id or detail_region != region:
            raise SubmissionHubError("NOT_FOUND", "Alpha readback was outside the verified scope.")
        return detail

    def fetch_genius_board(self, account_id: str, quarter_date: str) -> dict:
        body = self._request(account_id, "GET", "/consultant/boards/genius",
                             params={"date": quarter_date, "aggregate": "user"})
        if isinstance(body, list):
            body = {"rows": body}
        if "rows" not in body and isinstance(body.get("results"), list):
            body = {**body, "rows": body["results"]}
        return {"user_id": account_id, **body}


class FixtureSubmissionHubGateway:
    """Scope-keyed offline evidence. Calls and exceptions can model upstream drift."""

    def __init__(self, account_id="fixture", actor_id="fixture-actor", *, os_alphas=None, pnl=None,
                 alpha_details=None, quotas=None, submissions=None, genius_boards=None, clock=None):
        self.account_id = account_id
        self.actor_id = actor_id
        self.clock = clock or (lambda: datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.os_alphas = dict(os_alphas or {})
        self.pnl = dict(pnl or {})
        self.alpha_details = dict(alpha_details or {})
        self.quotas = dict(quotas or {})
        self.submissions = dict(submissions or {})
        self.genius_boards = dict(genius_boards or {})
        self.calls = []

    def resolve_verified_account(self) -> tuple[str, str]:
        return self.account_id, self.actor_id

    def reverify_live_account(self) -> tuple[str, str]:
        self.calls.append(("reverify_live_account", self.account_id))
        return self.resolve_verified_account()

    def _get(self, method, records, account_id, *keys, default=None):
        if account_id != self.account_id:
            raise SubmissionHubError("AUTH_REQUIRED", "The verified fixture account changed.")
        self.calls.append((method, account_id, *keys))
        value = records.get((account_id, *keys), default)
        if isinstance(value, Exception):
            raise value
        if value is None:
            raise SubmissionHubError("NOT_FOUND", "Fixture evidence was not found.")
        return deepcopy(value)

    def fetch_os_alphas(self, account_id, region):
        data = self._get("fetch_os_alphas", self.os_alphas, account_id, region, default=[])
        if isinstance(data, list):
            data = {"results": data, "complete": True, "pages_fetched": 1}
        return {"as_of": self.clock(), **data}

    def fetch_alpha_pnl(self, account_id, alpha_id):
        return self._get("fetch_alpha_pnl", self.pnl, account_id, alpha_id, default={"missing": True})

    def fetch_alpha_detail(self, account_id, alpha_id):
        return {"account_id": account_id, "alpha_id": alpha_id,
                **self._get("fetch_alpha_detail", self.alpha_details, account_id, alpha_id)}

    def fetch_submission_quota(self, account_id, region):
        return self._get("fetch_submission_quota", self.quotas, account_id, region)

    def submit_alpha(self, account_id, region, alpha_id, track, payload):
        return self._get("submit_alpha", self.submissions, account_id, region, alpha_id, track)

    def readback_alpha_submission(self, account_id, region, alpha_id):
        return self._get("readback_alpha_submission", self.submissions, account_id, region, alpha_id)

    def fetch_genius_board(self, account_id, quarter_date):
        return {"user_id": account_id, "as_of": self.clock(),
                **self._get("fetch_genius_board", self.genius_boards, account_id, quarter_date)}


_OS_FIELDS = {
    "schema_version", "kind", "account_id", "region", "as_of", "ttl_hours", "status",
    "alphas_json", "pnl_json", "coverage_json",
}
_GENIUS_FIELDS = {"schema_version", "kind", "account_id", "quarter_date", "as_of", "board_json"}
_OS_KIND = "os_pool"
_GENIUS_KIND = "genius_board"
_CLASSIFICATION_NAMES = {
    "native_checks_json": "native_checks", "local_corr_json": "local_corr",
    "track_results_json": "track_results", "regular_blockers_json": "regular_blockers",
    "pp_blockers_json": "pp_blockers", "atom_blockers_json": "atom_blockers",
    "pp_themes_matched_json": "pp_themes_matched", "description_check_json": "description_check",
}


def _alpha_scope(row: dict) -> tuple[str | None, str | None]:
    settings = row.get("settings")
    settings = settings if isinstance(settings, dict) else {}
    region = row.get("region", settings.get("region"))
    if row.get("region") and settings.get("region") and row["region"] != settings["region"]:
        return row.get("alpha_id", row.get("id")), None
    return row.get("alpha_id", row.get("id")), region


def _page_rows(pages: dict) -> list:
    for key in ("alphas", "results", "rows", "items"):
        if isinstance(pages.get(key), list):
            return pages[key]
    return [row for page in pages.get("pages", []) if isinstance(page, dict) for row in _page_rows(page)]


def _os_order(source: dict) -> dict:
    source["alphas_json"] = sorted(source["alphas_json"], key=lambda row: row["alpha_id"])
    for series in source["pnl_json"].values():
        for key in ("calendar_dates", "missing_dates"):
            if key in series:
                series[key] = sorted(series[key])
        if "records" in series:
            series["records"] = sorted(series["records"], key=lambda row: row[0])
        if "as_of" in series and series["as_of"] is not None:
            series["as_of"] = _iso(_timestamp(series["as_of"]))
    coverage = source["coverage_json"]
    for key in ("missing_track_alpha_ids", "conflicting_alpha_ids", "reasons"):
        if key in coverage:
            coverage[key] = sorted(coverage[key])
    return source


def _validate_os(source: dict) -> None:
    alphas, pnl, coverage = (source[key] for key in ("alphas_json", "pnl_json", "coverage_json"))
    if not isinstance(alphas, list) or not isinstance(pnl, dict) or not isinstance(coverage, dict):
        raise ValueError("Invalid OS snapshot evidence objects.")
    if type(coverage.get("pagination_complete")) is not bool:
        raise ValueError("OS snapshot pagination evidence is required.")
    for key in ("reasons", "missing_track_alpha_ids", "conflicting_alpha_ids"):
        if key in coverage and (not isinstance(coverage[key], list)
                                or any(not isinstance(item, str) for item in coverage[key])):
            raise ValueError("Invalid OS coverage manifest.")
    if source["status"] not in ("COMPLETE", "PARTIAL") or type(source["ttl_hours"]) is not int:
        raise ValueError("Invalid OS status or TTL.")
    os_pool.compute_snapshot_freshness(_timestamp(source["as_of"]), source["ttl_hours"], _timestamp(source["as_of"]))
    ids = set()
    for row in alphas:
        if not isinstance(row, dict):
            raise ValueError("Invalid OS alpha evidence.")
        alpha_id, region = _alpha_scope(row)
        if (not isinstance(alpha_id, str) or not alpha_id.strip() or alpha_id in ids
                or row.get("alpha_id") != alpha_id or row.get("account_id") != source["account_id"]
                or region != source["region"] or row.get("stage") != "OS"
                or type(row.get("track_verified")) is not bool
                or row.get("submitted_track") not in (*_TRACKS, None)
                or (row["track_verified"] and row.get("submitted_track") is None)):
            raise ValueError("Invalid, duplicate, or unscoped OS alpha.")
        ids.add(alpha_id)
    if pnl.keys() - ids:
        raise ValueError("PnL evidence must refer to an alpha in the OS snapshot.")

    for series in pnl.values():
        if (not isinstance(series, dict) or series.get("status") not in ("OK", "MISSING", "UNKNOWN")
                or series.get("kind") not in ("daily", "cumulative")
                or "increments" in series or not isinstance(series.get("records"), list)):
            raise ValueError("Invalid OS PnL series.")
        for day, number in series["records"]:
            if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
                raise ValueError("Invalid OS PnL date.")
            if type(number) not in (int, float, Decimal):
                raise ValueError("Invalid OS PnL value.")
        if len({record[0] for record in series["records"]}) != len(series["records"]):
            raise ValueError("Duplicate OS PnL dates.")
        for key in ("calendar_dates", "missing_dates"):
            entries = series.get(key)
            if (not isinstance(entries, list) or any(
                not isinstance(day, str) or date.fromisoformat(day).isoformat() != day for day in entries
            ) or len(set(entries)) != len(entries)):
                raise ValueError("Invalid OS PnL calendar.")
        if series["status"] == "OK" and os_pool.daily_increments_from_series(series)["status"] != "OK":
            raise ValueError("OS PnL records do not match their verified calendar.")

    if source["status"] == "COMPLETE" and (
        not coverage["pagination_complete"] or coverage.get("reasons") or coverage.get("pnl_issues_by_alpha_id")
        or any(not row["track_verified"] for row in alphas)
        or ids != pnl.keys() or any(row["status"] != "OK" or row["missing_dates"] for row in pnl.values())
    ):
        raise ValueError("A complete snapshot requires complete pagination, track, PnL, and calendar evidence.")


def _classification_view(row) -> dict:
    return _project(row, rename=_CLASSIFICATION_NAMES)


class SubmissionHubService:
    """Persist versioned evidence for a server-verified account.

    The caller supplies the verified local account for offline routes. Live
    capture and gateway detail reads reverify the ACE identity before use.
    """

    def __init__(self, session_factory=None, gateway: SubmissionHubGateway | None = None, *,
                 clock=None, cursor_key: bytes | None = None):
        if session_factory is None:
            from app.db.base import SessionLocal

            session_factory = SessionLocal
        self._session_factory = session_factory
        self._gateway = gateway if gateway is not None else AceSubmissionHubGateway()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._cursor_key = _PROCESS_CURSOR_KEY if cursor_key is None else cursor_key
        if not isinstance(self._cursor_key, bytes) or not self._cursor_key:
            raise ValueError("cursor_key must be nonempty bytes.")
        with self._session_factory() as db:
            initialize_submission_hub_sqlite(db.get_bind())

    def _now(self) -> datetime:
        return _timestamp(self._clock())

    @contextmanager
    def _read(self, account_id):
        _identifier(account_id, "account_id")
        with self._session_factory() as db, db.begin():
            # sqlite3's legacy transaction mode does not start transactions for SELECT.
            db.execute(text("BEGIN"))
            yield db

    def resolve_verified_account(self) -> tuple[str, str]:
        return self._gateway.resolve_verified_account()

    def _reverify(self, account_id: str) -> str:
        _identifier(account_id, "account_id")
        verified, actor = self._gateway.reverify_live_account()
        if verified != account_id:
            raise SubmissionHubError("AUTH_REQUIRED", "The verified BRAIN account changed.")
        return _identifier(actor, "actor_id")

    def _audit(self, db, *, account_id, actor_id, event_type, **evidence):
        return _record_audit_event(
            db, account_id=account_id, actor_id=actor_id, event_type=event_type,
            occurred_at=self._now(), **evidence,
        )

    def capture_os_pool(self, account_id: str, region: str, actor_id: str, ttl_hours: int = 24) -> dict:
        region = _region(region)
        now = self._now()
        try:
            os_pool.compute_snapshot_freshness(now, ttl_hours, now)
        except (ValueError, OverflowError) as exc:
            raise _invalid(str(exc)) from None
        self._reverify(account_id)
        pages = sanitize_evidence(self._gateway.fetch_os_alphas(account_id, region))
        if not isinstance(pages, dict) or pages.get("account_id", account_id) != account_id:
            raise SubmissionHubError("BRAIN_UNAVAILABLE", "OS page evidence does not match the verified scope.")
        if pages.get("region") is not None and pages["region"] != region:
            raise SubmissionHubError("BRAIN_UNAVAILABLE", "OS page evidence does not match the verified region.")
        pages.setdefault("as_of", now)
        pages["ttl_hours"] = ttl_hours
        ids = set()
        for row in _page_rows(pages):
            if not isinstance(row, dict) or row.get("stage") != "OS" or row.get("account_id") != account_id:
                continue
            alpha_id, alpha_region = _alpha_scope(row)
            if isinstance(alpha_id, str) and alpha_id.strip() and alpha_region == region:
                ids.add(alpha_id)

        pnl = {}
        rate_limited = pages.get("error_code") == "RATE_LIMITED"
        for alpha_id in sorted(ids):
            if rate_limited:
                break
            try:
                data = sanitize_evidence(self._gateway.fetch_alpha_pnl(account_id, alpha_id))
                if (isinstance(data, dict) and data.get("account_id", account_id) == account_id
                        and data.get("alpha_id", alpha_id) == alpha_id and data.get("region", region) == region):
                    pnl[alpha_id] = data
            except SubmissionHubError as exc:
                if exc.code in {"AUTH_REQUIRED", "CAPTCHA_REQUIRED"}:
                    raise
                pnl[alpha_id] = {"error_code": exc.code}
                rate_limited = exc.code == "RATE_LIMITED"

        try:
            built = os_pool.build_os_pool_payload(
                account_id, region, pages, pnl, calendar_dates=pages.get("verified_trading_dates"),
            )
            if built["status"] == "PARTIAL" and not built["alphas_json"]:
                raise SubmissionHubError("BRAIN_UNAVAILABLE", "OS capture returned no usable scoped evidence.")
            source = {key: built[key] for key in _OS_FIELDS & built.keys()}
            source.update(schema_version=1, kind=_OS_KIND, as_of=_iso(_timestamp(source["as_of"])))
            _validate_os(source)
            source = _os_order(source)
            snapshot_hash = canonical_sha256(source)
        except (TypeError, ValueError, OverflowError) as exc:
            raise SubmissionHubError("BRAIN_UNAVAILABLE", "BRAIN returned invalid OS evidence.") from exc
        return self._save_os(source, snapshot_hash, "LIVE", actor_id)

    def import_os_pool(self, account_id: str, payload: dict | str | bytes, actor_id: str) -> dict:
        try:
            source, expected = _snapshot_source(payload, _OS_FIELDS, _OS_KIND, account_id)
            if source["region"] != _region(source["region"]):
                raise ValueError("Imported region must be canonical.")
            _validate_os(source)
            source = _os_order(source)
            digest = canonical_sha256(source)
            _verify_digest(expected, digest)
        except (TypeError, ValueError, OverflowError) as exc:
            raise _invalid(str(exc)) from None
        return self._save_os(source, digest, "IMPORT", actor_id)

    def _save_os(self, source, digest, origin, actor_id):
        model = SubmissionOsPoolSnapshot
        account_id, region = source["account_id"], source["region"]
        with self._session_factory() as db, begin_immediate(db):
            row = db.scalar(select(model).where(
                model.account_id == account_id, model.region == region, model.snapshot_hash == digest,
            ))
            reused = row is not None
            if row is None:
                row = model(
                    id=str(uuid4()), account_id=account_id, region=region, as_of=_timestamp(source["as_of"]),
                    created_at=self._now(), ttl_hours=source["ttl_hours"], source=origin, status=source["status"],
                    snapshot_hash=digest, **{key: _dump(source[key]) for key in (
                        "alphas_json", "pnl_json", "coverage_json",
                    )},
                )
                db.add(row)
                db.flush()
            self._audit(
                db, account_id=account_id, actor_id=actor_id, event_type="OS_POOL_SYNC", region=region,
                status="OK" if row.status == "COMPLETE" else "PARTIAL", os_pool_snapshot_id=row.id,
                evidence={"operation": origin, "snapshot_hash": digest, "reused": reused},
            )
            return {**self._os_view(row, self._latest_os(db, account_id, region), self._now()), "reused": reused}

    @staticmethod
    def _os_ordering():
        model = SubmissionOsPoolSnapshot
        return model.as_of.desc(), model.created_at.desc(), model.id.desc()

    def _latest_os(self, db, account_id, region):
        model = SubmissionOsPoolSnapshot
        return db.scalar(select(model.id).where(
            model.account_id == account_id, model.region == region, model.status == "COMPLETE",
        ).order_by(*self._os_ordering()).limit(1))

    @staticmethod
    def _os_view(row, latest, now, *, detail=True):
        excluded = () if detail else ("alphas_json", "pnl_json")
        snapshot = _project(row, exclude=excluded)
        freshness = os_pool.compute_snapshot_freshness(row.as_of, row.ttl_hours, now)
        freshness["expires_at"] = _iso(freshness["expires_at"])
        return {**snapshot, **freshness, "schema_version": 1, "kind": _OS_KIND,
                "latest_complete_snapshot_id": latest}

    def list_os_pools(self, account_id: str, region: str | None = None, status: str | None = None,
                      limit: int | None = None) -> list[dict]:
        model = SubmissionOsPoolSnapshot
        query = select(model).where(model.account_id == account_id)
        if region is not None:
            query = query.where(model.region == _region(region))
        if _enum_filter(status, ("COMPLETE", "PARTIAL"), "status") is not None:
            query = query.where(model.status == status)
        with self._read(account_id) as db:
            rows = list(db.scalars(query.order_by(*self._os_ordering()).limit(_limit(limit))))
            latest = {scope: self._latest_os(db, account_id, scope) for scope in {row.region for row in rows}}
            now = self._now()
            return [self._os_view(row, latest[row.region], now, detail=False) for row in rows]

    def get_os_pool(self, account_id: str, snapshot_id: str) -> dict:
        with self._read(account_id) as db:
            row = _scoped_row(db, SubmissionOsPoolSnapshot, account_id, snapshot_id)
            return self._os_view(row, self._latest_os(db, account_id, row.region), self._now())

    @staticmethod
    def _local_corr(snapshot, alpha_id_or_pnl: str | dict) -> dict:
        if isinstance(alpha_id_or_pnl, str):
            alpha_id, pnl = alpha_id_or_pnl, snapshot["pnl_json"].get(alpha_id_or_pnl)
        elif isinstance(alpha_id_or_pnl, dict):
            alpha_id, pnl = alpha_id_or_pnl.get("alpha_id"), alpha_id_or_pnl
            if (pnl.get("account_id", snapshot["account_id"]) != snapshot["account_id"]
                    or pnl.get("region", snapshot["region"]) != snapshot["region"]):
                raise _invalid("Candidate PnL does not match the snapshot scope.")
            pnl = {key: value for key, value in pnl.items() if key != "increments"}
        else:
            raise _invalid("Candidate PnL or alpha_id is required.")
        result = os_pool.compute_local_os_correlations(pnl or {}, snapshot, candidate_alpha_id=alpha_id)

        def project(entry):
            return {
                **entry, "value": entry["abs_value"], "comparator_alpha_id": entry["matched_alpha_id"],
                "matched_increments": entry["overlap_days"], "window": entry["period"],
                "evaluated_pairs": entry["computed_comparators"], "required_pairs": entry["comparator_count"],
                "reason": {"MISSING": "PNL_MISSING", "UNKNOWN": "EVIDENCE_INCOMPLETE"}.get(entry["status"]),
            }

        for key in ("local_self_corr", "local_pp_corr"):
            entry = result[key]
            if entry["status"] == "NO_COMPARATORS" and not pnl:
                entry["status"] = "MISSING"
        return {
            **result, "snapshot_id": snapshot["id"], "alpha_id": alpha_id, "source": "local_os_pnl",
            "brain_corr_slots_used": 0, "self_corr": project(result["local_self_corr"]),
            "pp_corr": project(result["local_pp_corr"]),
        }

    def compute_local_corr(self, account_id: str, region: str, alpha_id_or_pnl: str | dict,
                           snapshot_id: str | None = None) -> dict:
        region = _region(region)
        with self._read(account_id) as db:
            snapshot_id = snapshot_id if snapshot_id is not None else self._latest_os(db, account_id, region)
            row = _scoped_row(db, SubmissionOsPoolSnapshot, account_id, snapshot_id)
            if row.region != region:
                raise SubmissionHubError("NOT_FOUND", "OS snapshot was not found in this region.")
            return self._local_corr(_project(row), alpha_id_or_pnl)

    def evaluate_saved_alpha(self, account_id: str, alpha_id: str, *, actor_id: str,
                             snapshot_id: str | None = None, idea_rationale: str | None = None) -> dict:
        # The 021 alpha cache has no account column. Only use rows with authoritative
        # ownership in the saved native payload.
        with self._read(account_id) as db:
            row = db.get(AccountAlphaSnapshot, alpha_id)
            payload = json.loads(row.payload_json) if row is not None else {}
        owner = payload.get("author") if isinstance(payload, dict) else None
        if isinstance(owner, dict):
            owner = owner.get("id")
        if owner != account_id or payload.get("id") != alpha_id:
            raise SubmissionHubError("NOT_FOUND", "Saved alpha evidence was not found.")
        result, = self.classify_alphas(
            account_id, {**payload, "account_id": account_id}, snapshot_id=snapshot_id,
            idea_rationale=idea_rationale, actor_id=actor_id,
        )
        return result

    def classify_alphas(self, account_id: str, alpha_ids_or_payloads, region: str | None = None,
                        snapshot_id: str | None = None, *, actor_id: str,
                        idea_rationale: str | None = None) -> list[dict]:
        _identifier(account_id, "account_id")
        _identifier(actor_id, "actor_id")
        region = _region(region) if region is not None else None
        if isinstance(alpha_ids_or_payloads, (str, dict)):
            alpha_ids_or_payloads = [alpha_ids_or_payloads]
        if not isinstance(alpha_ids_or_payloads, (list, tuple)) or not alpha_ids_or_payloads:
            raise _invalid("At least one alpha ID or verified payload is required.")
        snapshot = self.get_os_pool(account_id, snapshot_id) if snapshot_id is not None else None
        if any(isinstance(item, str) for item in alpha_ids_or_payloads):
            self._reverify(account_id)
        prepared = []
        for item in alpha_ids_or_payloads:
            payload = self._gateway.fetch_alpha_detail(account_id, item) if isinstance(item, str) else item
            if idea_rationale is not None and isinstance(payload, dict):
                payload = {**payload, "description": idea_rationale}
            prepared.append(self._evaluate_alpha(account_id, region, snapshot, payload, item))
        with self._session_factory() as db, begin_immediate(db):
            return [self._save_classification(db, account_id, actor_id, values) for values in prepared]

    def _evaluate_alpha(self, account_id, region, snapshot, payload, item):
        if not isinstance(payload, dict) or payload.get("account_id") != account_id:
            raise _invalid("Alpha evidence must match the verified account.")
        try:
            payload = sanitize_evidence(payload)
            alpha_id, actual_region = _alpha_scope(payload)
            _identifier(alpha_id, "alpha_id")
            if isinstance(item, str) and alpha_id != item:
                raise _invalid("Alpha evidence does not match the requested ID.")
            actual_region = _region(actual_region)
            if region is not None and actual_region != region:
                raise _invalid("Alpha evidence does not match the requested region.")
            if snapshot is not None and snapshot["region"] != actual_region:
                raise SubmissionHubError("NOT_FOUND", "OS snapshot was not found in the alpha's region.")
            settings = payload.get("settings")
            settings = settings if isinstance(settings, dict) else {}
            delay = payload.get("delay", settings.get("delay"))
            if (type(delay) is not int or delay < 0 or delay > 2**63 - 1
                    or "delay" in settings and delay != settings["delay"]):
                raise _invalid("Alpha evidence must include a valid scoped delay.")
            local = self._local_corr(snapshot, payload.get("pnl") or alpha_id) if snapshot is not None else {}
            field_datasets = payload.get("field_datasets")
            if field_datasets is not None and (not isinstance(field_datasets, dict) or any(
                value is not None and not isinstance(value, str) for value in field_datasets.values()
            )):
                raise _invalid("Invalid field-to-dataset evidence.")
            result = power_pool.evaluate_classification(
                payload, local_corr=local, field_datasets=field_datasets,
                atom_live_rules_verified=payload.get("atom_live_rules_verified") is True,
            )
            native = result["native_checks_json"]
            raw_checks = native["raw"]
            native["raw"] = [check for check in raw_checks if isinstance(check, dict)] if isinstance(raw_checks, list) else []
            statuses = native["normalized_statuses"]
            for name in _NATIVE_CORRELATIONS:
                statuses.setdefault(name, ["MISSING"])
            locked = any(state in ("PENDING", "MISSING") for name in _NATIVE_CORRELATIONS for state in statuses[name])
            regular = payload.get("regular")
            expression = payload.get("expression", regular.get("code") if isinstance(regular, dict) else None)
            expression_hash = canonical_sha256(expression) if isinstance(expression, str) else None
            computed = {
                key: result[key] for key in ("language", "operator_count_source", "operators_pp", "n_fields",
                                            "single_dataset", "combined_label", "description_missing")
            }
            computed.update({key: value for key, value in result.items() if key.endswith("_json")})
            basis = {key: value for key, value in payload.items() if key not in (
                "fetched_at", "retrieved_at", "request_id", "requestId", "pnl",
            )}
            # Keep raw evidence in its observed order while hashing native check sets canonically.
            for group in (basis, basis.get("is")):
                if isinstance(group, dict):
                    for key in ("native_checks", "checks", "pp_themes_matched", "pp_themes_matched_json"):
                        if isinstance(group.get(key), list):
                            group[key] = _set_order(group[key])
            evidence_hash = canonical_sha256({
                "schema_version": 1, "kind": "classification", "account_id": account_id,
                "alpha_id": alpha_id, "region": actual_region, "delay": delay,
                "alpha_evidence": basis, "snapshot_hash": snapshot["snapshot_hash"] if snapshot is not None else None,
                "local_corr": {key: val for key, val in local.items() if key != "snapshot_id"},
            })
            return {
                "alpha_id": alpha_id, "region": actual_region, "delay": delay, "evidence_hash": evidence_hash,
                "os_pool_snapshot_id": snapshot["id"] if snapshot is not None else None,
                "expression_hash": expression_hash, "ac10_submit_locked": locked,
                **{key: _dump(value) if key.endswith("_json") else value for key, value in computed.items()},
            }
        except (TypeError, ValueError, OverflowError) as exc:
            raise _invalid(str(exc)) from None

    def _save_classification(self, db, account_id, actor_id, values):
        model = SubmissionClassification
        row = db.scalar(select(model).where(
            model.account_id == account_id, model.alpha_id == values["alpha_id"],
            model.evidence_hash == values["evidence_hash"],
        ))
        reused = row is not None
        if row is None:
            now = self._now()
            row = model(id=str(uuid4()), account_id=account_id, created_at=now, evaluated_at=now, **values)
            db.add(row)
            db.flush()
            self._audit(
                db, account_id=account_id, actor_id=actor_id, event_type="CLASSIFICATION",
                region=row.region, alpha_id=row.alpha_id, classification_id=row.id,
                os_pool_snapshot_id=row.os_pool_snapshot_id, evidence={"evidence_hash": row.evidence_hash},
            )
        return {**_classification_view(row), "reused": reused}

    @staticmethod
    def _classifications(db, account_id, *, region=None, alpha_id=None, combined_label=None,
                         track=None, ac10_locked=None, limit=None):
        model = SubmissionClassification
        order = model.evaluated_at.desc(), model.created_at.desc(), model.id.desc()
        ranked = select(model.id, func.row_number().over(partition_by=model.alpha_id, order_by=order).label("rank"))
        ranked = ranked.where(model.account_id == account_id).subquery()
        query = select(model).join(ranked, ranked.c.id == model.id).where(ranked.c.rank == 1)
        if region is not None:
            query = query.where(model.region == _region(region))
        if alpha_id is not None:
            query = query.where(model.alpha_id == _identifier(alpha_id, "alpha_id"))
        if _enum_filter(combined_label, tuple(power_pool._LABEL_BY_TRACKS.values()), "combined_label") is not None:
            query = query.where(model.combined_label == combined_label)
        if _enum_filter(track, _TRACKS, "track") is not None:
            query = query.where(func.json_extract(model.track_results_json, f"$.{track}.eligible") == 1)
        if ac10_locked is not None:
            if type(ac10_locked) is not bool:
                raise _invalid("ac10_locked must be a boolean.")
            query = query.where(model.ac10_submit_locked.is_(ac10_locked))
        return [_classification_view(row) for row in db.scalars(query.order_by(*order).limit(_limit(limit)))]

    def list_classifications(self, account_id: str, region: str | None = None, combined_label: str | None = None,
                             track: str | None = None, ac10_locked: bool | None = None, *,
                             alpha_id: str | None = None, limit: int | None = None) -> list[dict]:
        with self._read(account_id) as db:
            return self._classifications(db, account_id, region=region, combined_label=combined_label,
                                         track=track, ac10_locked=ac10_locked, alpha_id=alpha_id, limit=limit)

    def get_classification(self, account_id: str, classification_id: str) -> dict:
        with self._read(account_id) as db:
            return _classification_view(_scoped_row(db, SubmissionClassification, account_id, classification_id))

    @staticmethod
    def _genius_source(source):
        source["quarter_date"] = _quarter(source["quarter_date"]).isoformat()
        board = source["board_json"]
        if not isinstance(board, dict) or not isinstance(board.get("rows"), list):
            raise ValueError("Genius board_json must contain source rows.")
        if any(not isinstance(row, dict) for row in board["rows"]):
            raise ValueError("Genius source rows must be objects.")
        if (board.get("account_id", source["account_id"]) != source["account_id"]
                or str(board.get("user_id")) != source["account_id"]
                or board.get("quarter_date", source["quarter_date"]) != source["quarter_date"]):
            raise ValueError("Genius board evidence does not match the verified account and quarter.")
        if any(board.get(key) is not None and not isinstance(board[key], dict)
               for key in ("coverage", "domains", "research_evidence")):
            raise ValueError("Invalid Genius board metadata.")
        board["rows"] = sorted(
            board["rows"], key=lambda row: (str(row.get("user_id", row.get("id"))), canonical_json_bytes(row)),
        )
        return source

    def capture_genius_snapshot(self, account_id: str, quarter_date: str | date, actor_id: str) -> dict:
        quarter = _quarter(quarter_date).isoformat()
        self._reverify(account_id)
        board = sanitize_evidence(self._gateway.fetch_genius_board(account_id, quarter))
        if not isinstance(board, dict):
            raise SubmissionHubError("BRAIN_UNAVAILABLE", "BRAIN returned an invalid Genius board.")
        try:
            as_of = _iso(_timestamp(board.pop("as_of", self._now())))
            source = self._genius_source({
                "schema_version": 1, "kind": _GENIUS_KIND, "account_id": account_id,
                "quarter_date": quarter, "as_of": as_of, "board_json": board,
            })
            return self._save_genius(source, canonical_sha256(source), "LIVE", actor_id)
        except (TypeError, ValueError, OverflowError) as exc:
            raise SubmissionHubError("BRAIN_UNAVAILABLE", "BRAIN returned invalid Genius evidence.") from exc

    def import_genius_snapshot(self, account_id: str, payload: dict | str | bytes, actor_id: str) -> dict:
        try:
            source, expected = _snapshot_source(payload, _GENIUS_FIELDS, _GENIUS_KIND, account_id)
            source = self._genius_source(source)
            digest = canonical_sha256(source)
            _verify_digest(expected, digest)
            return self._save_genius(source, digest, "IMPORT", actor_id)
        except (TypeError, ValueError, OverflowError) as exc:
            raise _invalid(str(exc)) from None

    def _save_genius(self, source, digest, origin, actor_id):
        from .history import pyramid_matrix

        model = GeniusBoardSnapshot
        account_id, quarter = source["account_id"], _quarter(source["quarter_date"])
        analysis = genius.analyze_genius_board(source)
        with self._session_factory() as db, begin_immediate(db):
            row = db.scalar(select(model).where(
                model.account_id == account_id, model.quarter_date == quarter, model.snapshot_hash == digest,
            ))
            reused = row is not None
            if row is None:
                board = source["board_json"]
                matrix = pyramid_matrix(db, account_id, self._now(), board=board)
                steering = {
                    tier: genius.build_research_steering(
                        report, genius.compute_dimension_gains(source, tier), pyramid_matrix=matrix,
                        source=origin, quarter_date=quarter.isoformat(), research_evidence=board.get("research_evidence"),
                    )
                    for tier, report in analysis.items()
                }
                steering["pyramid_matrix"] = matrix
                row = model(
                    id=str(uuid4()), account_id=account_id, quarter_date=quarter, as_of=_timestamp(source["as_of"]),
                    created_at=self._now(), source=origin, snapshot_hash=digest, board_json=_dump(board),
                    analysis_json=_dump(analysis), steering_json=_dump(steering),
                )
                db.add(row)
                db.flush()
            self._audit(db, account_id=account_id, actor_id=actor_id, event_type="GENIUS_SNAPSHOT",
                        genius_snapshot_id=row.id,
                        evidence={"operation": origin, "snapshot_hash": digest, "reused": reused})
            return {**self._genius_view(row), "reused": reused}

    @staticmethod
    def _genius_view(row, *, detail=True):
        exclude = () if detail else ("board_json", "analysis_json", "steering_json")
        snapshot = _project(row, exclude=exclude)
        board = snapshot["board_json"] if detail else json.loads(row.board_json)
        return {**snapshot, "schema_version": 1, "kind": _GENIUS_KIND, "coverage": board.get("coverage")}

    def list_genius_snapshots(self, account_id: str, quarter_date: str | date | None = None) -> list[dict]:
        model = GeniusBoardSnapshot
        query = select(model).where(model.account_id == account_id)
        if quarter_date is not None:
            query = query.where(model.quarter_date == _quarter(quarter_date))
        with self._read(account_id) as db:
            return [self._genius_view(row, detail=False) for row in db.scalars(
                query.order_by(model.quarter_date.desc(), model.as_of.desc(), model.created_at.desc(), model.id.desc()),
            )]

    def get_genius_snapshot(self, account_id: str, snapshot_id: str) -> dict:
        with self._read(account_id) as db:
            return self._genius_view(_scoped_row(db, GeniusBoardSnapshot, account_id, snapshot_id))

    def run_genius_what_if(self, account_id: str, snapshot_id: str, tier: str, changes: dict,
                           gain_bounds: dict | None = None) -> dict:
        snapshot = self.get_genius_snapshot(account_id, snapshot_id)
        try:
            return genius.simulate_genius_what_if(
                snapshot, tier, changes, gain_bounds=gain_bounds,
                pyramid_matrix=snapshot["steering_json"].get("pyramid_matrix"),
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise _invalid(str(exc)) from None

    def list_staging(self, account_id: str, region=None, status=None, track=None) -> list[dict]:
        from .history import staging_rows

        with self._read(account_id) as db:
            return staging_rows(db, account_id, region=region, status=status, track=track)

    def add_staging_item(self, account_id, *, classification_id, track, priority_order=None, pyramid=None,
                         pyramid_multiplier=None, metrics=None, pairwise_corr=None, pnl_by_id=None,
                         allow_diversity_override=False, diversity_override_reason=None, actor_id):
        from .execution import add_staging_item

        return add_staging_item(
            self, account_id, classification_id=classification_id, track=track, priority_order=priority_order,
            pyramid=pyramid, pyramid_multiplier=pyramid_multiplier, metrics=metrics, pairwise_corr=pairwise_corr,
            pnl_by_id=pnl_by_id, allow_diversity_override=allow_diversity_override,
            diversity_override_reason=diversity_override_reason, actor_id=actor_id,
        )

    def update_staging_item(self, account_id, item_id, *, expected_revision, track=None, priority_order=None,
                            pyramid=None, pyramid_multiplier=None, allow_diversity_override=None,
                            diversity_override_reason=None, pairwise_corr=None, pnl_by_id=None, actor_id,
                            classification_id=None):
        from .execution import update_staging_item

        return update_staging_item(
            self, account_id, item_id, expected_revision=expected_revision, track=track,
            priority_order=priority_order, pyramid=pyramid, pyramid_multiplier=pyramid_multiplier,
            allow_diversity_override=allow_diversity_override, diversity_override_reason=diversity_override_reason,
            pairwise_corr=pairwise_corr, pnl_by_id=pnl_by_id, actor_id=actor_id, classification_id=classification_id,
        )

    def remove_staging_item(self, account_id, item_id, *, expected_revision, reason=None, actor_id):
        from .execution import remove_staging_item

        return remove_staging_item(self, account_id, item_id, expected_revision=expected_revision,
                                   reason=reason, actor_id=actor_id)

    def reorder_staging_items(self, account_id, items_with_revisions, *, actor_id):
        from .execution import reorder_staging_items

        return reorder_staging_items(self, account_id, items_with_revisions, actor_id=actor_id)

    def get_staging_item(self, account_id, item_id):
        from .execution import get_staging_item

        return get_staging_item(self, account_id, item_id)

    def create_review_preview(self, account_id, *, region, selected_alpha_ids, daily_submit_cap=None,
                              os_pool_snapshot_id=None, quota_snapshot=None, pairwise_corr=None,
                              pnl_by_id=None, actor_id):
        from .execution import create_review_preview

        return create_review_preview(
            self, account_id, region=region, selected_alpha_ids=selected_alpha_ids, daily_submit_cap=daily_submit_cap,
            os_pool_snapshot_id=os_pool_snapshot_id, quota_snapshot=quota_snapshot, pairwise_corr=pairwise_corr,
            pnl_by_id=pnl_by_id, actor_id=actor_id,
        )

    def list_review_batches(self, account_id, region=None, status=None):
        from .execution import list_review_batches

        return list_review_batches(self, account_id, region=region, status=status)

    def get_review_batch(self, account_id, batch_id):
        from .execution import get_review_batch

        return get_review_batch(self, account_id, batch_id)

    def confirm_review_batch(self, account_id, batch_id, *, expected_pool_hash, expected_batch_hash,
                             confirmation_id, actor_id):
        from .execution import confirm_review_batch

        return confirm_review_batch(
            self, account_id, batch_id, expected_pool_hash=expected_pool_hash, expected_batch_hash=expected_batch_hash,
            confirmation_id=confirmation_id, actor_id=actor_id,
        )

    def reconcile_review_batch(self, account_id, batch_id, *, actor_id):
        from .execution import reconcile_review_batch

        return reconcile_review_batch(self, account_id, batch_id, actor_id=actor_id)

    def list_pyramids(self, account_id: str, region=None) -> dict:
        from .history import pyramid_view

        with self._read(account_id) as db:
            return pyramid_view(db, account_id, self._now(), region=region)

    def list_history(self, account_id: str, filters: dict | None = None, limit: int = 50,
                     cursor: str | None = None) -> dict:
        from .history import list_history

        with self._read(account_id) as db:
            return list_history(db, account_id, filters, limit, cursor, self._cursor_key)

    def get_history_event(self, account_id: str, event_id: str) -> dict:
        from .history import history_views

        with self._read(account_id) as db:
            row = _scoped_row(db, SubmissionAuditEvent, account_id, event_id)
            return history_views(db, account_id, [row])[0]

    def export_data(self, account_id: str, target: str, format: str, filters: dict | None = None,
                    watermark: str | None = None) -> dict:
        from .history import export_view

        with self._read(account_id) as db:
            return export_view(self, db, account_id, target, format, filters, watermark)
