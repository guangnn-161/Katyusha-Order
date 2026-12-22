"""Verified, offline orchestration for the Spec 027 Ops Center.

Identity, permissions and source adapters are server configuration. A source
resolver (db, account, region, ref) returns locally verified evidence carrying
the exact account and region (null or @ACCOUNT for account-wide sources).
Worker admission persists a lease; the source worker owns all native I/O.
"""

from __future__ import annotations

import hmac
import math
import re
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from secrets import token_bytes
from time import monotonic
from unicodedata import category
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import inspect, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.analytics import alpha_library
from app.db import models as M
from app.db.base import SessionLocal
from app.quality_guards.service import _local_identity, _safe_text
from app.submission_hub.service import (
    begin_immediate,
    canonical_json_bytes,
    canonical_sha256,
    initialize_submission_hub_sqlite,
    parse_strict_json,
)

from . import distiller, history, jobs, osmosis_safety, overfit

ACCOUNT = "@ACCOUNT"
DEFAULTS = {
    "dsr_threshold": 0.95, "pbo_threshold": 0.30, "cscv_blocks": 8,
    "n_splits": 5, "purge": 10, "embargo": 5,
    "mcp_osmosis_preview": False, "mcp_queue_enqueue": False,
}
POLICY_BOUNDS = {
    "dsr_threshold": (0, 1), "pbo_threshold": (0, 1), "cscv_blocks": (2, 32),
    "n_splits": (2, 100), "purge": (0, 100000), "embargo": (0, 100000),
}
MCP_CHANNELS = {"HTTP_MCP", "STDIO_MCP"}
MCP_WRITES = {
    "order_preview.create": ("katyusha_osmosis_preview", "mcp_osmosis_preview"),
    "queue.enqueue": ("katyusha_queue_enqueue", "mcp_queue_enqueue"),
}
REGIONAL_UI_READS = {"jobs.read", "queue.read", "history.read", "osmosis.read"}
WORKER_ACTIONS = {"jobs.dispatch", "jobs.track_receipt", "jobs.authorized_read", "queue.claim", "queue.settle"}
JOB_STATES = frozenset({
    "QUEUED", "RESERVED", "POSTING", "RECEIPT_KNOWN", "POLLING", "EVIDENCE_PENDING",
    "RECONCILE_REQUIRED", "COMPLETED", "FAILED", "CANCELLED",
})
CHECK_KINDS = {"PRODUCTION", "SELF", "PP"}
RESULT_STATES = {"COMPLETE", "INCOMPLETE"}
PREVIEW_STATES = {"VALID", "INVALID", "INCOMPLETE"}
SNAPSHOT_EVENTS = {"DISTILL": "DISTILLED", "PLAYBOOK": "PLAYBOOK_PUBLISHED", "COST_ROI": "COST_ROI_RECORDED"}
CORRECTION = "history.correct"
_CURSOR_KEY = token_bytes(32)
Audit, Policy = M.OpsCenterAuditEvent, M.OpsCenterPolicy


class OpsCenterError(Exception):
    """Typed service failure suitable for the Ops Center error envelope."""

    def __init__(self, code, message, details=None, *, status_code=None):
        super().__init__(message)
        self.code, self.message = code, message
        self.details = details or {}
        self.status_code = status_code or {
            "INVALID_INPUT": 400, "AUTH_REQUIRED": 401, "LOCAL_ACCESS_DENIED": 403,
            "POLICY_DENIED": 403, "SCOPE_UNAVAILABLE": 403, "NOT_FOUND": 404, "METHOD_NOT_ALLOWED": 405,
            "INTERNAL_ERROR": 500, "AUDIT_UNAVAILABLE": 500,
        }.get(code, 409)
        self.retry_after = self.details.get("wait_seconds") if code == "THROTTLED" else None


def _require(condition, code, message, **details):
    if not condition:
        raise OpsCenterError(code, message, details)


def _error(exc):
    return OpsCenterError(exc.code, exc.message, exc.details, status_code=exc.status_code)


def _missing():
    return OpsCenterError("NOT_FOUND", "The resource is unavailable in this scope.")


def _identifier(value):
    return (isinstance(value, str) and bool(value.strip()) and not value.startswith("@")
            and not any(category(char).startswith("C") for char in value))


def _id(value):
    _require(_identifier(value), "INVALID_INPUT", "An exact source identifier is required.")
    return value


def _region(region, view=None, *, account_default=False):
    if region is None and (view == "account" or view is None and account_default):
        return ACCOUNT
    _require(view is None and isinstance(region, str) and re.fullmatch(r"[A-Za-z0-9_]+", region),
             "INVALID_INPUT", "A verified region or account view is required.")
    return region.upper()


def _choice(value, choices):
    _require(isinstance(value, str) and value in choices, "INVALID_INPUT", "An unsupported option was supplied.")
    return value


def _reason(reason):
    _require(isinstance(reason, str) and bool(reason.strip()), "INVALID_INPUT", "A nonblank reason is required.")
    return reason


def _encode(value):
    return canonical_json_bytes(value).decode("utf-8")


def _iso(value):
    return history._iso(value) if value is not None else None


def _check_revision(actual, expected):
    _require(type(expected) is int and actual == expected, "REVISION_CONFLICT",
             "The resource revision changed.", current_revision=actual)


def _page_args(limit, offset):
    _require(type(limit) is int and 1 <= limit <= 200 and type(offset) is int and offset >= 0,
             "INVALID_INPUT", "Expected limit in 1..200 and a nonnegative offset.")


def _page(rows, limit, offset, project, **extra):
    return dict(items=[project(row) for row in rows[:limit]],
                next_offset=offset + limit if len(rows) > limit else None, brain_calls=0, **extra)


def _filtered(query, model, **filters):
    return query.where(*(getattr(model, key) == value for key, value in filters.items() if value is not None))


def _recent(db, query, model, limit, offset):
    return list(db.scalars(query.order_by(model.created_at.desc(), model.id).limit(limit + 1).offset(offset)))


def _ref(value, default):
    if isinstance(value, dict):
        _require(value.keys() == {"kind", "id"}, "INVALID_INPUT", "Expected a source kind and ID.")
        return {"kind": _id(value["kind"]), "id": _id(value["id"])}
    return {"kind": default, "id": _id(value)}


def _refs(values, default):
    _require(isinstance(values, (list, tuple)), "INVALID_INPUT", "Expected a list of source references.")
    return sorted((_ref(value, default) for value in values), key=canonical_json_bytes)


def _finite(value):
    try:
        return type(value) in (int, float, Decimal) and math.isfinite(value)
    except (OverflowError, ValueError):
        return False


def _policy_changes(changes):
    _require(isinstance(changes, dict) and changes and changes.keys() <= DEFAULTS.keys(),
             "INVALID_INPUT", "Supply one or more supported policy values.")
    for name, value in changes.items():
        if isinstance(DEFAULTS[name], bool):
            valid = type(value) is bool
        else:
            lower, upper = POLICY_BOUNDS[name]
            valid = _finite(value) and lower <= value <= upper
            if isinstance(DEFAULTS[name], int):
                valid = valid and type(value) is int and (name != "cscv_blocks" or value % 2 == 0)
        _require(valid, "INVALID_INPUT", "A policy value is outside its domain.", field=name)
    return {name: float(value) if isinstance(DEFAULTS[name], float) else value for name, value in changes.items()}


def _policy_view(row):
    values = DEFAULTS if row is None else {key: getattr(row, key) for key in DEFAULTS}
    revision = row.revision if row else 0
    return dict(revision=revision, updated_at=_iso(row.updated_at) if revision else None, **values, brain_calls=0)


def _period(value):
    _require(isinstance(value, dict) and value.keys() == {"from", "to"}, "INVALID_INPUT", "Expected a period.")
    start, end = history._time(value["from"]), history._time(value["to"])
    _require(start < end, "INVALID_INPUT", "The period must be nonempty.")
    return {"from": _iso(start), "to": _iso(end)}


class JobTransaction(jobs.JobCenter):
    """Bind the existing lifecycle methods to the command's transaction and time."""

    def __init__(self, db, now):
        self.db, self.now = db, jobs._utc(now)
        self.sessions = self._session

    @contextmanager
    def _session(self):
        yield self.db

    @contextmanager
    def _write(self):
        yield self.db, self.now


def _verified_ui_identity():
    from app.brain import engine
    from app.memetic.identity import windows_sid

    session, reason = engine.verified_local_session()
    _require(session, "AUTH_REQUIRED", "A verified local session is required.", reason=reason)
    return session["account"], windows_sid()


class OpsCenterService:
    def __init__(
        self, session_factory=None, *, clock: Callable[[], datetime] | None = None,
        identity_provider=None, permission_provider=None, source_resolver=None,
        boundary_verifier=None, cursor_key=None, channel="UI", session_generation_provider=None,
    ):
        self._sessions = session_factory if session_factory is not None else SessionLocal
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._identity = identity_provider or (_verified_ui_identity if channel == "UI" else _local_identity)
        self._permission = permission_provider or self._local_permission
        self._source = source_resolver
        self._boundary_verifier = boundary_verifier
        self._session_generation = session_generation_provider
        self._channel = _choice(channel, {"UI", "SERVICE", "WORKER", *MCP_CHANNELS})
        self._cursor_key = _CURSOR_KEY if cursor_key is None else cursor_key
        if not isinstance(self._cursor_key, bytes) or not self._cursor_key:
            raise ValueError("cursor_key must be nonempty bytes.")
        if session_factory is not None:
            with self._sessions() as db:
                initialize_submission_hub_sqlite(db.get_bind())

    @staticmethod
    def _local_permission(db, scope, action):
        return scope.channel in {"UI", "SERVICE"} and action not in WORKER_ACTIONS

    def _now(self):
        return history._time(self._clock())

    def _identity_value(self):
        identity = self._identity()
        _require(isinstance(identity, (tuple, list)) and len(identity) in (2, 3)
                 and all(_identifier(part) for part in identity), "AUTH_REQUIRED",
                 "A verified local account and caller are required.")
        return tuple(identity)

    def resolve_verified_account(self):
        return self._identity_value()[:2]

    def _scope(self, db, region, *, action=None):
        account, actor, *selected = self._identity_value()
        if region != ACCOUNT:
            if not selected:
                observations = alpha_library.library_rows(db, account, ())
                selected = sorted({row["region"] for row in observations if row["alpha_id"] and row["region"]})
                # Only unpinned UI reads can narrow the account's evidence to the requested region.
                if self._channel == "UI" and action in REGIONAL_UI_READS:
                    _require(any(observed.upper() == region for observed in selected), "SCOPE_UNAVAILABLE",
                             "No verified alpha in this account establishes access to the requested region.")
                    selected = [region]
            _require(len(selected) == 1 and selected[0].upper() == region, "AUTH_REQUIRED",
                     "A verified selection for this region is required.")
        return jobs.Scope(account, region, actor, self._channel)

    def _authorize(self, db, scope, action):
        if self._scope(db, scope.region, action=action) != scope:
            raise OpsCenterError("AUTH_REQUIRED", "The verified local identity or scope changed.")
        _require(self._permission(db, scope, action) is True, "POLICY_DENIED",
                 "The caller lacks permission for this operation.")
        if scope.channel in MCP_CHANNELS:
            if action in MCP_WRITES:
                row = self._policy(db, scope.account_id)
                _require(row is not None and getattr(row, MCP_WRITES[action][1]), "POLICY_DENIED",
                         "The account policy disables this tool.")
            else:
                _require(action.endswith(".read"), "POLICY_DENIED", "The tool cannot perform this operation.")

    @staticmethod
    def _policy(db, account):
        return db.scalar(select(Policy).where(Policy.account_id == account))

    @contextmanager
    def _reading(self, region, action):
        try:
            with self._sessions() as db, db.begin():
                history._ensure_read_snapshot(db)
                scope = self._scope(db, region, action=action)
                self._authorize(db, scope, action)
                yield db, scope
                self._authorize(db, scope, action)
        except (history.HistoryError, jobs.JobCenterError) as exc:
            raise _error(exc) from None
        except SQLAlchemyError:
            raise OpsCenterError("INTERNAL_ERROR", "The local evidence could not be read.") from None

    @contextmanager
    def _read(self, account, region):
        # The history implementation owns paging, link projection and serialization.
        with self._reading(region, "history.read") as (db, scope):
            _require(scope.account_id == account, "AUTH_REQUIRED", "The verified account changed.")
            yield db

    def _resolve(self, db, account, region, ref):
        saved = self._source(db, account, region, ref) if self._source else None
        if saved is None and ref["kind"] == "ALPHA" and region != ACCOUNT:
            matches = alpha_library.library_rows(db, account, (), region=region)
            row = next((row for row in matches if row["alpha_id"] == ref["id"]), None)
            if row:
                saved = {**row, "account_id": account, "verified": True}
        permitted_region = (None, ACCOUNT) if region == ACCOUNT else (region,)
        if (not isinstance(saved, dict) or saved.get("verified") is not True
                or saved.get("account_id") != account or saved.get("region") not in permitted_region
                or any(saved.get(key) not in (None, account) for key in ("owner", "alpha_owner"))):
            raise _missing()
        return saved

    def _source_for(self, db, scope, ref):
        return self._resolve(db, scope.account_id, scope.region, ref)

    @staticmethod
    def _audit(db, scope, now, event_type, status, reason, *, evidence=None, **subjects):
        if scope is not None:
            jobs.materialize_policy(db, scope.account_id, now)
        row = Audit(id=str(uuid4()), occurred_at=now, account_id=scope.account_id if scope else None,
                    region=scope.region if scope else None, actor_id=scope.actor_id if scope else "@UNVERIFIED",
                    channel=scope.channel if scope else "SERVICE", event_type=event_type, status=status,
                    reason=_safe_text(reason), evidence_json=_encode(evidence or {}), **subjects)
        db.add(row)
        return row

    def _call_event(self, db, scope, now, status, reason, tool, started):
        if tool:
            self.record_mcp_call(tool_name=tool, status=status, started=started, reason=reason,
                                 _transaction=(db, scope, now))
        else:
            self._audit(db, scope, now, "COMMAND_CALL", status, reason)

    def _failure_event(self, scope, status, reason, tool, started):
        try:
            with self._sessions() as db, begin_immediate(db):
                self._call_event(db, scope, self._now(), status, reason, tool, started)
        except SQLAlchemyError:
            raise OpsCenterError("AUDIT_UNAVAILABLE", "The command audit could not be saved.") from None

    @staticmethod
    def _hidden_request_id(scope, request_id):
        # A hidden dedup must retain the item's composite FK. Namespace the
        # physical replay ID by the logical requester scope on that audit row.
        return str(uuid5(NAMESPACE_URL, _encode(["ops-center-hidden-request", scope.account_id, scope.region, request_id])))

    def _receipt(self, db, scope, request_id):
        row = db.scalar(jobs._scoped(Audit, scope).where(Audit.request_id == request_id))
        if row is not None:
            return row
        return db.scalar(select(Audit).where(
            Audit.account_id == scope.account_id, Audit.request_id == self._hidden_request_id(scope, request_id),
            Audit.event_type == "CORRELATION_REQUESTED", Audit.reason == "DUPLICATE_REQUEST",
            Audit.region != scope.region,
        ))

    def _command(
        self, region, action, target, intent, prepare, mutate, *, request_id, expected_revision,
        include_replay=False, include_status=False, mcp_started=None,
    ):
        scope = None
        started = monotonic() if mcp_started is None else mcp_started
        tool = MCP_WRITES.get(action, (None,))[0] if self._channel in MCP_CHANNELS else None
        try:
            with self._sessions() as db, begin_immediate(db):
                now = self._now()
                scope = self._scope(db, region)
                self._authorize(db, scope, action)
                request_id = history._uuid(request_id)
                _require(type(expected_revision) is int and expected_revision >= 0, "INVALID_INPUT",
                         "Expected a nonnegative revision.")
                prepared = prepare(db, scope, now) if prepare is not None else None
                try:
                    digest = canonical_sha256(("ops-center-command", 1, action, target, scope.account_id, scope.region,
                                               scope.actor_id, scope.channel, expected_revision, intent))
                except (TypeError, ValueError, ArithmeticError, RecursionError):
                    raise OpsCenterError("INVALID_INPUT", "Invalid canonical request intent.") from None
                receipt = self._receipt(db, scope, request_id)
                replayed = receipt is not None
                if replayed:
                    _require(hmac.compare_digest(receipt.request_hash, digest), "HASH_MISMATCH",
                             "The request ID already belongs to different intent.")
                    body, status = parse_strict_json(receipt.response_json), 200
                    self._call_event(db, scope, now, "REPLAY", action, tool, started)
                else:
                    with db.no_autoflush:
                        body, receipt, status = mutate(db, scope, now, expected_revision, prepared)
                        body = {**body, "brain_calls": 0}
                        receipt.request_id = (request_id if receipt.region == scope.region
                                              else self._hidden_request_id(scope, request_id))
                        receipt.request_hash = digest
                        receipt.response_status, receipt.response_json = status, _encode(body)
                    if tool:
                        self._call_event(db, scope, now, "OK", action, tool, started)
                self._authorize(db, scope, action)
        except Exception as exc:
            if not isinstance(exc, (OpsCenterError, history.HistoryError, jobs.JobCenterError, SQLAlchemyError)):
                if not tool:
                    raise
                self._failure_event(scope, "ERROR", "INTERNAL_ERROR", tool, started)
                raise OpsCenterError("INTERNAL_ERROR", "The tool could not complete.") from None
            if isinstance(exc, SQLAlchemyError):
                error = OpsCenterError("AUDIT_UNAVAILABLE", "The command and audit could not be committed.")
            else:
                error = exc if isinstance(exc, OpsCenterError) else _error(exc)
            denied = error.status_code in (401, 403, 404)
            status = "DENIED" if denied else "CONFLICT" if error.status_code == 409 else "ERROR"
            self._failure_event(None if error.code == "AUTH_REQUIRED" else scope, status, error.code, tool, started)
            raise error from None
        return self._command_result(body, status, replayed, include_status, include_replay)

    @staticmethod
    def _command_result(body, status, replayed, include_status, include_replay):
        if include_status:
            return body, status
        if include_replay:
            return body, replayed
        return body

    def record_mcp_call(self, *, tool_name, status, started, region=None, reason="MCP_INVOCATION",
                        quarantined=False, _transaction=None):
        """Save MCP telemetry, in the business transaction when one exists."""
        _require(self._channel in MCP_CHANNELS, "POLICY_DENIED", "An MCP host is required.")
        status = _choice(status, {"OK", "DENIED", "ERROR", "REPLAY", "CONFLICT"})
        if tool_name not in {item[0] for item in MCP_WRITES.values()} and (
            not isinstance(tool_name, str) or not re.fullmatch(r"katyusha_[a-z0-9_]{1,64}", tool_name)
        ):
            tool_name = "@REJECTED"
        reason = _reason(reason)

        def append(db, scope, now):
            row = self._audit(db, scope, now, "MCP_CALL", status, reason, tool_name=tool_name,
                              latency_ms=max(0, int((monotonic() - started) * 1000)))
            row.channel = self._channel

        if _transaction is not None:
            append(*_transaction)
            return
        try:
            with self._sessions() as db, begin_immediate(db):
                scope = None
                if not quarantined:
                    try:
                        scope = self._scope(db, _region(region, account_default=True))
                    except OpsCenterError:
                        _require(status in {"DENIED", "ERROR"}, "AUTH_REQUIRED",
                                 "A verified local caller is required.")
                append(db, scope, self._now())
        except SQLAlchemyError:
            raise OpsCenterError("AUDIT_UNAVAILABLE", "The MCP audit could not be saved.") from None

    def get_policy(self):
        with self._reading(ACCOUNT, "policy.read") as (db, scope):
            return _policy_view(self._policy(db, scope.account_id))

    def patch_policy(self, *, reason, changes, **command):
        reason, changes = _reason(reason), _policy_changes(changes)

        def mutate(db, scope, now, expected, _prepared):
            row = self._policy(db, scope.account_id)
            before = _policy_view(row)
            _check_revision(before["revision"], expected)
            _require(any(before[key] != value for key, value in changes.items()), "INVALID_INPUT",
                     "At least one policy value must change.")
            row = jobs.materialize_policy(db, scope.account_id, now)
            result = db.execute(update(Policy).where(
                Policy.account_id == scope.account_id, Policy.revision == expected,
            ).values(revision=expected + 1, updated_at=max(now, row.updated_at), **changes))
            _require(result.rowcount == 1, "REVISION_CONFLICT", "The policy revision changed.",
                     current_revision=row.revision)
            db.refresh(row)
            after = _policy_view(row)
            event = self._audit(db, scope, now, "POLICY_CHANGED", "OK", reason,
                                evidence={"before": before, "after": after})
            return after, event, 200

        return self._command(ACCOUNT, "policy.patch", None, {"reason": reason, "changes": changes},
                             None, mutate, **command)

    @staticmethod
    def _scope_key(db, scope, scope_key):
        from app.osmosis import service as native

        _require(isinstance(scope_key, str) and re.fullmatch(
            re.escape(scope.region) + r"/D(?:0|[1-9][0-9]*)", scope_key,
        ) and scope.region != ACCOUNT, "INVALID_INPUT", "Expected a canonical Osmosis scope for this region.")
        try:
            _require(native._scope_key(scope_key) == scope_key, "INVALID_INPUT", "Invalid Osmosis scope.")
        except native.OsmosisServiceError:
            raise OpsCenterError("INVALID_INPUT", "Invalid Osmosis scope.") from None
        tables = inspect(db.connection())
        for model in (M.OsmosisSnapshot, M.OsmosisPlan, M.OsmosisApplyJob):
            if tables.has_table(model.__tablename__) and db.scalar(select(model.id).where(
                model.account_id == scope.account_id, model.scope_key == scope_key,
            ).limit(1)) is not None:
                return scope_key
        raise _missing()

    @staticmethod
    def _links(db, scope, *, alpha_id=None, scope_key=None, plan_ref=None):
        eligibility = history.record_link_eligibility(
            db, scope.account_id, scope.region, alpha_id=alpha_id,
            osmosis_scope_key=scope_key, osmosis_plan_ref=plan_ref,
        )
        from urllib.parse import urlencode

        return {
            "dossier_url": "/results?" + urlencode({"source": "all", "alpha": alpha_id})
            if eligibility["dossier_verified"] else None,
            "osmosis_url": "/osmosis" if eligibility["osmosis_verified"] else None,
            "osmosis_scope_key": scope_key if eligibility["osmosis_verified"] else None,
            "link_reasons": {
                **({"dossier": "ALPHA_UNVERIFIED"} if alpha_id and not eligibility["dossier_verified"] else {}),
                **({"osmosis": "TARGET_UNVERIFIED"} if plan_ref and not eligibility["osmosis_verified"] else {}),
            },
        }

    def _job_view(self, db, scope, row, *, detail=True, now=None):
        result = jobs.project_job(row, detail=detail)
        basis = parse_strict_json(row.manifest_json)
        osmosis_ref = (row.osmosis_job_id or row.source_ref) if row.scope_key else None
        result["links"] = self._links(db, scope, alpha_id=basis.get("alpha_id"), scope_key=row.scope_key,
                                      plan_ref=osmosis_ref)
        for field in ("updated_at", "state_changed_at", "terminal_at"):
            if field in result:
                result[field] = _iso(getattr(row, field))
        if detail:
            if result["approval"]:
                result["approval"].update(confirmed_at=_iso(row.confirmed_at), expires_at=_iso(row.confirm_expires_at))
                if now is not None and row.confirm_expires_at <= now:
                    result["approval"].update(status="EXPIRED", reason="CONFIRMATION_EXPIRED")
            if result["receipt"]:
                result["receipt"]["received_at"] = _iso(row.receipt_at)
            if jobs._linked_queue(db, row) is not None:
                result["available_actions"] = [action for action in result["available_actions"] if action != "DISPATCH"]
            blockers = []
            if row.status == "QUEUED" and not result["approval"]:
                blockers.append("CONFIRMATION_REQUIRED")
            if result["approval"] and result["approval"].get("status") == "EXPIRED":
                blockers.append("CONFIRMATION_EXPIRED")
            if row.status == "RECONCILE_REQUIRED":
                blockers.append("RECONCILE_REQUIRED")
            if row.status == "EVIDENCE_PENDING":
                blockers.append("EVIDENCE_PENDING")
            if row.send_cap - row.sends_used <= 0 and row.status in ("QUEUED", "RESERVED"):
                blockers.append("SEND_CAP_EXHAUSTED")
            if jobs._linked_queue(db, row) is not None and row.status == "QUEUED":
                blockers.append("QUEUE_OWNED_DISPATCH")
            result["blockers"] = blockers
        return result | {"brain_calls": 0}

    def _job(self, db, scope, job_id):
        row = jobs._row(db, M.OpsDurableJob, scope, job_id)
        if row.scope_key is not None:
            self._scope_key(db, scope, row.scope_key)
        return row

    def _job_event(self, db, scope, now, row, reason, *, before=None):
        # Helpers already emit state edges. The final pending edge can own the
        # replay receipt. A no-change decision gets its own business evidence.
        event = next((item for item in reversed(list(db.new)) if isinstance(item, Audit)
                      and item.job_id == row.id and item.event_type == "JOB_TRANSITION"), None)
        if event is None:
            event = self._audit(db, scope, now, "JOB_TRANSITION", row.status, reason, job_id=row.id)
        basis = parse_strict_json(row.manifest_json)
        alpha, plan = basis.get("alpha_id"), (row.osmosis_job_id or row.source_ref) if row.scope_key else None
        links = history.record_link_eligibility(db, scope.account_id, scope.region, alpha_id=alpha,
                                                osmosis_scope_key=row.scope_key, osmosis_plan_ref=plan)
        evidence = parse_strict_json(event.evidence_json)
        evidence.update(before=before, after={"status": row.status, "revision": row.revision},
                        link_eligibility=links)
        event.evidence_json = _encode(evidence)
        if links["dossier_verified"]:
            event.alpha_id = alpha
        if links["osmosis_verified"]:
            event.osmosis_scope_key, event.osmosis_plan_ref = row.scope_key, plan
        return event

    def create_job(self, region=None, *, source_branch, source_ref, action, scope_key=None, view=None, **command):
        region = _region(region, view, account_default=True)
        branch = _choice(source_branch, jobs.BRANCHES)
        ref, action = _ref(source_ref, branch), _id(action)

        def prepare(db, scope, _now):
            if branch == "OSMOSIS":
                self._scope_key(db, scope, scope_key)
            elif scope_key is not None:
                raise OpsCenterError("INVALID_INPUT", "This source does not use an Osmosis scope.")
            saved = self._source_for(db, scope, {**ref, "action": action, "scope_key": scope_key})
            attempt = saved.get("attempt")
            if (not isinstance(attempt, dict) or attempt.get("action") != action
                    or attempt.get("source_branch") != branch or attempt.get("source_ref") != ref["id"]
                    or attempt.get("scope_key") != scope_key
                    or (scope.region == ACCOUNT and saved.get("account_level") is not True)):
                raise _missing()
            return attempt

        def mutate(db, scope, now, expected, attempt):
            _check_revision(0, expected)
            row = JobTransaction(db, now)._create(db, scope, now, **attempt)
            return self._job_view(db, scope, row, now=now), self._job_event(db, scope, now, row, "JOB_CREATED"), 201

        return self._command(region, "jobs.create", ref, {"action": action, "scope_key": scope_key},
                             prepare, mutate, **command)

    def list_jobs(self, region=None, *, view=None, status=None, source_branch=None, limit=50, offset=0):
        _page_args(limit, offset)
        if status is not None:
            _choice(status, JOB_STATES)
        if source_branch is not None:
            _choice(source_branch, jobs.BRANCHES)
        with self._reading(_region(region, view), "jobs.read") as (db, scope):
            model = M.OpsDurableJob
            query = _filtered(jobs._scoped(model, scope), model, status=status, source_branch=source_branch)
            rows = _recent(db, query, model, limit, offset)
            return _page(rows, limit, offset, lambda row: self._job_view(db, scope, row, detail=False))

    def get_job(self, region, job_id, *, view=None):
        with self._reading(_region(region, view), "jobs.read") as (db, scope):
            return self._job_view(db, scope, self._job(db, scope, history._uuid(job_id)), now=self._now())

    def _boundary(self, db, row):
        if self._boundary_verifier is None:
            raise jobs.JobCenterError("CONFIRMATION_REQUIRED", "No verified source boundary is available.")
        return self._boundary_verifier(db, row)

    def _approval(self, db, row, approval):
        fields = {"plan_revision", "plan_hash", "target_ref", "operation", "approved_send_cap", "expires_at",
                  "acknowledged_warning_ids"}
        _require(isinstance(approval, dict) and approval.keys() == fields, "INVALID_INPUT", "Invalid approval.")
        _require((approval["plan_revision"], approval["plan_hash"], approval["target_ref"]) ==
                 (row.plan_revision, row.plan_hash, row.target_ref), "BASIS_CHANGED", "The approval basis changed.")
        operations, warnings = approval["operation"], approval["acknowledged_warning_ids"]
        _require(isinstance(operations, (list, tuple)) and bool(operations)
                 and all(isinstance(op, str) and op in jobs.OPERATIONS for op in operations)
                 and isinstance(warnings, (list, tuple)) and all(map(_identifier, warnings)),
                 "INVALID_INPUT", "Invalid operations or warning IDs.")
        state = self._boundary(db, row)
        _require(isinstance(state, jobs.BoundaryState), "AUTH_REQUIRED", "Source session unavailable.")
        _require(state.gates_passed is True and state.warning_ids <= set(warnings), "PREFLIGHT_BLOCKED",
                 "The current gates or warnings require review.")
        return dict(state=state, expires_at=history._time(approval["expires_at"]), allowed_operations=operations,
                    approved_send_cap=approval["approved_send_cap"], acknowledged_warning_ids=warnings)

    @staticmethod
    def _admission(row, action, owner):
        # Derive the public handle from the private lease without returning that lease.
        return dict(operation_id=str(uuid5(NAMESPACE_URL, "ops-center-admission/" + owner)),
                    job_id=row.id, region=None if row.region == ACCOUNT else row.region,
                    admitted_revision=row.revision, action=action, status="ADMITTED")

    @staticmethod
    def _independent_job(db, row):
        from sqlalchemy import inspect
        from app.regular_campaigns.models import Dispatch

        # 027 may run against a database whose campaign migrations are not applied yet.
        if inspect(db.connection()).has_table(Dispatch.__tablename__):
            _require(db.scalar(select(Dispatch.id).filter_by(job_id=row.id)) is None,
                     "POLICY_DENIED", "Use the campaign controls for this job.")
        return row

    def transition_job(self, region, job_id, *, action, approval=None, confirmation_id=None, evidence_ref=None,
                       view=None, **command):
        action = _choice(action, {"CONFIRM", "PAUSE_TRACKING", "DISPATCH", "TRACK_RECEIPT"})
        job_id = history._uuid(job_id)
        if confirmation_id is not None:
            confirmation_id = history._uuid(confirmation_id)
        ref = _ref(evidence_ref, "JOB_EVIDENCE") if evidence_ref is not None else None
        _require((approval is not None) == (action == "CONFIRM"), "INVALID_INPUT", "Invalid approval for this action.")

        def prepare(db, scope, _now):
            row = self._independent_job(db, self._job(db, scope, job_id))
            if ref is not None:
                saved = self._source_for(db, scope, ref)
                _require(saved.get("job_id") == row.id, "NOT_FOUND", "The evidence is unavailable for this job.")
            return row

        def mutate(db, scope, now, expected, row):
            jobs._cas(row, expected)
            before = {"status": row.status, "revision": row.revision}
            worker = JobTransaction(db, now)
            status = 200
            if action == "CONFIRM":
                worker._confirm(db, scope, row, now, **self._approval(db, row, approval))
            elif action == "PAUSE_TRACKING":
                worker._pause(db, scope, row, now, "TRACKING_PAUSED")
            else:
                _require(confirmation_id is not None or action == "DISPATCH" and row.operation_kind == "LOCAL",
                         "CONFIRMATION_REQUIRED", "A matching approval is required.")
                if action == "DISPATCH":
                    owner = worker.reserve_job(scope, row.id, expected, confirmation_id=confirmation_id,
                                               verify=self._boundary)
                else:
                    owner = worker.start_tracking(scope, row.id, expected, confirmation_id, self._boundary)
                status = 202
            response = self._admission(row, action, owner) if status == 202 else self._job_view(db, scope, row, now=now)
            return response, self._job_event(db, scope, now, row, action, before=before), status

        return self._command(_region(region, view), "jobs." + action.lower(), job_id,
                             dict(approval=approval, confirmation_id=confirmation_id, evidence_ref=ref),
                             prepare, mutate, **command)

    def _job_evidence(self, db, scope, row, refs):
        sources = [self._source_for(db, scope, ref) for ref in refs]
        if any(source.get("job_id") != row.id for source in sources):
            raise _missing()
        return sources

    @staticmethod
    def _evidence_value(sources, field):
        values = [source[field] for source in sources if field in source]
        _require(all(value == values[0] for value in values), "BASIS_CHANGED", "The saved source evidence conflicts.")
        return values[0] if values else None

    def reconcile_job(self, region, job_id, *, mode, reason, evidence_refs=(), confirmation_id=None,
                      approval=None, view=None, **command):
        mode = _choice(mode, {"LOCAL_EVIDENCE", "AUTHORIZED_READ", "CLOSE_SETTLED", "RETRY"})
        job_id, reason, refs = history._uuid(job_id), _reason(reason), _refs(evidence_refs, "JOB_EVIDENCE")
        if confirmation_id is not None:
            confirmation_id = history._uuid(confirmation_id)
        _require((approval is not None) == (mode == "RETRY"), "INVALID_INPUT", "Invalid fresh approval.")

        def prepare(db, scope, _now):
            row = self._job(db, scope, job_id)
            return self._independent_job(db, row), self._job_evidence(db, scope, row, refs)

        def mutate(db, scope, now, expected, prepared):
            row, saved = prepared
            jobs._cas(row, expected)
            before = {"status": row.status, "revision": row.revision}
            worker = JobTransaction(db, now)
            proof, receipt = (self._evidence_value(saved, key) for key in ("settlement", "receipt"))
            status, owner = 200, None
            if mode == "AUTHORIZED_READ":
                owner = worker.start_tracking(scope, row.id, expected, confirmation_id, self._boundary,
                                              operation="RECONCILE_READ")
                status = 202
            elif mode == "RETRY":
                retry = self._evidence_value(saved, "retry")
                _require(isinstance(retry, dict), "RECONCILE_REQUIRED", "A verified new attempt is required.")
                row = worker._retry(db, scope, row, now, retry.get("source_attempt_key"), reason,
                                    self._approval(db, row, approval), retry.get("osmosis_job_id"))
                status = 201
            elif mode == "CLOSE_SETTLED":
                _require(isinstance(proof, jobs.Settlement), "RECONCILE_REQUIRED", "Conclusive settlement is required.")
                if proof.disposition in {"CANCELLED", "BRAIN_RELEASED"}:
                    worker.cancel_job(scope, row.id, expected, reason=reason, proof=proof)
                elif proof.disposition == "EVIDENCE_COMPLETE":
                    worker.complete_job(scope, row.id, expected, proof,
                                        checkpoint=self._evidence_value(saved, "checkpoint"))
                else:
                    worker.record_settlement(scope, row.id, expected, proof,
                                             checkpoint=self._evidence_value(saved, "checkpoint") or {})
            else:
                worker.reconcile_job(scope, row.id, expected, proof=proof, receipt=receipt)
            result = (self._admission(row, "RECONCILE_READ", owner) if owner
                      else self._job_view(db, scope, row, now=now))
            event = self._job_event(db, scope, now, row, mode, before=before)
            evidence = parse_strict_json(event.evidence_json)
            event.evidence_json = _encode({**evidence, "decision_reason": _safe_text(reason)})
            return result, event, status

        action = "jobs.authorized_read" if mode == "AUTHORIZED_READ" else "jobs.reconcile"
        return self._command(_region(region, view), action, job_id, dict(mode=mode, reason=reason, evidence_refs=refs,
                             confirmation_id=confirmation_id, approval=approval), prepare, mutate, **command)

    def cancel_job(self, region, job_id, *, reason, settlement_ref=None, view=None, **command):
        job_id, reason = history._uuid(job_id), _reason(reason)
        ref = _ref(settlement_ref, "JOB_EVIDENCE") if settlement_ref is not None else None

        def prepare(db, scope, _now):
            row = self._job(db, scope, job_id)
            return self._independent_job(db, row), self._job_evidence(db, scope, row, [ref] if ref else [])

        def mutate(db, scope, now, expected, prepared):
            row, saved = prepared
            before = {"status": row.status, "revision": row.revision}
            JobTransaction(db, now).cancel_job(scope, row.id, expected, reason=reason,
                                                proof=self._evidence_value(saved, "settlement"))
            return (self._job_view(db, scope, row, now=now),
                    self._job_event(db, scope, now, row, "CANCELLED", before=before), 200)

        return self._command(_region(region, view), "jobs.cancel", job_id, dict(reason=reason, settlement_ref=ref),
                             prepare, mutate, **command)

    def _queue_view(self, db, scope, row, now, *, position=None, summary=None):
        result = jobs._queue_view(db, scope, row, now, position=position, summary=summary)
        result.update(links=self._links(db, scope, alpha_id=row.alpha_id),
                      created_at=_iso(row.created_at), updated_at=_iso(row.updated_at))
        return result

    def enqueue_correlation(self, region, *, alpha_id, check_kind, source_ref, priority=1, **command):
        alpha_id, check_kind = _id(alpha_id), _choice(check_kind, CHECK_KINDS)
        source = _ref(source_ref, "CORRELATION_REQUEST")
        _require(type(priority) is int and 0 <= priority <= 2, "INVALID_INPUT", "Invalid queue priority.")

        def prepare(db, scope, _now):
            saved = self._source_for(db, scope, {**source, "alpha_id": alpha_id, "check_kind": check_kind})
            attempt, requester = saved.get("attempt"), saved.get("requester")
            if (saved.get("alpha_id") != alpha_id or saved.get("check_kind") != check_kind
                    or not isinstance(attempt, dict) or not isinstance(requester, dict)
                    or requester.get("source_ref") != source["id"] or attempt.get("target_ref") != alpha_id
                    or requester.get("source_branch") != attempt.get("source_branch")):
                raise _missing()
            return saved

        def mutate(db, scope, now, expected, saved):
            _check_revision(0, expected)
            result = JobTransaction(db, now).enqueue(
                scope, alpha_id=alpha_id, check_kind=check_kind, priority=priority,
                subject=saved.get("subject", {}), requester=saved["requester"], attempt=saved["attempt"],
            )
            event = next(row for row in db.new if isinstance(row, Audit) and row.event_type == "CORRELATION_REQUESTED")
            evidence = parse_strict_json(event.evidence_json)
            if event.region != scope.region:
                event.evidence_json = _encode({"private_requester_token": evidence["private_requester"]})
            else:
                row = jobs._row(db, M.OpsCorrelationQueueItem, scope, event.queue_id)
                view = self._queue_view(db, scope, row, now)
                requester = evidence["requester"]
                if requester not in view["requesters"]:
                    view["requesters"].append(requester)
                result["item"] = view
                links = history.record_link_eligibility(db, scope.account_id, scope.region, alpha_id=alpha_id)
                event.evidence_json = _encode({**evidence, "link_eligibility": links})
                event.alpha_id = alpha_id if links["dossier_verified"] else None
            return result, event, 200 if result["deduplicated"] else 201

        return self._command(_region(region), "queue.enqueue", [alpha_id, check_kind],
                             dict(source_ref=source, priority=priority), prepare, mutate, **command)

    def list_correlation_queue(self, region, *, status=None, check_kind=None, limit=50, offset=0):
        _page_args(limit, offset)
        if status is not None:
            _choice(status, {*jobs.ACTIVE_QUEUE, *jobs.TERMINAL})
        if check_kind is not None:
            _choice(check_kind, CHECK_KINDS)
        with self._reading(_region(region), "queue.read") as (db, scope):
            now, model = self._now(), M.OpsCorrelationQueueItem
            waiting = jobs._waiting(db, scope.account_id)
            summary = jobs._account_queue(db, scope.account_id, now, len(waiting))
            positions = {row.id: index for index, row in enumerate(waiting, 1)}
            query = _filtered(jobs._scoped(model, scope), model, status=status, check_kind=check_kind)
            rows = list(db.scalars(query.order_by(model.priority.desc(), model.enqueue_seq).limit(limit + 1).offset(offset)))
            return _page(rows, limit, offset, lambda row: self._queue_view(
                db, scope, row, now, position=positions.get(row.id), summary=summary,
            ), **summary)

    def get_correlation_item(self, region, item_id):
        with self._reading(_region(region), "queue.read") as (db, scope):
            row = jobs._row(db, M.OpsCorrelationQueueItem, scope, history._uuid(item_id))
            return self._queue_view(db, scope, row, self._now()) | {"brain_calls": 0}

    def _queue_event(self, db, scope, now, row, reason, before):
        event = next((item for item in reversed(list(db.new)) if isinstance(item, Audit)
                      and item.queue_id == row.id and item.event_type == "CORRELATION_STATE"), None)
        if event is None:
            event = self._audit(db, scope, now, "CORRELATION_STATE", row.status, reason, queue_id=row.id)
        evidence = parse_strict_json(event.evidence_json)
        links = history.record_link_eligibility(db, scope.account_id, scope.region, alpha_id=row.alpha_id)
        event.alpha_id = row.alpha_id if links["dossier_verified"] else None
        event.evidence_json = _encode({**evidence, "before": before,
                                       "after": {"status": row.status, "revision": row.revision},
                                       "link_eligibility": links})
        return event

    def claim_next(self, region, *, candidate_id, confirmation_id, **command):
        candidate_id, confirmation_id = history._uuid(candidate_id), history._uuid(confirmation_id)

        def prepare(db, scope, _now):
            return jobs._row(db, M.OpsCorrelationQueueItem, scope, candidate_id)

        def mutate(db, scope, now, expected, item):
            before = {"status": item.status, "revision": item.revision}
            result = JobTransaction(db, now).claim_next(scope, candidate_id, expected, confirmation_id,
                                                         self._boundary)
            row = self._job(db, scope, result["job_id"])
            event = self._queue_event(db, scope, now, item, "SLOT_RESERVED", before)
            return self._admission(row, "DISPATCH", result["owner_token"]), event, 202

        return self._command(_region(region), "queue.claim", candidate_id, {"confirmation_id": confirmation_id},
                             prepare, mutate, **command)

    def settle_queue(self, region, item_id, *, disposition, evidence_refs, reason, retry_deadline_ref=None, **command):
        item_id, reason = history._uuid(item_id), _reason(reason)
        refs = _refs(evidence_refs, "CORRELATION_EVIDENCE")
        deadline_ref = _ref(retry_deadline_ref, "RETRY_DEADLINE") if retry_deadline_ref is not None else None
        _choice(disposition, {"RECEIPT_RECOVERED", "BRAIN_RELEASED", "NOT_ACQUIRED", "TERMINAL_FAILED",
                              "CANCELLED_UNSENT", "THROTTLE_VERIFIED"})

        def prepare(db, scope, _now):
            item = jobs._row(db, M.OpsCorrelationQueueItem, scope, item_id)
            refs_to_read = [*refs, deadline_ref] if deadline_ref else refs
            return item, self._job_evidence(db, scope, self._job(db, scope, item.job_id), refs_to_read)

        def mutate(db, scope, now, expected, prepared):
            item, saved = prepared
            before = {"status": item.status, "revision": item.revision}
            evidence = {key: self._evidence_value(saved, key)
                        for key in ("settlement", "receipt", "deadline", "hold_event_id")}
            if evidence["deadline"] is not None:
                evidence["deadline"] = history._time(evidence["deadline"])
            JobTransaction(db, now).settle_queue(
                scope, item.id, expected, disposition, reason=reason, proof=evidence.pop("settlement"), **evidence,
            )
            row = self._job(db, scope, item.job_id)
            return ({"item": self._queue_view(db, scope, item, now), "job": self._job_view(db, scope, row, now=now)},
                    self._queue_event(db, scope, now, item, disposition, before), 200)

        return self._command(_region(region), "queue.settle", item_id, dict(disposition=disposition, reason=reason,
                             evidence_refs=refs, retry_deadline_ref=deadline_ref), prepare, mutate, **command)

    def evaluate_overfit(self, region, *, campaign_ref, candidate_ref, period, benchmark_ref=None, cscv_seed=0,
                         **command):
        campaign, candidate = _ref(campaign_ref, "CAMPAIGN"), _ref(candidate_ref, "CANDIDATE")
        benchmark = _ref(benchmark_ref, "BENCHMARK") if benchmark_ref is not None else None
        period = _period(period)
        _require(type(cscv_seed) is int and 0 <= cscv_seed < 2**53, "INVALID_INPUT", "Invalid CSCV seed.")

        def prepare(db, scope, _now):
            cohort = self._source_for(db, scope, {**campaign, "period": period})
            subject = self._source_for(db, scope, {**candidate, "period": period})
            if subject.get("campaign_ref") != campaign["id"]:
                raise _missing()
            selected = benchmark or cohort.get("benchmark_ref")
            bench = (self._source_for(db, scope, {**_ref(selected, "BENCHMARK"), "period": period})
                     if selected is not None else {})
            return cohort, subject, bench

        def mutate(db, scope, now, expected, prepared):
            _check_revision(0, expected)
            cohort, subject, benchmark_basis = prepared
            start, end = (history._time(period[key]) for key in ("from", "to"))
            as_of = history._time(cohort["as_of"]) if cohort.get("as_of") is not None else now
            _require(end <= as_of <= now, "INVALID_INPUT", "The period must end by the verified cutoff.")
            policy = jobs.materialize_policy(db, scope.account_id, now)
            options = {key: getattr(policy, key) for key in POLICY_BOUNDS}
            sources = jobs._public(cohort.get("source_refs", []))
            coverage = jobs._public(cohort.get("coverage") or dict(
                expected=None, verified=None, missing=None, excluded=None, as_of=_iso(as_of),
                source_refs=sources, reasons=["COHORT_COVERAGE_UNAVAILABLE"],
            ))
            calendar = cohort.get("calendar") or {}
            grid = calendar.get("verified") is True
            returns = subject.get("returns") if subject.get("returns_verified") is True else None
            observations = subject.get("observations") or []
            benchmark_evidence = jobs._public(benchmark_basis.get("source"))
            results = dict(
                dsr=overfit.deflated_sharpe_ratio(
                    returns, cohort.get("trials"), trials_complete=cohort.get("trials_complete") is True,
                    basis=subject.get("basis"), dsr_threshold=options["dsr_threshold"],
                ),
                pbo=overfit.cscv_pbo(
                    cohort.get("configurations"), calendar.get("sessions"), blocks=options["cscv_blocks"],
                    seed=cscv_seed, pbo_threshold=options["pbo_threshold"], grid_verified=grid,
                ),
                kfold=overfit.purged_kfold(
                    observations if grid else [], n_splits=options["n_splits"], purge=options["purge"],
                    embargo=options["embargo"],
                ),
                regime=overfit.benchmark_regimes(
                    calendar.get("sessions"), benchmark_basis.get("closes"), subject.get("pnl"),
                    preceding_session=calendar.get("preceding_session"), benchmark=benchmark_evidence,
                    calendar_verified=grid, benchmark_verified=bool(benchmark_basis),
                    pnl_verified=subject.get("pnl_verified") is True,
                ),
            )
            for value in results.values():
                value.setdefault("coverage", coverage)
                value.setdefault("source_refs", sources)
            basis = jobs._public(dict(
                cohort=cohort, candidate=subject, benchmark=benchmark_basis, calendar=calendar,
                campaign_ref=campaign, candidate_ref=candidate, period=period, as_of=_iso(as_of),
                method_version=overfit.METHOD_VERSION, policy_revision=policy.revision, options=options,
                cscv_seed=cscv_seed, coverage=coverage,
            ))
            status = ("INCOMPLETE" if any(result.get("verdict") == "INCOMPLETE" for result in results.values())
                      or results["regime"]["reason"] else "COMPLETE")
            row = M.OpsOverfitReport(
                id=str(uuid4()), account_id=scope.account_id, region=scope.region, created_at=now,
                campaign_ref=campaign["id"], alpha_id=subject.get("alpha_id"), as_of=as_of,
                period_from=start, period_to=end, policy_revision=policy.revision, method_version=overfit.METHOD_VERSION,
                status=status, input_hash=canonical_sha256(("ops-027-overfit", basis)),
                input_json=_encode(basis), results_json=_encode(results),
            )
            db.add(row)
            links = history.record_link_eligibility(db, scope.account_id, scope.region, alpha_id=row.alpha_id)
            event = self._audit(db, scope, now, "OVERFIT_EVALUATED", status, "RESEARCH_EVALUATION",
                                overfit_id=row.id, alpha_id=row.alpha_id if links["dossier_verified"] else None,
                                evidence=dict(input_hash=row.input_hash, policy_revision=policy.revision,
                                              method_version=row.method_version, link_eligibility=links))
            return self._overfit_view(db, scope, row, detail=True), event, 201

        return self._command(_region(region), "overfit.evaluate", candidate,
                             dict(campaign_ref=campaign, period=period, benchmark_ref=benchmark, cscv_seed=cscv_seed),
                             prepare, mutate, **command)

    def _overfit_view(self, db, scope, row, *, detail=False):
        inputs = parse_strict_json(row.input_json)
        result = dict(
            id=row.id, revision=1, region=row.region, campaign_ref=row.campaign_ref, alpha_id=row.alpha_id,
            as_of=_iso(row.as_of), period={"from": _iso(row.period_from), "to": _iso(row.period_to)},
            status=row.status, policy_revision=row.policy_revision, method_version=row.method_version,
            input_hash=row.input_hash, coverage=inputs["coverage"], results=parse_strict_json(row.results_json),
            links=self._links(db, scope, alpha_id=row.alpha_id), brain_calls=0,
        )
        if detail:
            result["inputs"] = inputs
        return result

    def list_overfit_reports(self, region, *, campaign_ref=None, status=None, limit=50, offset=0):
        _page_args(limit, offset)
        if status is not None:
            _choice(status, RESULT_STATES)
        with self._reading(_region(region), "overfit.read") as (db, scope):
            model = M.OpsOverfitReport
            query = _filtered(jobs._scoped(model, scope), model, campaign_ref=campaign_ref, status=status)
            return _page(_recent(db, query, model, limit, offset), limit, offset,
                         lambda row: self._overfit_view(db, scope, row))

    def get_overfit_report(self, region, report_id):
        with self._reading(_region(region), "overfit.read") as (db, scope):
            row = jobs._row(db, M.OpsOverfitReport, scope, history._uuid(report_id))
            return self._overfit_view(db, scope, row, detail=True)

    @staticmethod
    def _at_cutoff(saved, now):
        cutoff = history._time(saved["as_of"]) if saved.get("as_of") is not None else now
        _require(cutoff <= now, "BASIS_CHANGED", "The saved cutoff has not occurred.")
        return cutoff

    @staticmethod
    def _knowledge_rows(db, scope, kind):
        model = M.OpsPlaybookSnapshot
        return jobs._scoped(model, scope).where(model.kind == kind)

    def _save_snapshot(self, db, scope, now, *, kind, as_of, policy, basis, result, status,
                       digest=None, previous=None, period=None):
        model = M.OpsPlaybookSnapshot
        query = self._knowledge_rows(db, scope, kind)
        digest = digest or canonical_sha256(("ops-027-knowledge", kind, scope.account_id, scope.region,
                                             distiller.RULES_VERSION, policy.revision, basis))
        existing = db.scalar(query.where(model.input_hash == digest))
        if existing is not None and (kind != "PLAYBOOK" or previous is not None and existing.id == previous.id):
            return existing, False
        if existing is not None:
            # A verified source can return to earlier content. Freeze that
            # publication against the new predecessor without reusing its version.
            digest = canonical_sha256(("ops-027-playbook-republication", digest, previous.id))
        version = (previous.version + 1 if previous else 1) if kind == "PLAYBOOK" else None
        row = model(id=str(uuid4()), account_id=scope.account_id, region=scope.region, created_at=now,
                    kind=kind, as_of=as_of, status=status, policy_revision=policy.revision,
                    rules_version=distiller.RULES_VERSION, input_hash=digest, version=version,
                    previous_id=previous.id if previous else None,
                    previous_version=previous.version if previous else None,
                    period_from=history._time(period["from"]) if period else None,
                    period_to=history._time(period["to"]) if period else None,
                    input_json=_encode(basis), results_json=_encode(result))
        db.add(row)
        return row, True

    def _knowledge_event(self, db, scope, now, row, created):
        return self._audit(
            db, scope, now, SNAPSHOT_EVENTS[row.kind], row.status, "SNAPSHOT_SAVED" if created else "SNAPSHOT_REUSED",
            knowledge_id=row.id, evidence={"input_hash": row.input_hash, "version": row.version,
                                           "previous_id": row.previous_id, "reused": not created},
        )

    def _cohort(self, db, scope, ref):
        if ref is not None or self._source is not None:
            return self._source_for(db, scope, ref or {"kind": "DISTILL_COHORT", "id": "current"})
        # 021 supplies evidence of alpha ownership. Its metric verdict alone
        # cannot establish the complete applicable gates for publication.
        rows = alpha_library.library_rows(db, scope.account_id, (), region=scope.region)
        return dict(rows=[{**row, "verified": True, "source_id": row["record"].get("reference")} for row in rows],
                    field_metadata={}, complete=False, source_refs=[])

    def _publish(self, db, scope, now, policy, saved):
        model = M.OpsPlaybookSnapshot
        previous = db.scalar(self._knowledge_rows(db, scope, "PLAYBOOK").order_by(model.version.desc()).limit(1))
        cutoff = self._at_cutoff(saved, now)
        rows = saved.get("rows", [])
        source_refs = jobs._public(saved.get("source_refs", []))
        if (saved.get("complete") is not True or saved.get("as_of") is None
                or any(not isinstance(row.get("region"), str) or not re.fullmatch(r"[A-Z0-9_]+", row["region"])
                       or row.get("account_id", scope.account_id) != scope.account_id for row in rows)):
            return None, False
        result = distiller.select_playbook_exemplars(
            rows, cutoff=cutoff.replace(tzinfo=timezone.utc), known_fields=saved.get("field_metadata", ()),
            source_fingerprint=saved.get("source_fingerprint", source_refs),
        )
        result = jobs._public(result)
        digest = canonical_sha256(("ops-027-playbook", scope.account_id, policy.revision, result.pop("input_hash")))
        if previous is not None and parse_strict_json(previous.input_json).get("basis_hash") == digest:
            return previous, False
        basis = dict(basis_hash=digest, source_refs=source_refs, source_fingerprint=saved.get("source_fingerprint"),
                     as_of=_iso(cutoff), rules_version=distiller.RULES_VERSION)
        return self._save_snapshot(db, scope, now, kind="PLAYBOOK", as_of=cutoff, policy=policy, basis=basis,
                                   result=result, status="COMPLETE", digest=digest, previous=previous)

    def distill(self, region, *, cohort_ref=None, **command):
        ref = _ref(cohort_ref, "DISTILL_COHORT") if cohort_ref is not None else None

        def prepare(db, scope, _now):
            return self._cohort(db, scope, ref)

        def mutate(db, scope, now, expected, saved):
            _check_revision(0, expected)
            policy = jobs.materialize_policy(db, scope.account_id, now)
            cutoff = self._at_cutoff(saved, now)
            rows = saved.get("rows", [])
            if any(row.get("region") != scope.region or row.get("account_id", scope.account_id) != scope.account_id
                   for row in rows):
                raise _missing()
            pairs, fields = saved.get("before_after", []), saved.get("field_metadata", {})
            result = distiller.distill(rows, fields, cutoff=cutoff.replace(tzinfo=timezone.utc), before_after=pairs)
            status = ("COMPLETE" if saved.get("complete") is True and not result["coverage"]["excluded"]
                      and not result["coverage"]["unresolved_fields"] else "INCOMPLETE")
            basis = jobs._public(dict(
                cohort_ref=ref, source_refs=saved.get("source_refs", []), source_fingerprint=saved.get("source_fingerprint"),
                rows=sorted(rows, key=canonical_json_bytes), field_metadata=fields,
                before_after=sorted(pairs, key=canonical_json_bytes),
            ))
            if saved.get("as_of") is not None:
                basis["as_of"] = _iso(cutoff)
            row, created = self._save_snapshot(db, scope, now, kind="DISTILL", as_of=cutoff, policy=policy,
                                               basis=basis, result=jobs._public(result), status=status)
            publication = {"status": "INCOMPLETE", "id": None, "version": None}
            account_scope = jobs.Scope(scope.account_id, ACCOUNT, scope.actor_id, scope.channel)
            if self._permission(db, account_scope, "playbook.publish") is not True:
                publication["status"] = "DENIED"
            elif status == "COMPLETE" and self._source is not None:
                try:
                    account_cohort = self._source_for(db, account_scope, {"kind": "PLAYBOOK_COHORT", "id": "current"})
                except OpsCenterError as exc:
                    if exc.code != "NOT_FOUND":
                        raise
                else:
                    playbook, published = self._publish(db, account_scope, now, policy, account_cohort)
                    if playbook is not None:
                        self._authorize(db, account_scope, "playbook.publish")
                        if published:
                            self._knowledge_event(db, account_scope, now, playbook, True)
                        publication["status"] = "PUBLISHED" if published else "REUSED"
                        if self._permission(db, account_scope, "playbook.read") is True:
                            publication.update(id=playbook.id, version=playbook.version)
            event = self._knowledge_event(db, scope, now, row, created)
            body = self._snapshot_view(db, scope, row) | {"playbook_publication": publication}
            event.evidence_json = _encode({**parse_strict_json(event.evidence_json), "playbook_publication": publication})
            return body, event, 201

        return self._command(_region(region), "distill.create", ref, {}, prepare, mutate, **command)

    def publish_playbook(self, **command):
        def prepare(db, scope, _now):
            return self._source_for(db, scope, {"kind": "PLAYBOOK_COHORT", "id": "current"})

        def mutate(db, scope, now, expected, saved):
            _check_revision(0, expected)
            policy = jobs.materialize_policy(db, scope.account_id, now)
            row, created = self._publish(db, scope, now, policy, saved)
            _require(row is not None, "PREFLIGHT_BLOCKED", "The account publication basis is incomplete.")
            return self._snapshot_view(db, scope, row), self._knowledge_event(db, scope, now, row, created), (
                201 if created else 200
            )

        return self._command(ACCOUNT, "playbook.publish", None, {}, prepare, mutate, **command)

    def _snapshot_view(self, db, scope, row, *, limit=50, offset=0, operator=None, dataset=None):
        inputs, result = (parse_strict_json(value) for value in (row.input_json, row.results_json))
        if row.kind == "PLAYBOOK":
            items = []
            for item in result.pop("items"):
                region = item["region"]
                if scope.region != ACCOUNT and region != scope.region:
                    continue
                entry_scope = jobs.Scope(scope.account_id, region, scope.actor_id, scope.channel)
                if self._permission(db, entry_scope, "playbook.read") is not True:
                    continue
                if operator is not None and operator not in item.get("operators", ()) and not any(
                    (len(node) > 3 and node[1] in ("call", "unary", "binary", "ternary") and node[3] == operator)
                    or (len(node) > 1 and node[0] == "op" and node[1] == operator)
                    for node in item.get("skeleton", ())
                ):
                    continue
                if dataset is not None and dataset not in item.get("datasets", []):
                    continue
                items.append({**item, "links": self._links(db, entry_scope, alpha_id=item["alpha_id"])})
            result.pop("exclusions", None)
            result.update(_page(items[offset:offset + limit + 1], limit, offset, lambda item: item),
                          version=row.version, previous_id=row.previous_id, previous_version=row.previous_version,
                          publication_status="PUBLISHED")
        return {**result, "id": row.id, "kind": row.kind, "revision": 1, "region": None if row.region == ACCOUNT else row.region,
                "created_at": _iso(row.created_at), "as_of": _iso(row.as_of), "status": row.status,
                "policy_revision": row.policy_revision, "rules_version": row.rules_version, "input_hash": row.input_hash,
                "source_refs": [] if row.kind == "PLAYBOOK" and scope.region != ACCOUNT else inputs.get("source_refs", []),
                "brain_calls": 0}

    def get_playbook(self, region=None, *, version=None, limit=50, offset=0, operator=None, dataset=None):
        _page_args(limit, offset)
        _require(version is None or type(version) is int and version >= 1, "INVALID_INPUT", "Invalid Playbook version.")
        with self._reading(_region(region, account_default=True), "playbook.read") as (db, scope):
            query = select(M.OpsPlaybookSnapshot).where(
                M.OpsPlaybookSnapshot.account_id == scope.account_id, M.OpsPlaybookSnapshot.region == ACCOUNT,
                M.OpsPlaybookSnapshot.kind == "PLAYBOOK",
            )
            if version is not None:
                query = query.where(M.OpsPlaybookSnapshot.version == version)
            row = db.scalar(query.order_by(M.OpsPlaybookSnapshot.version.desc()).limit(1))
            if row is None:
                if version is not None:
                    raise _missing()
                return {"publication_status": "EMPTY", "items": [], "version": None, "next_offset": None, "brain_calls": 0}
            return self._snapshot_view(db, scope, row, limit=limit, offset=offset, operator=operator, dataset=dataset)

    def _roi_basis(self, db, scope, period):
        if self._source is None:
            return {}
        try:
            return self._source_for(db, scope, {"kind": "COST_ROI", "id": "ledger", "period": period})
        except OpsCenterError as exc:
            if exc.code != "NOT_FOUND":
                raise
            return {}

    @staticmethod
    def _roi(scope, basis, period):
        collections = [basis.get(key, []) for key in ("attempts", "usage_events", "outcomes")]
        if any(row.get("account_id", scope.account_id) != scope.account_id
               or scope.region != ACCOUNT and row.get("region") != scope.region
               for rows in collections for row in rows):
            raise _missing()
        return distiller.cost_roi(
            *collections, period_from=period["from"], period_to=period["to"],
            coverage=basis.get("coverage"), fx=basis.get("fx"),
        )

    def get_cost_roi(self, region=None, *, from_ts, to_ts):
        period = _period({"from": from_ts, "to": to_ts})
        with self._reading(_region(region, account_default=True), "cost_roi.read") as (db, scope):
            return self._roi(scope, self._roi_basis(db, scope, period), period)

    def record_cost_roi(self, *, from_ts, to_ts, **command):
        period = _period({"from": from_ts, "to": to_ts})

        def prepare(db, scope, _now):
            return self._roi_basis(db, scope, period)

        def mutate(db, scope, now, expected, saved):
            _check_revision(0, expected)
            cutoff = self._at_cutoff(saved, now)
            _require(history._time(period["to"]) <= cutoff, "INVALID_INPUT", "The period ends after the evidence cutoff.")
            policy = jobs.materialize_policy(db, scope.account_id, now)
            result = self._roi(scope, saved, period)
            status = ("COMPLETE" if all(result["coverage"].values()) and not result["unattributed"]["count"]
                      and all(not branch["events_missing_tokens"] and branch["monetary_totals"] is not None
                              for branch in result["branches"].values()) else "INCOMPLETE")
            basis = dict(period=period, source_refs=jobs._public(saved.get("source_refs", [])),
                         source_hash=canonical_sha256(saved))
            row, created = self._save_snapshot(db, scope, now, kind="COST_ROI", as_of=cutoff, policy=policy,
                                               basis=basis, result=result, status=status, period=period)
            return self._snapshot_view(db, scope, row), self._knowledge_event(db, scope, now, row, created), 201

        return self._command(ACCOUNT, "cost_roi.create", None, {"period": period}, prepare, mutate, **command)

    def list_snapshots(self, *, kind, region=None, status=None, limit=50, offset=0):
        _page_args(limit, offset)
        _choice(kind, SNAPSHOT_EVENTS)
        if status is not None:
            _choice(status, RESULT_STATES)
        if kind == "COST_ROI" and region is not None:
            raise OpsCenterError("POLICY_DENIED", "Account snapshot access is required.")
        partition = _region(region, account_default=kind != "DISTILL")
        with self._reading(partition, {"DISTILL": "distill.read", "PLAYBOOK": "playbook.read",
                                       "COST_ROI": "cost_roi.read"}[kind]) as (db, scope):
            model = M.OpsPlaybookSnapshot
            query = select(model).where(model.account_id == scope.account_id, model.kind == kind,
                                        model.region == (partition if kind == "DISTILL" else ACCOUNT))
            rows = _recent(db, _filtered(query, model, status=status), model, limit, offset)
            return _page(rows, limit, offset, lambda row: self._snapshot_view(db, scope, row))

    def get_snapshot(self, snapshot_id, *, kind, region=None):
        _choice(kind, SNAPSHOT_EVENTS)
        if kind == "COST_ROI" and region is not None:
            raise OpsCenterError("POLICY_DENIED", "Account snapshot access is required.")
        partition = _region(region, account_default=kind != "DISTILL")
        with self._reading(partition, {"DISTILL": "distill.read", "PLAYBOOK": "playbook.read",
                                       "COST_ROI": "cost_roi.read"}[kind]) as (db, scope):
            model = M.OpsPlaybookSnapshot
            row = db.scalar(select(model).where(
                model.account_id == scope.account_id, model.kind == kind,
                model.region == (partition if kind == "DISTILL" else ACCOUNT), model.id == history._uuid(snapshot_id),
            ))
            if row is None:
                raise _missing()
            return self._snapshot_view(db, scope, row)

    @staticmethod
    def _holding_osmosis_job(db, scope, scope_key):
        from app.osmosis.execution import _holding_job

        if not inspect(db.connection()).has_table(M.OsmosisApplyJob.__tablename__):
            return None
        return _holding_job(db, scope.account_id, scope_key)

    def get_lock_status(self, region, scope_key):
        with self._reading(_region(region), "osmosis.read") as (db, scope):
            key = self._scope_key(db, scope, scope_key)
            holder = self._holding_osmosis_job(db, scope, key)
            return osmosis_safety.lock_status(
                self._clock, region=scope.region, scope_key=key,
                holding_job={"id": holder.id, "status": holder.status} if holder else None,
            )

    @staticmethod
    def _order_plan(db, scope, key, plan_id):
        model = M.OsmosisPlan
        if not inspect(db.connection()).has_table(model.__tablename__):
            raise _missing()
        row = db.scalar(select(model).where(
            model.account_id == scope.account_id, model.scope_key == key, model.id == plan_id,
        ))
        if row is None:
            raise _missing()
        return row

    def _order_result(self, db, scope, key, row):
        from app.osmosis import service as native
        from app.osmosis.execution import _scope_reasons, _write_projection

        holder = self._holding_osmosis_job(db, scope, key)
        holding = {"id": holder.id, "status": holder.status} if holder else None
        observed = (row.sealed_at or row.created_at).replace(tzinfo=timezone.utc)
        native_service = native.OsmosisService(self._sessions)
        plan = dict(verified=True, scope_key=key, action=row.action, plan_ref=row.id, plan_hash=row.plan_hash)
        blockers = []
        try:
            saved, snapshot = native_service._load_seal(
                db, row, (row.snapshot_hash, row.config_hash, row.plan_hash),
            )
            config = saved["config_json"]
            before, target = saved["allocation_json"]["before"], saved["target_state_json"]
            projection = None
            if row.action in {"RESUME", "ROLLBACK"}:
                context = config.get("parent_context") or {}
                model = M.OsmosisApplyJob
                parent = db.scalar(select(model).where(
                    model.account_id == scope.account_id, model.scope_key == key,
                    model.id == context.get("parent_job_id"),
                ))
                if parent is None or config.get("parent_job_id") != parent.id:
                    blockers.append("RECOVERY_EVIDENCE_UNAVAILABLE")
                else:
                    statuses = ("PARTIAL_APPLIED",) if row.action == "RESUME" else ("APPLIED", "PARTIAL_APPLIED")
                    readback = native_service._recovery_evidence(db, parent, statuses)
                    if (context.get("readback_hash") != native.sha256_canonical(readback)
                            or context.get("readback") != readback or before != readback.get("points_by_id")):
                        blockers.append("RECOVERY_BASIS_CHANGED")
                    else:
                        projection = readback.get("write_projection")
            else:
                blockers.extend(_scope_reasons(snapshot))
                if before != native._before_points(snapshot["scope_state_json"]):
                    blockers.append("SNAPSHOT_POINTS_CHANGED")
                projection = _write_projection(snapshot)
            if projection is not None:
                alphas = projection["alphas"]
                rules, _, _, issues = native._resolve_rules(
                    {"observed": projection["rules"]}, config.get("rule_overrides", []),
                )
                protected = set(config["policy"]["protect_ids"]).intersection(before)
                plan.update(
                    before=before, target=target, native_cap=rules.get("total_points"), protected=protected,
                    unwritable={alpha for alpha, item in alphas.items() if item.get("writable") is not True},
                    scope_verified=not blockers and not issues and alphas.keys() == before.keys(),
                )
            try:
                native_service._check_policy(db, scope.account_id, key, config)
            except native.OsmosisServiceError:
                blockers.append("POLICY_CHANGED")
            if holder and not (
                row.action in {"RESUME", "ROLLBACK"} and holder.status == "PARTIAL_APPLIED"
                and holder.id == config.get("parent_job_id")
            ):
                blockers.append("SCOPE_LOCKED")
        except native.OsmosisServiceError as exc:
            blockers.append(exc.error_code)
        except (KeyError, TypeError, ValueError):
            blockers.append("PLAN_EVIDENCE_UNAVAILABLE")

        result = osmosis_safety.preview_order(scope.region, key, plan, clock=observed, holding_job=holding)
        if blockers:
            reasons = list(dict.fromkeys([*blockers, *result["reasons"]]))
            invalid = {"HASH_MISMATCH", "PLAN_BLOCKED", "SNAPSHOT_POINTS_CHANGED", "SCOPE_LOCKED"}
            result.update(status="INVALID" if result["status"] == "INVALID" or invalid.intersection(blockers)
                          else "INCOMPLETE", reasons=reasons)
        return result

    def create_order_preview(self, region, *, scope_key, plan_ref, **command):
        ref = _ref(plan_ref, "OSMOSIS_PLAN")

        def prepare(db, scope, _now):
            key = self._scope_key(db, scope, scope_key)
            return self._order_plan(db, scope, key, ref["id"])

        def mutate(db, scope, now, expected, plan):
            _check_revision(1, expected)
            key = plan.scope_key
            preview = self._order_result(db, scope, key, plan)
            eligibility = history.record_link_eligibility(
                db, scope.account_id, scope.region, osmosis_scope_key=key, osmosis_plan_ref=plan.id,
            )
            event = self._audit(
                db, scope, now, "OSMOSIS_ORDER_PREVIEW", preview["status"],
                next(iter(preview["reasons"]), "ORDER_PREVIEW"),
                evidence={"preview": preview, "link_eligibility": eligibility},
                osmosis_scope_key=key if eligibility["osmosis_verified"] else None,
                osmosis_plan_ref=plan.id if eligibility["osmosis_verified"] else None,
            )
            return self._order_preview_view(db, scope, event), event, 201

        return self._command(_region(region), "order_preview.create", ref["id"],
                             {"scope_key": scope_key, "plan_ref": ref}, prepare, mutate, **command)

    def _order_preview_view(self, db, scope, row):
        preview = parse_strict_json(row.evidence_json)["preview"]
        links = self._links(db, scope, scope_key=row.osmosis_scope_key, plan_ref=row.osmosis_plan_ref)
        if links["osmosis_url"] is None:
            links["link_reasons"]["osmosis"] = "TARGET_UNVERIFIED"
        return {**preview, "id": row.id, "links": links}

    def list_order_previews(self, region, *, scope_key=None, status=None, limit=50, offset=0):
        _page_args(limit, offset)
        if status is not None:
            _choice(status, PREVIEW_STATES)
        with self._reading(_region(region), "osmosis.read") as (db, scope):
            if scope_key is not None:
                scope_key = self._scope_key(db, scope, scope_key)
            query = _filtered(jobs._scoped(Audit, scope).where(Audit.event_type == "OSMOSIS_ORDER_PREVIEW"),
                              Audit, status=status, osmosis_scope_key=scope_key)
            rows = list(db.scalars(query.order_by(Audit.occurred_at.desc(), Audit.id).limit(limit + 1).offset(offset)))
            return _page(rows, limit, offset, lambda row: self._order_preview_view(db, scope, row))

    def get_order_preview(self, region, preview_id, *, scope_key):
        with self._reading(_region(region), "osmosis.read") as (db, scope):
            key = self._scope_key(db, scope, scope_key)
            row = db.scalar(jobs._scoped(Audit, scope).where(
                Audit.event_type == "OSMOSIS_ORDER_PREVIEW", Audit.id == history._uuid(preview_id),
                Audit.osmosis_scope_key == key,
            ))
            if row is None:
                raise _missing()
            return self._order_preview_view(db, scope, row)

    @staticmethod
    def _spc_view(row):
        source = parse_strict_json(row.source_json)
        return {
            "id": row.id, "revision": 1, "region": row.region, "entry_id": row.entry_id,
            "as_of": _iso(row.as_of), "source": source["source"], "before_weight": row.before_weight,
            "target_weight": row.target_weight, "unit": row.unit, "minimum_weight": row.minimum_weight,
            "maximum_weight": row.maximum_weight, "prompt": source["prompt"], "model": source["model"],
            "frequency": source["frequency"], "withdrawal_intent": row.withdrawal_intent,
            "status": row.status, "reasons": parse_strict_json(row.reasons_json), "brain_calls": 0,
        }

    def create_spc_preview(self, region, *, entry_ref, target_weight, unit, **command):
        ref = _ref(entry_ref, "SPC_ENTRY")
        _require(_finite(target_weight), "INVALID_INPUT", "The target weight must be a finite number.")
        unit = _id(unit)

        def prepare(db, scope, _now):
            saved = self._source_for(db, scope, ref)
            if saved.get("entry_id", ref["id"]) != ref["id"]:
                raise _missing()
            return saved

        def mutate(db, scope, now, expected, saved):
            _check_revision(0, expected)
            preview = osmosis_safety.preview_spc_weight(
                saved, float(target_weight), unit, region=scope.region, entry_id=ref["id"],
            )
            try:
                as_of = history._time(preview["as_of"])
            except history.HistoryError:
                as_of = now
                preview["reasons"].append("ENTRY_AS_OF_UNAVAILABLE")
            if preview["source"] is None:
                preview["reasons"].append("ENTRY_SOURCE_UNAVAILABLE")
            if preview["status"] == "VALID" and preview["reasons"]:
                preview.update(status="INCOMPLETE", withdrawal_intent=False)
            policy = jobs.materialize_policy(db, scope.account_id, now)
            source = jobs._public({key: preview[key] for key in ("source", "prompt", "model", "frequency")})
            source.update(entry_ref=ref, basis_unit=jobs._public(saved.get("unit")), policy_revision=policy.revision)
            row = M.OpsSpcPreview(
                id=str(uuid4()), account_id=scope.account_id, region=scope.region, created_at=now,
                entry_id=ref["id"], as_of=as_of, policy_revision=policy.revision, source_json=_encode(source),
                input_hash=canonical_sha256({"projection": {**preview, "as_of": _iso(as_of)}, "basis": source}),
                **{key: preview[key] for key in ("before_weight", "target_weight", "unit", "minimum_weight",
                                                  "maximum_weight", "withdrawal_intent", "status")},
                reasons_json=_encode(preview["reasons"]),
            )
            db.add(row)
            event = self._audit(
                db, scope, now, "SPC_PREVIEW", row.status, next(iter(preview["reasons"]), "SPC_PREVIEW"),
                spc_id=row.id, evidence={"entry_ref": ref, "status": row.status, "reasons": preview["reasons"]},
            )
            return self._spc_view(row), event, 201

        return self._command(_region(region), "spc.create", ref["id"],
                             {"entry_ref": ref, "target_weight": target_weight, "unit": unit},
                             prepare, mutate, **command)

    def list_spc_previews(self, region, *, entry_id=None, status=None, limit=50, offset=0):
        _page_args(limit, offset)
        if entry_id is not None:
            _id(entry_id)
        if status is not None:
            _choice(status, PREVIEW_STATES)
        model = M.OpsSpcPreview
        with self._reading(_region(region), "osmosis.read") as (db, scope):
            query = _filtered(jobs._scoped(model, scope), model, entry_id=entry_id, status=status)
            return _page(_recent(db, query, model, limit, offset), limit, offset, self._spc_view)

    def get_spc_preview(self, region, preview_id):
        with self._reading(_region(region), "osmosis.read") as (db, scope):
            return self._spc_view(jobs._row(db, M.OpsSpcPreview, scope, history._uuid(preview_id)))

    def list_history(self, region=None, *, view=None, filters=None, limit=50, cursor=None, watermark=None):
        account, _ = self.resolve_verified_account()
        try:
            return history.list_history(self, account, _region(region, view), filters, limit, cursor, watermark)
        except history.HistoryError as exc:
            raise _error(exc) from None

    def get_history_event(self, region, event_id, *, view=None):
        account, _ = self.resolve_verified_account()
        try:
            return history.get_history_event(self, account, _region(region, view), event_id)
        except history.HistoryError as exc:
            raise _error(exc) from None

    @contextmanager
    def _write(self, account, region, actor):
        scope = None
        started = monotonic()
        try:
            with self._sessions() as db, begin_immediate(db):
                scope = self._scope(db, region)
                _require((scope.account_id, scope.actor_id) == (account, actor),
                         "AUTH_REQUIRED", "The verified local caller changed.")
                self._authorize(db, scope, CORRECTION)
                yield db
                self._authorize(db, scope, CORRECTION)
        except (OpsCenterError, history.HistoryError, SQLAlchemyError) as exc:
            error = (OpsCenterError("AUDIT_UNAVAILABLE", "The correction could not be committed.")
                     if isinstance(exc, SQLAlchemyError) else exc)
            status = {401: "DENIED", 403: "DENIED", 404: "DENIED", 409: "CONFLICT"}.get(error.status_code, "ERROR")
            self._failure_event(None if error.code == "AUTH_REQUIRED" else scope, status, error.code, None, started)
            raise error from None

    def create_correction(self, region, event_id, *, view=None, reason, correction, request_id,
                          expected_revision, evidence_refs=(), include_replay=False, include_status=False):
        account, actor = self.resolve_verified_account()
        try:
            body, replayed = history.create_audit_correction(
                self, account, _region(region, view), event_id, request_id=request_id,
                expected_revision=expected_revision, reason=reason, correction=correction, actor_id=actor,
                evidence_refs=evidence_refs, channel=self._channel, include_replay=True,
            )
        except history.HistoryError as exc:
            raise _error(exc) from None
        return self._command_result(body, 200 if replayed else 201, replayed, include_status, include_replay)

    def export_history(self, region=None, *, view=None, format, filters=None, watermark):
        account, _ = self.resolve_verified_account()
        try:
            return history.export_history(self, account, _region(region, view),
                                          format=format, filters=filters, watermark=watermark)
        except history.HistoryError as exc:
            raise _error(exc) from None

    def search_catalog(self, region, *, query, kind=None, limit=50):
        from app.submission_hub.service import _project

        _page_args(limit, 0)
        _require(isinstance(query, str) and bool(query.strip()), "INVALID_INPUT", "A search query is required.")
        models = {
            "FIELD": (M.FieldAvailability, M.FieldAvailability.field_id),
            "DATASET": (M.DatasetAvailability, M.DatasetAvailability.dataset_id),
            "OPERATOR": (M.OperatorRef, M.OperatorRef.name),
        }
        if kind is not None:
            kind = _choice(kind.upper(), models)
        with self._reading(_region(region), "catalog.read") as (db, scope):
            items = []
            tables = inspect(db.connection())
            for label in (models if kind is None else (kind,)):
                model, identifier = models[label]
                if not tables.has_table(model.__tablename__):
                    continue
                select_rows = select(model).where(identifier.icontains(query.strip(), autoescape=True))
                if label == "OPERATOR":
                    select_rows = select_rows.order_by(identifier, model.scope)
                else:
                    select_rows = select_rows.where(model.region == scope.region, model.available.is_(True))
                    select_rows = select_rows.order_by(identifier, model.id)
                for row in db.scalars(select_rows.limit(limit - len(items))):
                    observed_at = row.updated_at if label == "OPERATOR" else row.last_verified
                    item = _project(row, exclude=("params_json", "notes", "user_edited"))
                    item.update(kind=label, source="LOCAL_CATALOG",
                                as_of=_iso(datetime.fromtimestamp(observed_at, timezone.utc)))
                    items.append(jobs._public(item))
                if len(items) == limit:
                    break
            return dict(items=items, status="OK" if items else "INCOMPLETE",
                        reason=None if items else "CATALOG_EVIDENCE_UNAVAILABLE",
                        source="LOCAL_CATALOG", brain_calls=0)

    def get_alpha_dossier(self, region, alpha_id):
        from app.heuristics import dossier

        alpha_id = _id(alpha_id)
        with self._reading(_region(region), "dossier.read") as (db, scope):
            links = self._links(db, scope, alpha_id=alpha_id)
            if links["dossier_url"] is None:
                raise _missing()
            tables = inspect(db.connection())
            required = (M.AlphaObservation, M.ResearchCandidate)
            saved = None
            if all(tables.has_table(model.__tablename__) for model in required):
                try:
                    subject = dossier._resolve(db, scope.account_id, alpha_id, include_library=False)
                except dossier.DossierNotFoundError:
                    subject = dossier._Dossier(dossier._library_key(alpha_id), alpha_id, [], [], [])
                candidates = [row for row in subject.candidates if dossier._object(row.settings).get("region")
                              == scope.region]
                keys = {row.dossier_key for row in candidates}
                other_keys = {row.dossier_key for row in subject.candidates if row not in candidates}
                observations = []
                for row in subject.observations:
                    evidence = dossier._object(row.evidence)
                    settings = dossier._object(evidence.get("settings"))
                    source_settings = dossier._object(dossier._object(evidence.get("library_row")).get("settings"))
                    observed_region = evidence.get("region") or settings.get("region") or source_settings.get("region")
                    if (observed_region == scope.region
                            or observed_region is None and row.dossier_key in keys - other_keys):
                        observations.append(row)
                library = [row for row in dossier._saved_library_rows(db, scope.account_id, alpha_id)
                           if dossier._object(row.get("settings")).get("region") == scope.region]
                if candidates or observations or library:
                    subject = dossier._Dossier(subject.key, alpha_id, candidates, observations, library)
                    saved, _ = dossier._view(db, scope.account_id, subject)
                    if saved["overview"]["profile"]["region"] != scope.region:
                        saved = None
            return dict(alpha_id=alpha_id, region=scope.region, dossier=jobs._public(saved), links=links,
                        source="ALPHA_DOSSIER_022", status="OK" if saved else "INCOMPLETE",
                        reason=None if saved else "DOSSIER_EVIDENCE_UNAVAILABLE", brain_calls=0)

    def get_staging_summary(self, region, *, status=None, limit=50):
        from app.submission_hub.history import staging_rows

        _page_args(limit, 0)
        if status is not None:
            _choice(status, {"STAGED", "SUBMITTED", "REMOVED"})
        with self._reading(_region(region), "staging.read") as (db, scope):
            available = inspect(db.connection()).has_table(M.SubmissionStagingItem.__tablename__)
            rows = staging_rows(db, scope.account_id, region=scope.region, status=status) if available else []
            fields = ("id", "region", "alpha_id", "track", "status", "priority_order", "created_at", "updated_at")
            return dict(items=[{key: row[key] for key in fields} for row in rows[:limit]],
                        coverage=dict(matched=len(rows) if available else None, returned=min(len(rows), limit),
                                      reason=None if available else "STAGING_EVIDENCE_UNAVAILABLE"),
                        source="SUBMISSION_STAGING_024", brain_calls=0)

    def get_preflight_check(self, region, candidate_ref):
        from app.quality_guards import service as quality

        ref = _ref(candidate_ref, "PREFLIGHT_CANDIDATE")
        with self._reading(_region(region), "preflight.read") as (db, scope):
            try:
                saved = self._source_for(db, scope, ref)
            except OpsCenterError as exc:
                if exc.code != "NOT_FOUND":
                    raise
                saved = quality._local_evidence(db, scope.account_id, ref)
                if saved is None or saved.get("region") != scope.region or saved.get("account_id") != scope.account_id:
                    raise _missing() from None
            candidate = {key: saved.get(key) for key in ("expression", "settings")}
            candidate["candidate_id"] = ref["id"]
            if ref["kind"] in ("ACTIVE", "STAGED", "CANDIDATE"):
                candidate["candidate_ref"] = ref
            source = jobs._public({**ref, "source": saved.get("source"), "as_of": saved.get("as_of")})
            try:
                candidates = quality._candidates([candidate], scope.region)
            except quality.QualityGuardsError:
                return dict(status="INCOMPLETE", reason="CANDIDATE_BASIS_UNAVAILABLE", warnings=[],
                            source_refs=[source], brain_calls=0)
            quality_service = quality.QualityGuardsService(
                clock=self._clock, session_generation_provider=self._session_generation,
            )
            inputs = quality_service._preflight_inputs(db, scope.account_id, scope.region, None)
            result, _, _ = quality_service._score_preflight(scope.account_id, scope.region, candidates, inputs)
            return {**jobs._public(result), "source_refs": [source], "brain_calls": 0}

    def get_radar_status(self, region, *, snapshot_id=None):
        from app.quality_guards.reports import radar_view

        model = M.QualityRadarSnapshot
        with self._reading(_region(region), "radar.read") as (db, scope):
            query = jobs._scoped(model, scope)
            if snapshot_id is not None:
                query = query.where(model.id == history._uuid(snapshot_id))
            row = (db.scalar(query.order_by(model.created_at.desc(), model.id).limit(1))
                   if inspect(db.connection()).has_table(model.__tablename__) else None)
            if row is None and snapshot_id is not None:
                raise _missing()
            return dict(snapshot=jobs._public(radar_view(row)) if row else None,
                        status="OK" if row else "INCOMPLETE",
                        reason=None if row else "RADAR_EVIDENCE_UNAVAILABLE", source="QUALITY_RADAR_025", brain_calls=0)
