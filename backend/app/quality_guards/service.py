"""Offline policy, preflight and diagnostic persistence for Spec 025."""

from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from math import isfinite, isnan
from secrets import token_bytes
import re
from uuid import UUID, uuid4

from sqlalchemy import inspect, or_, select, text, update
from sqlalchemy.orm import Session

from app.analytics import alpha_library
from app.db import models as M
from app.db.base import SessionLocal
from app.submission_hub.service import (
    _iso, _project, begin_immediate, canonical_json_bytes, canonical_sha256,
    initialize_submission_hub_sqlite, parse_strict_json, sanitize_evidence,
)

from . import ast_dedup as ast, direction_radar, expr_guard, failure_taxonomy, is_ladder


class QualityGuardsError(Exception):
    def __init__(self, code, message, details=None, *, status_code=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = {} if details is None else details
        self.status_code = status_code if status_code is not None else {
            "INVALID_INPUT": 400, "AUTH_REQUIRED": 401, "NOT_FOUND": 404,
            "REVISION_CONFLICT": 409, "STATE_CONFLICT": 409, "HASH_MISMATCH": 409,
            "INTERNAL_ERROR": 500,
        }[code]


def _invalid(message):
    return QualityGuardsError("INVALID_INPUT", message)


def _missing():
    return QualityGuardsError("NOT_FOUND", "The requested record was not found in this scope.")


def _state(message):
    return QualityGuardsError("STATE_CONFLICT", message)


def _identifier(value, key):
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f"{key} must be a nonempty string.")
    return value


def _optional_identifier(value, key):
    return None if value is None else _identifier(value, key)


def _region(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z]{3}", value):
        raise _invalid("Region must be a three-letter code.")
    return value.upper()


def _uuid(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError):
        raise _invalid("Expected a UUID.") from None


def _time(value):
    try:
        if isinstance(value, str) and "T" in value:
            value = datetime.fromisoformat(value)
            if value.utcoffset() is None:
                raise ValueError
        if isinstance(value, datetime):
            if value.utcoffset() is not None:
                return value.astimezone(timezone.utc).replace(tzinfo=None)
            return value
    except (ValueError, OverflowError):
        pass
    raise _invalid("Expected an ISO 8601 timestamp with a UTC offset.")


def _choice(value, choices, key):
    if value not in choices:
        raise _invalid(f"Invalid {key}.")
    return value


def _number(value):
    if type(value) not in (int, float, Decimal):
        return False
    try:
        return isfinite(value)
    except (ValueError, OverflowError):
        return False


def _tag(value):
    if isinstance(value, dict):
        return {str(key): _tag(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_tag(item) for item in value]
    if isinstance(value, (float, Decimal)) and not _number(value):
        return {"kind": "NAN" if isnan(value) else "POS_INF" if value > 0 else "NEG_INF"}
    return value


def _encode(value):
    return canonical_json_bytes(value).decode("utf-8")


def _hash(domain, value):
    try:
        return canonical_sha256({"domain": f"quality-guards/{domain}", "version": 1, "payload": value})
    except (TypeError, ValueError, ArithmeticError, RecursionError):
        raise _invalid("Invalid canonical request or evidence.") from None


def _local_identity():
    from app.modules.submission_hub import _local_identity as submission_identity

    return submission_identity()


def _generation():
    from app.brain.engine import get_session_generation

    return get_session_generation()


def _scope_query(model, account, region=None):
    query = select(model).where(model.account_id == account)
    return query.where(model.region == region) if region is not None else query


def _by_id(db, model, account, identifier, region=None):
    row = db.scalar(_scope_query(model, account, region).where(model.id == _uuid(identifier)))
    if row is None:
        raise _missing()
    return row


def _evaluation_result(result, *, include_replay, replayed):
    return (result, replayed) if include_replay else result


def _replay(db, model, account, request_id, request_hash, *, kind=None):
    query = _scope_query(model, account).where(model.request_id == request_id)
    if kind is not None:
        query = query.where(model.report_kind == kind)
    row = db.scalar(query)
    if row is not None and row.request_hash != request_hash:
        raise QualityGuardsError("HASH_MISMATCH", "The request ID already belongs to a different request.")
    return row


def _revision(actual, expected):
    if type(expected) is not int or expected < 0:
        raise _invalid("expected_revision must be a nonnegative integer.")
    if actual != expected:
        raise QualityGuardsError("REVISION_CONFLICT", "The scoped revision has changed.",
                                 {"current_revision": actual})


def _cas(db, row, **changes):
    model = type(row)
    revision = row.revision
    result = db.execute(update(model).where(
        model.account_id == row.account_id, model.region == row.region,
        model.id == row.id, model.revision == revision,
    ).values(revision=revision + 1, **changes).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        db.refresh(row)
        _revision(row.revision, revision)
    db.refresh(row)


DEFAULT_POLICY = {
    "strict_self_ratio": False, "dedup_similarity_threshold": 0.85, "dead_core_ttl_hours": 48,
    "dead_core_exhaustion_threshold": 12, "radar_sharpe_threshold": 1.0,
}
_CORE_STATES = ("ACTIVE", "RELEASED", "EXPIRED")
_FIELD_SCOPES = ("SESSION", "PERSISTENT")
_FIELD_REASONS = ("MISSING_DATA", "LOW_COVERAGE", "INACCESSIBLE", "REPEATED_FIELD_FAILURE")
_DIRECTION_KINDS = ("BATCH", "CAMPAIGN", "DATASET", "ALPHA_FAMILY")
_REPORT_KINDS = ("IS_LADDER", "FAILURE_TAXONOMY")
_BUCKETS = ("RESEARCH_HYPOTHESIS", "PLATFORM_PERMISSION_RULE", "TECHNICAL_NOISE", "UNCLASSIFIED")
_VERDICTS = ("PASS", "WARN", "REJECT", "QUARANTINED")
_EVENT_STATUSES = {
    **dict.fromkeys(("POLICY_CHANGED", "PREFLIGHT_RUN", "DEAD_CORE_ATTEMPT", "FAILURE_TAXONOMY", "CORRECTION"), ("OK",)),
    "EXPR_FINDING": ("WARN", "STRICT_REJECT"),
    **dict.fromkeys(("DEAD_CORE_BANNED", "DEAD_CORE_EXTENDED", "FIELD_ADDED", "FIELD_OVERRIDDEN"), ("ACTIVE",)),
    **dict.fromkeys(("DEAD_CORE_RELEASED", "FIELD_RELEASED", "FIELD_EXPIRED"), ("RELEASED",)),
    "DEAD_CORE_EXPIRED": ("EXPIRED",), "FIELD_OVERRIDE_ENDED": ("ACTIVE", "RELEASED"),
    "RADAR_SNAPSHOT": ("GREEN", "YELLOW", "RED", "DEAD"),
    "IS_LADDER": ("FAIL", "NOT_EVALUATED", "PASS"), "FAILURE_CLASSIFIED": _BUCKETS,
}
_OVERRIDE_CLEAR = dict.fromkeys(("override_from", "override_until", "override_reason", "override_source"))
_CURSOR_KEY = token_bytes(32)
_CURRENT_GENERATION = object()


def _policy(db, account, region, now=None):
    row = db.scalar(_scope_query(M.QualityGuardPolicy, account, region))
    if row is None and now is not None:
        row = M.QualityGuardPolicy(id=str(uuid4()), account_id=account, region=region, revision=1,
                                   created_at=now, updated_at=now, **DEFAULT_POLICY)
        db.add(row)
        db.flush()
    return row


def _policy_view(row, region):
    if row is None:
        return {"region": region, **DEFAULT_POLICY, "revision": 0, "updated_at": None}
    return _project(row, exclude=("id", "account_id", "created_at"))


def _positive_int(value):
    return type(value) is int and 1 <= value <= 2**63 - 1


def _ttl(now, value):
    if _positive_int(value):
        try:
            return now + timedelta(hours=value)
        except OverflowError:
            pass
    raise _invalid("TTL must be a representable positive number of hours.")


def _core_view(row, now):
    view = _project(row, exclude=("account_id", "created_at"))
    if row.status == "ACTIVE" and row.expires_at <= now:
        view.update(status="EXPIRED", attempt_count=0, ended_at=_iso(row.expires_at))
    return view


def _field_end(row, now, generation):
    if row.status != "ACTIVE":
        return None
    if row.expires_at is not None and row.expires_at <= now:
        return row.expires_at
    if row.scope == "SESSION" and row.session_generation != generation:
        return now
    return None


def _field_view(row, now, generation):
    view = _project(row, exclude=("account_id", "created_at", "session_generation", *_OVERRIDE_CLEAR),
                    rename={"evidence_json": "evidence"})
    end = _field_end(row, now, generation)
    if end is not None:
        view.update(status="RELEASED", released_at=_iso(end))
    active = view["status"] == "ACTIVE"
    override = None
    if row.override_until is not None and active and now < row.override_until:
        override = {"entry_id": row.id, "starts_at": _iso(row.override_from), "expires_at": _iso(row.override_until),
                    "reason": row.override_reason, "source": row.override_source, "effective": row.override_from <= now}
    return {**view, "override": override, "effective_blocked": active and not (override and override["effective"])}


class QualityGuardsService:
    """Use a verified local identity and trusted, offline evidence adapters.

    The optional providers are for already scoped server-side data. A reference resolver
    receives (db, account_id, {kind, id}) and returns the stored evidence with provenance.
    """

    def __init__(self, session_factory=None, *, clock=None, identity_provider=None,
                 session_generation_provider=None, evidence_resolver=None, cursor_key=None, initialize=True):
        self._sessions = SessionLocal if session_factory is None else session_factory
        if session_factory is not None and initialize:
            with self._sessions() as db:
                initialize_submission_hub_sqlite(db.get_bind())
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._identity = identity_provider or _local_identity
        self._generation = session_generation_provider or _generation
        self._evidence_resolver = evidence_resolver or _local_evidence
        self._cursor_key = _CURSOR_KEY if cursor_key is None else cursor_key

    def resolve_verified_account(self):
        identity = self._identity()
        if identity and all(isinstance(value, str) and value.strip() for value in identity):
            account, actor = identity
            return account, actor
        raise QualityGuardsError("AUTH_REQUIRED", "A verified local account is required.")

    def _authorize(self, account, actor=None):
        verified_account, verified_actor = self.resolve_verified_account()
        if account != verified_account or (actor is not None and actor != verified_actor):
            raise QualityGuardsError("AUTH_REQUIRED", "The verified local identity has changed.")
        return verified_actor

    def _now(self):
        return _time(self._clock())

    @contextmanager
    def _read(self, account):
        self._authorize(account)
        with self._sessions() as db, db.begin():
            db.execute(text("BEGIN"))
            yield db
            self._authorize(account)

    @contextmanager
    def _write(self, account, actor):
        self._authorize(account, actor)
        with self._sessions() as db, begin_immediate(db):
            self._authorize(account, actor)
            yield db
            self._authorize(account, actor)

    @contextmanager
    def _branch_write(self, account, actor, db):
        if db is None:
            with self._write(account, actor) as owned:
                yield owned
        else:
            # Scheduler callers already hold the writer lock and commit both records together.
            self._authorize(account, actor)
            yield db
            self._authorize(account, actor)

    @staticmethod
    def _check_evidence_scope(record, account, region, *, alpha_id=None):
        if not isinstance(record, dict) or any(record.get(key) not in (None, account) for key in (
            "account_id", "owner", "alpha_owner",
        )):
            raise _missing()
        actual_region = record.get("region")
        actual_region = _region(actual_region) if actual_region is not None else None
        actual_alpha = _optional_identifier(record.get("alpha_id"), "evidence alpha_id")
        if region is not None and actual_region not in (None, region):
            raise _missing()
        if alpha_id is not None and actual_alpha not in (None, alpha_id):
            raise _missing()
        return {**record, "region": actual_region or region, "alpha_id": actual_alpha or alpha_id}

    def _resolve(self, db, account, region, evidence_ref, *, alpha_id=None):
        reference = _ref(evidence_ref)
        record = self._evidence_resolver(db, account, reference)
        if not isinstance(record, dict) or (region is not None and record.get("region") is None) or (
            alpha_id is not None and record.get("alpha_id") != alpha_id
        ):
            raise _missing()
        return self._check_evidence_scope({**record, "reference": reference}, account, region, alpha_id=alpha_id)

    def _audit(self, db, account, region, actor, now, event, reason, *, status="OK", source="ui",
               evidence=None, alpha_id=None, **refs):
        from .history import verified_dossier

        _choice(status, _EVENT_STATUSES[event], "audit status")
        evidence = _public_evidence(evidence or {})
        row = M.QualityGuardAuditEvent(
            id=str(uuid4()), account_id=account, region=region, actor_id=actor,
            occurred_at=now, event_type=event, status=status, alpha_id=alpha_id,
            reason=_safe_text(_identifier(reason, "reason")), source=_safe_text(_identifier(source, "source")),
            evidence_json=_encode({"data": evidence, "dossier_verified": verified_dossier(db, account, alpha_id)}),
            **refs,
        )
        db.add(row)
        return row

    def get_policy(self, account_id, region):
        region = _region(region)
        with self._read(account_id) as db:
            return _policy_view(_policy(db, account_id, region), region)

    def update_policy(self, account_id, region, *, expected_revision, reason, actor_id, **changes):
        region, reason = _region(region), _safe_text(_identifier(reason, "reason"))
        if not changes or changes.keys() - DEFAULT_POLICY.keys():
            raise _invalid("Specify at least one supported policy change.")
        for key, value in changes.items():
            valid = (type(value) is bool if key == "strict_self_ratio" else _positive_int(value)
                     if key.startswith("dead_core_") else _number(value) and (
                         key != "dedup_similarity_threshold" or 0 <= value <= 1))
            if not valid:
                raise _invalid(f"Invalid {key}.")
        with self._write(account_id, actor_id) as db:
            now = self._now()
            row = _policy(db, account_id, region)
            prior = _policy_view(row, region)
            _revision(prior["revision"], expected_revision)
            self._reconcile(db, now, self._generation(), account_id, region)
            if row is None:
                row = M.QualityGuardPolicy(id=str(uuid4()), account_id=account_id, region=region, revision=1,
                                           created_at=now, updated_at=now, **(DEFAULT_POLICY | changes))
                db.add(row)
                db.flush()
            else:
                _cas(db, row, updated_at=now, **changes)
            view = _policy_view(row, region)
            self._audit(db, account_id, region, actor_id, now, "POLICY_CHANGED", reason,
                        evidence={"prior": prior, "current": view})
            return view

    def _end_override(self, db, row, when, *, actor="system", source="maintenance"):
        evidence = {"entry_id": row.id, "starts_at": row.override_from, "expires_at": row.override_until,
                    "reason": row.override_reason, "source": row.override_source, "effective_at": when}
        _cas(db, row, updated_at=when, **_OVERRIDE_CLEAR)
        self._audit(db, row.account_id, row.region, actor, when, "FIELD_OVERRIDE_ENDED", "Field override ended.",
                    status="ACTIVE", source=source, evidence=evidence, field_entry_id=row.id)

    def _reconcile(self, db, now, generation, account=None, region=None, generation_since=None):
        dead, field = M.QualityDeadCore, M.QualityFieldBlacklist
        dead_query = select(dead).where(dead.status == "ACTIVE", dead.expires_at <= now)
        stale_generation = field.session_generation.is_distinct_from(generation)
        field_query = select(field).where(field.status == "ACTIVE", or_(
            field.expires_at <= now, field.override_until <= now, (field.scope == "SESSION") & stale_generation,
        ))
        counts = {"dead_core_expired": 0, "field_expired": 0, "field_override_ended": 0}
        for model, query in ((dead, dead_query), (field, field_query)):
            if account is not None:
                query = query.where(model.account_id == account)
            if region is not None:
                query = query.where(model.region == region)
            for row in db.scalars(query.order_by(model.id)).all():
                if model is dead:
                    when = row.expires_at
                    prior = _core_view(row, row.activated_at)
                    _cas(db, row, status="EXPIRED", attempt_count=0, ended_at=when, updated_at=when)
                    self._audit(db, row.account_id, row.region, "system", when, "DEAD_CORE_EXPIRED",
                                "Dead-Core quarantine expired.", status="EXPIRED", source="maintenance",
                                dead_core_id=row.id, evidence={"prior": prior, "current": _core_view(row, now),
                                                               "effective_at": when})
                    counts["dead_core_expired"] += 1
                    continue
                end = _field_end(row, now, generation)
                if generation_since is not None and row.scope == "SESSION" and row.session_generation != generation:
                    # A surviving row can predate process startup or the most recent switch.
                    session_end = max(row.updated_at, generation_since)
                    end = min(end, session_end)
                if row.override_until is not None and (end is not None or row.override_until <= now):
                    self._end_override(db, row, min(row.override_until, end or now))
                    counts["field_override_ended"] += 1
                if end is not None:
                    prior = _field_view(row, row.blocked_at, row.session_generation)
                    _cas(db, row, status="RELEASED", released_at=end, updated_at=end, **_OVERRIDE_CLEAR)
                    self._audit(db, row.account_id, row.region, "system", end, "FIELD_EXPIRED", "Field block expired.",
                                status="RELEASED", source="maintenance", field_entry_id=row.id,
                                evidence={"prior": prior, "current": _field_view(row, now, generation),
                                          "effective_at": end, "boundary": "TTL" if end == row.expires_at else "SESSION"})
                    counts["field_expired"] += 1
        return counts

    def reconcile_expirations(self, account_id=None, now=None, active_session_generation=_CURRENT_GENERATION,
                              *, generation_since=None):
        """System maintenance may reconcile every account without authorizing a user request."""
        with self._sessions() as db, begin_immediate(db):
            now = self._now() if now is None else _time(now)
            generation = self._generation() if active_session_generation is _CURRENT_GENERATION else active_session_generation
            return self._reconcile(db, now, generation, account_id, generation_since=generation_since)

    def list_dead_cores(self, account_id, region, *, status=None):
        region = _region(region)
        _choice(status, (None, *_CORE_STATES), "Dead-Core status")
        model = M.QualityDeadCore
        with self._read(account_id) as db:
            now = self._now()
            items = [_core_view(row, now) for row in db.scalars(_scope_query(model, account_id, region))]
        return {"items": _recent(item for item in items if status is None or item["status"] == status)}

    def ban_dead_core(self, account_id, region, *, core_hash, expected_revision, reason, actor_id,
                      ttl_hours=None, source="ui"):
        region = _region(region)
        if not isinstance(core_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", core_hash):
            raise _invalid("Invalid core hash.")
        reason, source = _safe_text(_identifier(reason, "reason")), _safe_text(_identifier(source, "source"))
        with self._write(account_id, actor_id) as db:
            now = self._now()
            self._reconcile(db, now, self._generation(), account_id, region)
            row = _core_row(db, account_id, region, core_hash)
            _revision(row.revision if row else 0, expected_revision)
            if row is not None and row.status == "ACTIVE":
                raise _state("The Dead-Core quarantine is already active.")
            prior = _core_view(row, now) if row else None
            preview = row.core_preview if row else _core_preview(db, account_id, region, core_hash)
            policy = _policy(db, account_id, region, now)
            expires = _ttl(now, policy.dead_core_ttl_hours if ttl_hours is None else ttl_hours)
            values = {"status": "ACTIVE", "reason": reason, "source": source, "activated_at": now,
                      "expires_at": expires, "ended_at": None, "updated_at": now}
            if row is None:
                row = M.QualityDeadCore(id=str(uuid4()), account_id=account_id, region=region, core_hash=core_hash,
                                        core_preview=preview, attempt_count=0, revision=1, created_at=now, **values)
                db.add(row)
                db.flush()
            else:
                _cas(db, row, **values)
            view = _core_view(row, now)
            self._audit(db, account_id, region, actor_id, now, "DEAD_CORE_BANNED", reason, status="ACTIVE",
                        source=source, dead_core_id=row.id, evidence={"prior": prior, "current": view})
            return view

    def release_dead_core(self, account_id, entry_id, *, expected_revision, reason, actor_id, source="ui"):
        return self._change_core(account_id, entry_id, expected_revision, reason, actor_id, source, None)

    def extend_dead_core(self, account_id, entry_id, *, expected_revision, reason, expires_at, actor_id, source="ui"):
        return self._change_core(account_id, entry_id, expected_revision, reason, actor_id, source, _time(expires_at))

    def _change_core(self, account, entry_id, expected, reason, actor, source, expiry):
        reason, source = _safe_text(_identifier(reason, "reason")), _safe_text(_identifier(source, "source"))
        with self._write(account, actor) as db:
            now = self._now()
            row = _by_id(db, M.QualityDeadCore, account, entry_id)
            self._reconcile(db, now, self._generation(), account, row.region)
            _revision(row.revision, expected)
            if row.status != "ACTIVE":
                raise _state("An active Dead-Core quarantine is required.")
            prior = _core_view(row, now)
            if expiry is None:
                event = "DEAD_CORE_RELEASED"
                changes = {"status": "RELEASED", "ended_at": now, "attempt_count": 0}
            else:
                if expiry <= row.expires_at:
                    raise _state("The new expiry must be later than the current expiry.")
                event, changes = "DEAD_CORE_EXTENDED", {"expires_at": expiry}
            _cas(db, row, updated_at=now, reason=reason, source=source, **changes)
            view = _core_view(row, now)
            self._audit(db, account, row.region, actor, now, event, reason, status=row.status, source=source,
                        dead_core_id=row.id, evidence={"prior": prior, "current": view})
            return view

    def record_refinement_attempt(self, account_id, region, *, core_expression_or_hash, attempt_id,
                                  baseline_metrics, observed_metrics, failure_bucket=None, actor_id, source, db=None):
        """Accept a completed attempt from verified local lineage, in arrival order."""
        region = _region(region)
        attempt_id, source = _identifier(attempt_id, "attempt_id"), _identifier(source, "source")
        _choice(failure_bucket, (None, *_BUCKETS), "failure bucket")
        key, preview = _core_key(core_expression_or_hash)
        evidence = {"attempt_id": attempt_id, "core_hash": key, "origin": source, "failure_bucket": failure_bucket,
                    "baseline": _tag(baseline_metrics), "observed": _tag(observed_metrics)}
        digest = _hash("refinement-attempt", {"account_id": account_id, "region": region, **evidence})
        with self._branch_write(account_id, actor_id, db) as db:
            audit = M.QualityGuardAuditEvent
            replay = db.scalar(_scope_query(audit, account_id).where(audit.event_type == "DEAD_CORE_ATTEMPT",
                                                                    audit.attempt_id == attempt_id))
            if replay is not None:
                if replay.attempt_hash != digest:
                    raise QualityGuardsError("HASH_MISMATCH", "The attempt ID already belongs to different evidence.")
                return _project(replay)["evidence_json"]["data"]["outcome"]
            now = self._now()
            if failure_bucket in ("PLATFORM_PERMISSION_RULE", "TECHNICAL_NOISE") or not _comparable(
                baseline_metrics, observed_metrics, account_id, region, key,
            ):
                row = _core_row(db, account_id, region, key)
                view = _core_view(row, now) if row else None
                return {"disposition": "IGNORED", "attempt_count": view["attempt_count"] if view else 0,
                        "entry": view, "quarantine_activated": False}
            self._reconcile(db, now, self._generation(), account_id, region)
            row = _core_row(db, account_id, region, key)
            prior = _core_view(row, now) if row else None
            activates = False
            if row is not None and row.status == "ACTIVE":
                disposition = "ALREADY_QUARANTINED"
            else:
                policy = _policy(db, account_id, region, now)
                improved = any(observed_metrics[name] > baseline_metrics[name] for name in ("sharpe", "fitness"))
                count = 0 if improved else (row.attempt_count if row else 0) + 1
                disposition = "RESET" if improved else "COUNTED"
                activates = count >= policy.dead_core_exhaustion_threshold
                values = {"attempt_count": count, "updated_at": now, "source": _safe_text(source),
                          "reason": "Refinement improved." if improved else "Neither Sharpe nor Fitness improved."}
                if activates:
                    values.update(status="ACTIVE", activated_at=now, ended_at=None,
                                  expires_at=_ttl(now, policy.dead_core_ttl_hours))
                    disposition = "QUARANTINED"
                if row is None:
                    row = M.QualityDeadCore(id=str(uuid4()), account_id=account_id, region=region, core_hash=key,
                                            core_preview=preview or _core_preview(db, account_id, region, key),
                                            created_at=now, revision=1, **({"status": "RELEASED"} | values))
                    db.add(row)
                    db.flush()
                else:
                    _cas(db, row, **values)
            view = _core_view(row, now)
            outcome = {"disposition": disposition, "attempt_count": row.attempt_count, "entry": view,
                       "quarantine_activated": activates}
            self._audit(db, account_id, region, actor_id, now, "DEAD_CORE_ATTEMPT", "Refinement attempt received.",
                        source=source, dead_core_id=row.id, attempt_id=attempt_id, attempt_hash=digest,
                        evidence={**evidence, "prior": prior, "outcome": outcome})
            if activates:
                self._audit(db, account_id, region, actor_id, now, "DEAD_CORE_BANNED", "Refinement streak exhausted.",
                            status="ACTIVE", source=source, dead_core_id=row.id,
                            evidence={"prior": prior, "current": view, "trigger_attempt_id": attempt_id})
            return outcome

    def list_field_blacklist(self, account_id, region, *, scope=None, status=None, field_name=None):
        region = _region(region)
        _choice(scope, (None, *_FIELD_SCOPES), "field scope")
        _choice(status, (None, "ACTIVE", "RELEASED"), "field status")
        model = M.QualityFieldBlacklist
        with self._read(account_id) as db:
            now, generation = self._now(), self._generation()
            query = _scope_query(model, account_id, region).where(or_(
                model.scope == "PERSISTENT", model.session_generation == generation,
            ))
            if scope is not None:
                query = query.where(model.scope == scope)
            if field_name is not None:
                query = query.where(model.field_name == _identifier(field_name, "field_name"))
            items = [_field_view(row, now, generation) for row in db.scalars(query)]
        return {"items": _recent(item for item in items if status is None or item["status"] == status)}

    def add_field_blacklist(self, account_id, region, *, field_name, scope, reason_code, reason, evidence_ref,
                            expected_revision, actor_id, expires_at=None, source="ui"):
        region, field_name = _region(region), _identifier(field_name, "field_name")
        _choice(scope, _FIELD_SCOPES, "field scope")
        _choice(reason_code, _FIELD_REASONS, "reason_code")
        reason, source = _safe_text(_identifier(reason, "reason")), _safe_text(_identifier(source, "source"))
        with self._write(account_id, actor_id) as db:
            now, generation = self._now(), self._generation()
            if scope == "SESSION" and not generation:
                raise QualityGuardsError("AUTH_REQUIRED", "A verified session generation is required.")
            expiry = _future(expires_at, now) if expires_at is not None else None
            self._reconcile(db, now, generation, account_id, region)
            model = M.QualityFieldBlacklist
            session = generation if scope == "SESSION" else None
            row = db.scalar(_scope_query(model, account_id, region).where(
                model.field_name == field_name, model.scope == scope, model.session_generation == session,
            ))
            _revision(row.revision if row else 0, expected_revision)
            if row is not None and row.status == "ACTIVE":
                raise _state("The field entry is already active.")
            evidence = _field_health(self._resolve(db, account_id, region, evidence_ref), field_name, reason_code)
            prior = _field_view(row, now, generation) if row else None
            _policy(db, account_id, region, now)
            values = {"status": "ACTIVE", "reason_code": reason_code, "reason": reason, "source": source,
                      "evidence_json": _encode(evidence), "blocked_at": now, "expires_at": expiry,
                      "released_at": None, "updated_at": now, **_OVERRIDE_CLEAR}
            if row is None:
                row = model(id=str(uuid4()), account_id=account_id, region=region, field_name=field_name, scope=scope,
                            session_generation=session, revision=1, created_at=now, **values)
                db.add(row)
                db.flush()
            else:
                _cas(db, row, **values)
            view = _field_view(row, now, generation)
            self._audit(db, account_id, region, actor_id, now, "FIELD_ADDED", reason, status="ACTIVE", source=source,
                        field_entry_id=row.id, evidence={"prior": prior, "current": view})
            return view

    def release_field_blacklist(self, account_id, entry_id, *, expected_revision, reason, actor_id, source="ui"):
        return self._change_field(account_id, entry_id, expected_revision, reason, actor_id, source, None)

    def override_field_blacklist(self, account_id, entry_id, *, expected_revision, reason, expires_at,
                                 actor_id, source="ui"):
        return self._change_field(account_id, entry_id, expected_revision, reason, actor_id, source, _time(expires_at))

    def _change_field(self, account, entry_id, expected, reason, actor, source, expiry):
        reason, source = _safe_text(_identifier(reason, "reason")), _safe_text(_identifier(source, "source"))
        with self._write(account, actor) as db:
            now, generation = self._now(), self._generation()
            row = _by_id(db, M.QualityFieldBlacklist, account, entry_id)
            if row.scope == "SESSION" and row.session_generation != generation:
                raise _missing()
            self._reconcile(db, now, generation, account, row.region)
            _revision(row.revision, expected)
            if row.status != "ACTIVE":
                raise _state("An active field entry is required.")
            prior = _field_view(row, now, generation)
            if expiry is None:
                event = "FIELD_RELEASED"
                values = {"status": "RELEASED", "released_at": now, **_OVERRIDE_CLEAR}
            else:
                event = "FIELD_OVERRIDDEN"
                until = _future(expiry, now)
                if row.expires_at is not None:
                    until = min(until, row.expires_at)
                values = {"override_from": now, "override_until": until, "override_reason": reason,
                          "override_source": source}
            if row.override_until is not None:
                self._audit(db, account, row.region, actor, now, "FIELD_OVERRIDE_ENDED", "Field override ended.",
                            status="ACTIVE", source=source, field_entry_id=row.id, evidence={"prior": prior["override"]})
            _cas(db, row, updated_at=now, **values)
            view = _field_view(row, now, generation)
            self._audit(db, account, row.region, actor, now, event, reason, status=row.status, source=source,
                        field_entry_id=row.id, evidence={"prior": prior, "current": view})
            return view

    def run_preflight(self, account_id, region, *, candidates, request_id=None, actor_id, source="ui",
                      corpus_override=None, db=None, include_replay=False):
        region = _region(region)
        request_id = str(uuid4()) if request_id is None else _uuid(request_id)
        candidates = _candidates(candidates, region)
        request_hash = _hash("preflight/request", {"account_id": account_id, "region": region,
                                                   "candidates": candidates, "source": source,
                                                   "corpus_override": corpus_override})
        self._authorize(account_id, actor_id)
        if db is not None:
            replay = _replay(db, M.QualityPreflightRun, account_id, request_id, request_hash)
            if replay is not None:
                return _evaluation_result(_preflight_view(replay), include_replay=include_replay, replayed=True)
            inputs = self._preflight_inputs(db, account_id, region, corpus_override)
            result, findings, input_hash = self._score_preflight(account_id, region, candidates, inputs)
            generation, as_of, boundary = inputs[:3]
            now = self._now()
            if now < as_of or (boundary is not None and now >= boundary):
                raise _state("Preflight inputs changed while evaluating the batch. Retry the request.")
            saved = self._save_preflight(db, account_id, region, actor_id, source, request_id,
                                         request_hash, generation, now, result, findings, input_hash)
            return _evaluation_result(saved, include_replay=include_replay, replayed=False)
        with self._sessions() as owner, owner.get_bind().connect() as connection:
            # PRAGMA data_version values are comparable only on the same SQLite connection.
            for _ in range(4):
                with Session(bind=connection) as db, db.begin():
                    db.execute(text("BEGIN"))
                    version = db.scalar(text("PRAGMA data_version"))
                    replay = _replay(db, M.QualityPreflightRun, account_id, request_id, request_hash)
                    if replay is not None:
                        self._authorize(account_id, actor_id)
                        return _evaluation_result(_preflight_view(replay), include_replay=include_replay, replayed=True)
                    inputs = self._preflight_inputs(db, account_id, region, corpus_override)
                result, findings, input_hash = self._score_preflight(account_id, region, candidates, inputs)
                generation, as_of, boundary = inputs[:3]
                with Session(bind=connection, autoflush=False) as db, begin_immediate(db):
                    self._authorize(account_id, actor_id)
                    replay = _replay(db, M.QualityPreflightRun, account_id, request_id, request_hash)
                    if replay is not None:
                        return _evaluation_result(_preflight_view(replay), include_replay=include_replay, replayed=True)
                    now = self._now()
                    if (db.scalar(text("PRAGMA data_version")) != version or self._generation() != generation
                            or now < as_of or (boundary is not None and now >= boundary)):
                        continue
                    saved = self._save_preflight(db, account_id, region, actor_id, source, request_id,
                                                 request_hash, generation, now, result, findings, input_hash)
                    return _evaluation_result(saved, include_replay=include_replay, replayed=False)
        raise _state("Preflight inputs changed while evaluating the batch. Retry the request.")

    def _preflight_inputs(self, db, account_id, region, corpus_override):
        generation, as_of = self._generation(), self._now()
        fields, cores, boundary = _active_guards(db, account_id, region, as_of, generation)
        policy = _policy_view(_policy(db, account_id, region), region)
        corpus = _corpus(db, account_id, corpus_override)
        catalog = _known_fields(db, region) | {item["field_name"] for item in fields}
        return generation, as_of, boundary, policy, fields, cores, corpus, catalog

    def _score_preflight(self, account_id, region, candidates, inputs):
        generation, _, _, policy, fields, cores, corpus, catalog = inputs
        result, findings = _evaluate_preflight(candidates, corpus, catalog, policy, fields, cores)
        basis = {"account_id": account_id, "region": region, "candidates": candidates,
                 "policy": policy, "fields": fields, "cores": cores, "corpus": corpus,
                 "coverage": result["coverage"], "catalog": sorted(catalog),
                 "generation_ref": _hash("session", generation) if any(
                     field["scope"] == "SESSION" for field in fields) else None}
        return result, findings, _hash("preflight/input", basis)

    def _save_preflight(self, db, account_id, region, actor_id, source, request_id,
                        request_hash, generation, now, result, findings, input_hash):
        self._reconcile(db, now, generation, account_id, region)
        _policy(db, account_id, region, now)
        counts = result["counts"]
        row = M.QualityPreflightRun(
            id=str(uuid4()), account_id=account_id, region=region, request_id=request_id,
            request_hash=request_hash, input_hash=input_hash, created_at=now, pass_count=counts["PASS"],
            warn_count=counts["WARN"], reject_count=counts["REJECT"], quarantined_count=counts["QUARANTINED"],
            sim_slots_saved=result["sim_slots_saved"], results_json=_encode(result),
        )
        db.add(row)
        db.flush()
        self._audit(db, account_id, region, actor_id, now, "PREFLIGHT_RUN", "Preflight completed.",
                    source=source, preflight_run_id=row.id, evidence={"input_hash": input_hash,
                        "counts": counts, "sim_slots_saved": row.sim_slots_saved,
                        "saved_slot_ids": result["saved_slot_ids"]})
        for candidate_id, alpha_id, finding in findings:
            self._audit(db, account_id, region, actor_id, now, "EXPR_FINDING", finding["message"],
                        status=finding["severity"], source=source, preflight_run_id=row.id,
                        alpha_id=alpha_id, evidence={"candidate_id": candidate_id, "finding": finding})
        self._authorize(account_id, actor_id)
        if self._generation() != generation:
            raise _state("The local session changed during preflight.")
        return _preflight_view(row)

    def list_preflight_runs(self, account_id, region=None):
        return self._list(account_id, M.QualityPreflightRun, _preflight_view, region=region)

    def get_preflight_run(self, account_id, run_id):
        return self._get(account_id, M.QualityPreflightRun, run_id, _preflight_view)

    def evaluate_radar(self, account_id, region, *, direction_key, direction_kind, observations,
                       sharpe_threshold=None, seed=None, pass_counts=None, previous_observations=(), rounds=(),
                       attempted_expressions=(), expressions_complete=True, as_of=None, request_id=None,
                       actor_id, source="ui", include_replay=False, referenced_only=False):
        from .reports import evaluate_radar

        _choice(direction_kind, _DIRECTION_KINDS, "direction kind")
        return evaluate_radar(
            self, account_id, _region(region), direction_key=_identifier(direction_key, "direction_key"),
            direction_kind=direction_kind, observations=observations, sharpe_threshold=sharpe_threshold, seed=seed,
            pass_counts=pass_counts, previous_observations=previous_observations, rounds=rounds,
            attempted_expressions=attempted_expressions, expressions_complete=expressions_complete,
            as_of=as_of, request_id=request_id, actor_id=actor_id, source=_identifier(source, "source"),
            include_replay=include_replay, referenced_only=referenced_only,
        )

    def list_radar_snapshots(self, account_id, *, region=None, direction_kind=None, direction_key=None,
                             signal=None, limit=50):
        from .reports import radar_view

        _choice(direction_kind, (None, *_DIRECTION_KINDS), "direction kind")
        _choice(signal, (None, *_EVENT_STATUSES["RADAR_SNAPSHOT"]), "signal")
        if direction_key is not None:
            _identifier(direction_key, "direction_key")
        return self._list(
            account_id, M.QualityRadarSnapshot, lambda row: radar_view(row, detail=False),
            region=region, direction_kind=direction_kind, direction_key=direction_key, signal=signal, limit=limit,
        )

    def get_radar_snapshot(self, account_id, snapshot_id):
        from .reports import radar_view

        return self._get(account_id, M.QualityRadarSnapshot, snapshot_id, radar_view)

    def evaluate_is_ladder_report(self, account_id, region, *, metrics, alpha_id=None, weight_bands=None,
                                  sharpe_min=None, fitness_min=None, self_corr_max=0.7, subuniverse_rule=None,
                                  correlation_equivalent=False, as_of=None, request_id=None, actor_id, source="ui",
                                  include_replay=False):
        from .reports import evaluate_is_ladder_report

        return evaluate_is_ladder_report(
            self, account_id, _region(region), metrics=metrics, alpha_id=_optional_identifier(alpha_id, "alpha_id"),
            weight_bands=weight_bands, sharpe_min=sharpe_min, fitness_min=fitness_min, self_corr_max=self_corr_max,
            subuniverse_rule=subuniverse_rule, correlation_equivalent=correlation_equivalent, as_of=as_of,
            request_id=request_id, actor_id=actor_id, source=_identifier(source, "source"),
            include_replay=include_replay,
        )

    def evaluate_failure_taxonomy_report(self, account_id, *, region=None, errors=(), check_results=(),
                                         alpha_id=None, as_of=None, request_id=None, actor_id, source="ui",
                                         include_replay=False, evidence_refs=None):
        from .reports import evaluate_failure_taxonomy_report

        return evaluate_failure_taxonomy_report(
            self, account_id, region=_region(region) if region is not None else None, errors=errors,
            check_results=check_results, alpha_id=_optional_identifier(alpha_id, "alpha_id"), as_of=as_of,
            request_id=request_id, actor_id=actor_id, source=_identifier(source, "source"),
            include_replay=include_replay, evidence_refs=evidence_refs,
        )

    def list_diagnostic_reports(self, account_id, *, report_kind=None, region=None, alpha_id=None, limit=50):
        from .reports import diagnostic_view

        _choice(report_kind, (None, *_REPORT_KINDS), "report kind")
        return self._list(
            account_id, M.QualityDiagnosticReport, lambda row: diagnostic_view(row, detail=False),
            region=region, report_kind=report_kind, alpha_id=_optional_identifier(alpha_id, "alpha_id"), limit=limit,
        )

    def get_diagnostic_report(self, account_id, report_id):
        from .reports import diagnostic_view

        return self._get(account_id, M.QualityDiagnosticReport, report_id, diagnostic_view)

    def list_history(self, account_id, filters=None, limit=50, cursor=None, watermark=None):
        from .history import list_history

        return list_history(self, account_id, filters, limit, cursor, watermark)

    def get_history_event(self, account_id, event_id):
        from .history import get_history_event

        return get_history_event(self, account_id, event_id)

    def create_audit_correction(self, account_id, event_id, *, reason, status=None, evidence=None,
                                actor_id, source="ui"):
        from .history import create_audit_correction

        return create_audit_correction(
            self, account_id, event_id, reason=reason, status=status, evidence=evidence, actor_id=actor_id, source=source,
        )

    def export_history(self, account_id, *, format, filters=None, watermark=None):
        from .history import export_history

        return export_history(self, account_id, format=format, filters=filters, watermark=watermark)

    def _list(self, account, model, project, *, region=None, limit=None, **filters):
        query = _scope_query(model, account, _region(region) if region is not None else None)
        for key, value in filters.items():
            if value is not None:
                query = query.where(getattr(model, key) == value)
        order = (model.created_at.desc(), model.id.asc())
        if model is M.QualityRadarSnapshot:
            order = (model.as_of.desc(), *order)
        query = query.order_by(*order)
        if limit is not None:
            if type(limit) is not int or not 1 <= limit <= 200:
                raise _invalid("List limit must be in 1..200.")
            query = query.limit(limit)
        with self._read(account) as db:
            return {"items": [project(row) for row in db.scalars(query)]}

    def _get(self, account, model, entry_id, project):
        with self._read(account) as db:
            return project(_by_id(db, model, account, entry_id))


def _safe_text(value):
    return "[redacted]" if failure_taxonomy._CREDENTIAL.search(value) else value


def _public_evidence(value):
    """Remove transport fields and credential strings from a selected evidence payload."""
    def redact(item):
        if isinstance(item, dict):
            return {_safe_text(key): redact(child) for key, child in item.items()
                    if not failure_taxonomy._SECRET_FIELD.fullmatch(key)}
        if isinstance(item, list):
            return [redact(child) for child in item]
        return _safe_text(item) if isinstance(item, str) else item

    return redact(sanitize_evidence(_tag(value)))


def _local_evidence(db, account, reference):
    """Load the local catalog or account-owned simulation evidence used by the service."""
    kind, identifier = reference["kind"], reference["id"]
    tables = inspect(db.connection())
    if kind in ("FIELD_CATALOG", "CATALOG_FIELD", "FIELD_AVAILABILITY"):
        model = M.FieldAvailability
        if tables.has_table(model.__tablename__) and identifier.isascii() and identifier.isdecimal():
            row = db.get(model, int(identifier)) if len(identifier) <= 19 and int(identifier) < 2**63 else None
            if row is not None:
                return {
                    "region": row.region, "field_name": row.field_id, "source": "catalog",
                    "as_of": datetime.fromtimestamp(row.last_verified, timezone.utc), "verified": True,
                    "settings": {"instrument": row.instrument, "universe": row.universe, "delay": row.delay},
                    "field_health": {"attributed": True, "coverage": row.coverage, "access_denied": not row.available},
                }
    if kind in ("SIM_RESULT", "SIMULATION_RESULT", "CHECK_BUNDLE"):
        model = M.SimResult
        if tables.has_table(model.__tablename__) and identifier.isascii() and identifier.isdecimal() and len(identifier) <= 19:
            row = db.scalar(select(model).where(model.alpha_owner == account, model.id == identifier))
            if row is not None:
                saved = alpha_library.object_json(row.evidence_json)
                metrics = alpha_library.object_json(row.metrics_json)
                metrics.update({key: getattr(row, key) for key in ("sharpe", "fitness", "self_corr", "turnover", "delay")})
                return {
                    **saved, "account_id": account, "region": row.region, "alpha_id": row.alpha_id or None,
                    "observation_id": str(row.id), "expression": row.expression, "source": row.alpha_source or "simulation",
                    "as_of": datetime.fromtimestamp(row.created_at, timezone.utc), "verified": True,
                    "original_verdict": "PASS" if row.passed_gate else "FAIL", "metrics": metrics,
                    "settings": alpha_library.object_json(row.configuration_json),
                }
    return None


def _recent(items):
    return sorted(sorted(items, key=lambda item: item["id"]), key=lambda item: item["updated_at"], reverse=True)


def _future(value, now):
    value = _time(value)
    if value <= now:
        raise _invalid("Expiry must be in the future.")
    return value


def _core_key(value):
    value = _identifier(value, "core_expression_or_hash")
    if re.fullmatch(r"[0-9a-f]{64}", value):
        return value, None
    try:
        return ast.core_hash(value), _safe_text(value)
    except ast.FastExprSyntaxError:
        raise _invalid("The core expression could not be parsed.") from None


def _core_row(db, account, region, key):
    model = M.QualityDeadCore
    return db.scalar(_scope_query(model, account, region).where(model.core_hash == key))


def _core_preview(db, account, region, key):
    for run in db.scalars(_scope_query(M.QualityPreflightRun, account, region).order_by(
        M.QualityPreflightRun.created_at.desc(), M.QualityPreflightRun.id,
    )):
        for result in _project(run)["results_json"]["results"]:
            if result["core_hash"] == key:
                return _safe_text(result["expression"])
    raise _missing()


def _comparable(before, after, account, region, core):
    if not all(isinstance(item, dict) and item.get("verified", True) is True
               and all(_number(item.get(key)) for key in ("sharpe", "fitness"))
               and all(item.get(key, value) == value for key, value in (
                   ("account_id", account), ("region", region), ("core_hash", core),
               )) for item in (before, after)):
        return False
    return all(before.get(key) == after.get(key) for key in ("context", "settings", "metric_version"))


def _field_health(record, field_name, reason_code):
    if record.get("field_name") != field_name:
        raise _missing()
    evidence = record.get("field_health") or {}
    coverage = evidence.get("coverage")
    failures = evidence.get("repeated_failures")
    criteria = {"MISSING_DATA": evidence.get("missing_data") is True,
                "LOW_COVERAGE": _number(coverage) and 0 <= coverage <= 0.10,
                "INACCESSIBLE": evidence.get("access_denied") is True,
                "REPEATED_FIELD_FAILURE": type(failures) is int and failures >= 2}
    if evidence.get("attributed") is not True or evidence.get("transient") is True or not criteria[reason_code]:
        raise _invalid("Saved evidence does not verify the requested field health reason.")
    return sanitize_evidence(_tag({key: record.get(key) for key in (
        "reference", "field_name", "source", "as_of", "original_verdict", "region", "settings",
    )} | {"criteria_version": 1, "coverage": coverage, "repeated_failures": failures,
          "attributed": True, "reason_code": reason_code}))


_SETTINGS_DEFAULTS = {"test_period": "P0Y", "pasteurization": "ON", "unit_handling": "VERIFY",
                      "nan_handling": "OFF", "max_trade": "OFF", "visualization": False, "language": "FASTEXPR"}
_SETTINGS_REQUIRED = {"instrument", "region", "universe", "delay", "neutralization", "decay", "truncation"}
_SETTINGS_ALIASES = {"instrumentType": "instrument", "unitHandling": "unit_handling", "nanHandling": "nan_handling",
                     "maxTrade": "max_trade", "testPeriod": "test_period"}
_SETTINGS_METADATA = {"check_submission", "get_pnl", "get_stats"}
_SETTINGS_VERSIONS = {"engine_version", "simulation_version"}
_CORPUS_ORDER = ("ACTIVE", "STAGED", "CANDIDATE", "BATCH")
_AST_VERSIONS = {"grammar": ast.GRAMMAR_VERSION, "identifiers": ast.IDENTIFIER_EQUIVALENCE_VERSION,
                 "operators": ast.SIGNATURE_REGISTRY_VERSION}


def _settings(raw, region=None, *, strict=False):
    values, gaps = dict(_SETTINGS_DEFAULTS), set()
    if region is not None:
        values["region"] = region
    if raw.get("instrument", raw.get("instrumentType")) is None and strict:
        values["instrument"] = "EQUITY"
    supplied = {}
    for original, value in raw.items():
        key = _SETTINGS_ALIASES.get(original, original)
        if key in _SETTINGS_METADATA:
            if strict:
                raise _invalid(f"Unsupported simulation setting {original}.")
            continue
        valid = (type(value) is int and value >= 0 if key in ("decay", "delay") else
                 _number(value) if key == "truncation" else type(value) is bool if key == "visualization" else
                 isinstance(value, str) and bool(value.strip()))
        if key not in (_SETTINGS_REQUIRED | _SETTINGS_DEFAULTS.keys() | _SETTINGS_VERSIONS) or not valid:
            if strict:
                raise _invalid(f"Invalid simulation setting {original}.")
            gaps.add(key)
            values.pop(key, None)
            continue
        if key in supplied and supplied[key] != value:
            if strict:
                raise _invalid(f"Conflicting simulation setting {original}.")
            gaps.add(key)
        supplied[key] = value
        values[key] = value
    if "region" in values:
        try:
            values["region"] = _region(values["region"])
        except QualityGuardsError:
            if strict:
                raise
            gaps.add("region")
        if strict and values["region"] != region:
            raise _invalid("Candidate settings region must match the preflight region.")
    gaps.update(_SETTINGS_REQUIRED - values.keys())
    return {"settings": values, "complete": not gaps, "unresolved": sorted(gaps)}


def _ref(value):
    if not isinstance(value, dict) or value.keys() != {"kind", "id"}:
        raise _invalid("Expected a local evidence reference with kind and id.")
    return {"kind": _identifier(value["kind"], "reference kind").upper(),
            "id": _identifier(value["id"], "reference ID")}


def _candidates(rows, region):
    if not isinstance(rows, (list, tuple)) or not rows:
        raise _invalid("Preflight requires at least one candidate.")
    ids, candidates = set(), []
    for row in rows:
        required = {"candidate_id", "expression", "settings"}
        if (not isinstance(row, dict) or not required <= row.keys()
                or row.keys() - (required | {"planned_slot_id", "candidate_ref"})
                or not isinstance(row["expression"], str) or not isinstance(row["settings"], dict)):
            raise _invalid("Invalid preflight candidate.")
        candidate_id = _identifier(row["candidate_id"], "candidate_id")
        if candidate_id in ids:
            raise _invalid("Candidate IDs must be distinct within the batch.")
        ids.add(candidate_id)
        _settings(row["settings"], region, strict=True)
        candidate = dict(row)
        if row.get("candidate_ref") is not None:
            candidate["candidate_ref"] = _ref(row["candidate_ref"])
        if row.get("planned_slot_id") is not None:
            _identifier(row["planned_slot_id"], "planned_slot_id")
        candidates.append(candidate)
    return candidates


def _known_fields(db, region):
    # Preserve the built-in registry even when a local catalog has yet to be synchronized.
    fields = set(ast._BASE_FIELDS)
    model = M.FieldAvailability
    if inspect(db.connection()).has_table(model.__tablename__):
        fields.update(db.scalars(select(model.field_id).where(model.region == region, model.available.is_(True))))
    return fields


def _local_corpus(db, account):
    tables = set(inspect(db.connection()).get_table_names())
    observations = [row for row in alpha_library.native_observations(db, account, tables=tables) if row]
    if {M.ResearchCandidate.__tablename__, M.ResearchStudy.__tablename__, M.ResearchArm.__tablename__,
        M.AlphaObservation.__tablename__} <= tables:
        observations.extend(row for row in alpha_library.heuristic_observations(db, account) if row)
    by_alpha = {}
    for row in observations:
        if row["alpha_type"] != "REGULAR" or not row["expression"]:
            continue
        record = row["record"]
        record_id = record["reference"]
        if record["run_id"] and row["source"] in ("evolution", "super-adaptive"):
            record_id = f"{record['run_id']}:{record_id}"
        yield {"id": str(record_id or row["dossier_key"] or row["alpha_id"]),
               "kind": "CANDIDATE" if row["source"] == "heuristics" else "ACTIVE",
               "alpha_id": row["alpha_id"], "expression": row["expression"], "settings": row["settings"],
               "region": row["region"], "as_of": row["date"]}
        by_alpha.setdefault((row["alpha_id"], row["region"], row["delay"]), []).append(row)
    staging, classification = M.SubmissionStagingItem, M.SubmissionClassification
    if {staging.__tablename__, classification.__tablename__} <= tables:
        query = select(staging, classification).join(classification, (classification.id == staging.classification_id)
            & (classification.account_id == staging.account_id) & (classification.region == staging.region)).where(
                staging.account_id == account, staging.status.in_(("STAGED", "SUBMITTED")),
            )
        for item, saved in db.execute(query):
            local = by_alpha.get((item.alpha_id, item.region, item.delay), ())
            saved_expr = getattr(saved, "expression", None)
            if isinstance(saved_expr, str):
                matching = [row for row in local if row["expression"] == saved_expr]
                expr = saved_expr
            else:
                expr_hash = getattr(saved, "expression_hash", None)
                matched_local = [
                    row for row in local
                    if not expr_hash or sha256(row["expression"].encode("utf-8")).hexdigest() == expr_hash
                ] or list(local)
                exprs = {row["expression"] for row in matched_local if isinstance(row.get("expression"), str)}
                if len(exprs) != 1:
                    continue
                expr = next(iter(exprs))
                matching = [row for row in matched_local if row["expression"] == expr]
            settings_list = [row["settings"] for row in matching]
            settings = settings_list[0] if settings_list and all(value == settings_list[0] for value in settings_list) else {}
            yield {"id": item.id, "kind": "STAGED", "alpha_id": item.alpha_id,
                   "expression": expr, "region": item.region, "settings": settings, "as_of": item.updated_at}
    candidate = M.ResearchCandidate
    if candidate.__tablename__ in tables:
        for row in db.scalars(_scope_query(candidate, account).where(
                candidate.expression.is_not(None), candidate.simulation_use != "SHARED")):
            settings = alpha_library.object_json(row.settings)
            yield {"id": row.id, "kind": "CANDIDATE", "expression": row.expression, "settings": settings,
                   "region": settings.get("region"), "as_of": row.updated_at}


def _corpus(db, account, override):
    raw = _local_corpus(db, account) if override is None else override
    indexed = {}
    for row in raw:
        if not isinstance(row, dict) or any(row.get(key) not in (None, account) for key in (
            "account_id", "owner", "alpha_owner",
        )):
            continue
        kind = row.get("kind", row.get("corpus_kind", "CANDIDATE"))
        identifier = row.get("id", row.get("candidate_id"))
        if identifier is None or kind not in _CORPUS_ORDER[:-1] or not isinstance(row.get("expression"), str):
            continue
        settings = row.get("settings")
        region = row.get("region") or (settings or {}).get("region")
        context = _settings(settings if isinstance(settings, dict) else {})
        if row.get("verified") is False or row.get("settings_verified") is False or (
            region and context["settings"].get("region") not in (None, region.upper())
        ):
            context["complete"] = False
            context["unresolved"] = sorted({*context["unresolved"], "verification"})
        item = {"id": str(identifier), "kind": kind, "region": region or None, "expression": row["expression"],
                "alpha_id": row.get("alpha_id"), "settings_context": context, "as_of": row.get("as_of")}
        # Keep differing historical settings, but collapse multiple projections of the same comparator.
        key = (_CORPUS_ORDER.index(kind), str(identifier), _encode(context), row["expression"])
        previous = indexed.get(key)
        if previous is None or (not previous["alpha_id"] and item["alpha_id"]):
            indexed[key] = item
    return [indexed[key] for key in sorted(indexed)]


def _active_guards(db, account, region, now, generation):
    field, dead = M.QualityFieldBlacklist, M.QualityDeadCore
    fields = [_field_view(row, now, generation) for row in db.scalars(_scope_query(field, account, region).where(
        field.status == "ACTIVE", or_(field.scope == "PERSISTENT", field.session_generation == generation),
        or_(field.expires_at.is_(None), field.expires_at > now),
    ).order_by(field.id))]
    cores = [_core_view(row, now) for row in db.scalars(_scope_query(dead, account, region).where(
        dead.status == "ACTIVE", dead.expires_at > now,
    ).order_by(dead.id))]
    boundaries = [_time(row["expires_at"]) for row in (*fields, *cores) if row["expires_at"]]
    boundaries.extend(_time(row["override"]["expires_at"]) for row in fields if row["override"])
    return fields, cores, min(boundaries, default=None)


def _reason(code, message, *, evidence=None, offset=None, end_offset=None):
    return {"code": code, "message": message, "offset": offset, "end_offset": end_offset, "evidence": evidence or {}}


def _step(name, detail=None, *, reason=None):
    return {"step": name, "status": "NOT_EVALUATED" if reason else "EVALUATED", "reason": reason, "detail": detail}


def _parsed(expression, catalog, field_catalog_version):
    try:
        return ast.parse_fastexpr(expression, known_fields=catalog, field_catalog_version=field_catalog_version)
    except ast.FastExprSyntaxError:
        return None


def _comparator(item, parsed):
    return {**item, "exact": ast.canonical_expr_hash(parsed), "form": ast.canonical_form(parsed),
            "subtrees": ast.subtree_index(parsed)}


def _context_match(left, right):
    if not left["complete"] or not right["complete"]:
        return "UNKNOWN"
    return "SAME" if _encode(left["settings"]) == _encode(right["settings"]) else "DIFFERENT"


def _dedup(current, comparisons, threshold, coverage):
    exact, best = [], None
    left, left_size = current["subtrees"]
    for item in comparisons:
        context = _context_match(current["settings_context"], item["settings_context"])
        comparator = {"id": item["id"], "corpus_kind": item["kind"], "region": item["region"],
                      "context_match": context}
        if item["exact"] == current["exact"] and item["form"] == current["form"]:
            exact.append(comparator)
        right, size = item["subtrees"]
        shared = max((left[key] for key in left.keys() & right.keys()), default=0)
        score = shared / min(left_size, size)
        if best is None or score > best["score"]:
            best = {**comparator, "score": score}
    return {"exact_matches": exact, "highest_similarity": best, "score": best["score"] if best else None,
            "reason": None if best else "No parsed comparator in scope.",
            "high_similarity": best is not None and best["score"] >= threshold,
            "similarity_threshold": threshold, "coverage": coverage}


def _evaluate_preflight(candidates, corpus, catalog, policy, fields, cores):
    field_catalog_version = ast.field_catalog_fingerprint(catalog)
    prepared = [(item, _parsed(item["expression"], catalog, field_catalog_version)) for item in corpus]
    comparators = [_comparator(item, parsed) for item, parsed in prepared if parsed is not None]
    coverage = {"scope": "ACCOUNT", "scanned": len(corpus), "eligible": len(comparators),
                "unparsed": len(corpus) - len(comparators), "versions": {**_AST_VERSIONS,
                    "field_catalog": _hash("field-catalog", sorted(catalog)), "settings": 1, "field_health": 1}}
    results, findings, batch = [], [], []
    core_map = {item["core_hash"]: item for item in cores}
    for candidate in candidates:
        candidate_id, expression = candidate["candidate_id"], candidate["expression"]
        context = _settings(candidate["settings"], policy["region"], strict=True)
        reference = candidate.get("candidate_ref")
        own_kind = _choice(reference["kind"], _CORPUS_ORDER[:-1], "candidate reference kind") if reference else None
        own = [item for item in corpus if (item["kind"] == own_kind and item["id"] == reference["id"])] if reference else []
        if reference and (not own or not any(item["region"] == policy["region"] for item in own)):
            raise _missing()
        own_alpha = next((item["alpha_id"] for item in own if item["alpha_id"]), None)
        parsed = _parsed(expression, catalog, field_catalog_version)
        guard = expr_guard.evaluate_expression_guard(parsed if parsed is not None else expression,
                                                     strict_self_ratio=policy["strict_self_ratio"])
        reasons, warnings, guard_findings = [], [], []
        for finding in guard.findings:
            item = _reason(finding.code, finding.reason, offset=finding.span_start, end_offset=finding.span_end)
            (warnings if finding.severity == "WARN" else reasons).append(item)
            event = {**item, "severity": finding.severity}
            findings.append((candidate_id, own_alpha, event))
            guard_findings.append(event)
        gaps = [asdict(gap) for gap in guard.coverage_gaps]
        steps = [_step("EXPRESSION_GUARD", {"verdict": guard.verdict, "findings": guard_findings,
                       "coverage_gaps": gaps, "not_evaluated": list(guard.not_evaluated), "policy": policy})]
        exact = core = quarantine = None
        if parsed is None:
            steps.extend(_step(name, reason="FastExpr could not be parsed.")
                         for name in ("FIELD_BLACKLIST", "DEAD_CORE", "AST_DEDUP"))
        else:
            matched = [item for item in fields if item["field_name"] in guard.datafields]
            blocked = [item for item in matched if item["effective_blocked"]]
            steps.append(_step("FIELD_BLACKLIST", {"datafields": sorted(guard.datafields), "matched_entries": blocked,
                "active_overrides": [item["override"] for item in matched if item["override"] and item["override"]["effective"]],
                "unresolved_fields": [gap for gap in gaps if gap["kind"] == "field"]}))
            for item in blocked:
                reasons.append(_reason("FIELD_BLACKLIST", "A referenced field is blocked.", evidence=item))
            core = ast.core_hash(parsed)
            quarantine = core_map.get(core)
            steps.append(_step("DEAD_CORE", {"core_hash": core, "entry": quarantine}))
            current = _comparator({"id": candidate_id, "kind": "BATCH", "region": policy["region"],
                                   "settings_context": context}, parsed)
            exact = current["exact"]
            own_keys = {(item["kind"], item["id"]) for item in own}
            included = [item for item in comparators if item["id"] != candidate_id and
                        (item["kind"], item["id"]) not in own_keys and not (own_alpha and item["alpha_id"] == own_alpha)]
            considered = [*included, *sorted(batch, key=lambda item: item["id"])]
            own_count = sum(item["id"] == candidate_id or (item["kind"], item["id"]) in own_keys
                            or bool(own_alpha and item["alpha_id"] == own_alpha) for item in corpus)
            scanned = len(corpus) - own_count + len(batch)
            dedup = _dedup(current, considered, policy["dedup_similarity_threshold"], {**coverage,
                "scanned": scanned, "eligible": len(considered), "unparsed": scanned - len(considered)})
            steps.append(_step("AST_DEDUP", dedup))
            for match in dedup["exact_matches"]:
                if match["context_match"] == "SAME":
                    reasons.append(_reason("EXACT_DUPLICATE", "Trùng ngữ nghĩa chính xác", evidence=match))
            if dedup["high_similarity"]:
                warnings.append(_reason("STRUCTURAL_SIMILARITY", "Structural similarity meets the advisory threshold.",
                                        evidence=dedup["highest_similarity"]))
        rejected = bool(reasons)
        if quarantine:
            reasons.append(_reason("DEAD_CORE", "The core is in active quarantine.", evidence=quarantine))
        status = "REJECT" if rejected else "QUARANTINED" if quarantine else "WARN" if warnings else "PASS"
        if status in ("PASS", "WARN"):
            batch.append(current)
        results.append({"candidate_id": candidate_id, "expression": expression, "planned_slot_id": candidate.get("planned_slot_id"),
                        "status": status, "canonical_expr_hash": exact, "core_hash": core, "settings_context": context,
                        "reasons": reasons, "warnings": warnings, "steps": steps})
    counts = Counter(item["status"] for item in results)
    blocked = {item["planned_slot_id"] for item in results if item["status"] in ("REJECT", "QUARANTINED")}
    eligible = {item["planned_slot_id"] for item in results if item["status"] in ("PASS", "WARN")}
    saved = sorted(blocked - eligible - {None})
    return {"policy": policy, "coverage": coverage, "counts": {key: counts[key] for key in _VERDICTS},
            "sim_slots_saved": len(saved), "saved_slot_ids": saved, "brain_calls": 0, "results": results}, findings


def _preflight_view(row):
    return {"id": row.id, "region": row.region, "created_at": _iso(row.created_at), "input_hash": row.input_hash,
            **_project(row)["results_json"]}
