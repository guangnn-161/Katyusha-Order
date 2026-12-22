"""Scoped Spec 026 audit history, immutable corrections, and frozen exports."""

from __future__ import annotations

import base64
import csv
import hmac
import io
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode
from uuid import UUID, uuid4

from sqlalchemy import and_, case, func, inspect, or_, select, union

from app.db import models as M
from app.heuristics import dossier
from app.quality_guards.service import _public_evidence, _safe_text
from app.submission_hub.history import _csv_cell, _encode_bytes, _encode_token
from app.submission_hub.service import canonical_json_bytes, canonical_sha256, parse_strict_json


_EVENT = M.RescueTunerAuditEvent
_EVENT_TYPES = frozenset({
    "POLICY_CHANGED", "CLINIC_SCAN", "COMBO_PLAN", "SETTINGS_PREVIEW", "ROBUSTNESS_PREVIEW",
    "SETTINGS_CREATED", "ROBUSTNESS_CREATED", "CONFIRMED", "STEP_STARTED", "INTERRUPTED", "RESUMED",
    "RETRY_ADMITTED", "CLOSED", "ATTEMPT_RESERVED", "ATTEMPT_SENT", "ATTEMPT_RESULT", "HANDOFF_RECORDED", "CORRECTION",
})
_STATUSES = frozenset({
    "OK", "COMPLETE", "INCOMPLETE", "DRAFT", "CONFIRMED", "RUNNING", "PAUSED", "NEEDS_RECONCILE",
    "SEALED", "CANCELLED", "RESERVED", "SENT", "COMPLETED", "FAILED", "ELIGIBLE", "NEEDS_SIMULATION",
})
_COLUMNS = (
    "id", "occurred_at", "region", "alpha_id", "actor_id", "source", "event_type", "status", "reason", "evidence",
    "clinic_scan_id", "combo_plan_id", "study_id", "audit_id", "operation_id", "attempt_id", "preflight_run_id",
    "corrected_event_id", "dossier_url", "staging_url", "preflight_url", "link_reasons",
)
_MODEL_COLUMNS = tuple(column for column in _COLUMNS if column not in {
    "occurred_at", "evidence", "dossier_url", "preflight_url", "staging_url", "link_reasons",
})
_TOKEN_NAMESPACE = "rescue_tuner_history"
_TOKEN_VERSION = 1
_TOKEN_TTL = timedelta(hours=24)


class HistoryError(ValueError):
    def __init__(self, code, message, status_code=400, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}


def _invalid(message):
    return HistoryError("INVALID_INPUT", message)


def _missing():
    return HistoryError("NOT_FOUND", "The requested record was not found in this scope.", 404)


def _region(region):
    if not isinstance(region, str) or not re.fullmatch(r"[A-Za-z]{3}", region):
        raise _invalid("Expected a three-letter region.")
    return region.upper()


def _uuid(value):
    try:
        return str(value if isinstance(value, UUID) else UUID(value))
    except (AttributeError, TypeError, ValueError):
        raise _invalid("Expected a UUID.") from None


def _time(value):
    try:
        if isinstance(value, str):
            if "T" not in value:
                raise ValueError
            value = datetime.fromisoformat(value)
            if value.utcoffset() is None:
                raise ValueError
        if isinstance(value, datetime):
            return value.astimezone(timezone.utc).replace(tzinfo=None) if value.utcoffset() is not None else value
    except (ValueError, OverflowError):
        pass
    raise _invalid("Expected an ISO 8601 timestamp with a UTC offset.")


def _iso(value):
    return _time(value).isoformat(timespec="microseconds") + "Z"


def _filters(filters):
    aliases = {"from_ts": "from", "to_ts": "to"}
    if filters is None:
        return {}
    if not isinstance(filters, dict) or filters.keys() - {"event_type", "status", "from", "to", *aliases}:
        raise _invalid("Invalid history filters.")
    result = {}
    for key, value in filters.items():
        key = aliases.get(key, key)
        if key in result:
            raise _invalid("Duplicate history timestamp filter.")
        if value is not None:
            if key in {"from", "to"}:
                value = _iso(value)
            elif not isinstance(value, str) or value not in (_EVENT_TYPES if key == "event_type" else _STATUSES):
                raise _invalid(f"Invalid history {key}.")
        result[key] = value
    if result.get("from") and result.get("to") and result["from"] > result["to"]:
        raise _invalid("Invalid history date range.")
    return {key: value for key, value in result.items() if value is not None}


def _scope(model, account_id, region):
    return model.account_id == account_id, model.region == region


def _query(account_id, region, filters, cutoff):
    query = select(_EVENT).where(*_scope(_EVENT, account_id, region), _EVENT.ingest_seq <= cutoff)
    for key in ("event_type", "status"):
        if key in filters:
            query = query.where(getattr(_EVENT, key) == filters[key])
    if "from" in filters:
        query = query.where(_EVENT.occurred_at >= _time(filters["from"]))
    if "to" in filters:
        query = query.where(_EVENT.occurred_at < _time(filters["to"]))
    return query.order_by(_EVENT.occurred_at.desc(), _EVENT.id.asc())


def _binding(account_id, region, filters):
    return canonical_sha256((_TOKEN_NAMESPACE, _TOKEN_VERSION, "filters", account_id, region, filters))


def _decode(token, key, binding, purpose, now):
    fields = {"namespace", "version", "binding", "cutoff", "expires_at", "purpose"}
    if purpose == "cursor":
        fields |= {"occurred_at", "id"}
    try:
        if not isinstance(token, str) or not 1 <= len(token) <= 2048:
            raise ValueError
        decoded = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
        body, mac = decoded[:-32], decoded[-32:]
        if not hmac.compare_digest(mac, hmac.digest(key, body, "sha256")) or _encode_bytes(decoded) != token:
            raise ValueError
        state = parse_strict_json(body)
        if (not isinstance(state, dict) or state.keys() != fields or state["namespace"] != _TOKEN_NAMESPACE
                or type(state["version"]) is not int or state["version"] != _TOKEN_VERSION
                or state["purpose"] != purpose or state["binding"] != binding
                or type(state["cutoff"]) is not int or not 0 <= state["cutoff"] <= 2**63 - 1
                or state["expires_at"] != _iso(state["expires_at"]) or now >= _time(state["expires_at"])
                or canonical_json_bytes(state) != body):
            raise ValueError
        if purpose == "cursor" and (state["id"] != _uuid(state["id"]) or state["occurred_at"] != _iso(state["occurred_at"])):
            raise ValueError
        return state
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise _invalid("Invalid, expired, or out-of-scope history token.") from None


def _verified_alpha_ids(db, account_id, region, alpha_ids, tables):
    ids = sorted({value for value in alpha_ids if dossier._alpha_id(value) is not None})
    if not ids:
        return set()
    binding, candidate, sim, trial, run = M.AlphaObservation, M.ResearchCandidate, M.SimResult, M.SearchTrial, M.SearchRun
    queries = []
    if tables.has_table(binding.__tablename__):
        saved = case((func.json_valid(binding.evidence), binding.evidence), else_="{}")
        region_checks = [func.json_extract(saved, "$.library_row.settings.region") == region]
        query = dossier._bindings(account_id).with_only_columns(binding.alpha_id.label("alpha_id"))
        if tables.has_table(candidate.__tablename__):
            query = query.outerjoin(candidate, and_(candidate.account_id == binding.account_id,
                                                   candidate.dossier_key == binding.dossier_key))
            settings = case((func.json_valid(candidate.settings), candidate.settings), else_="{}")
            region_checks.append(func.json_extract(settings, "$.region") == region)
        queries.append(query.where(or_(*region_checks)))
    if tables.has_table(sim.__tablename__):
        queries.append(select(sim.alpha_id.label("alpha_id")).where(sim.alpha_owner == account_id, sim.region == region))
    if tables.has_table(trial.__tablename__) and tables.has_table(run.__tablename__):
        data = case((func.json_valid(trial.data_json), trial.data_json), else_="{}")
        queries.append(select(func.json_extract(data, "$.alpha_id").label("alpha_id")).join(
            run, and_(run.run_id == trial.run_id, run.owner == trial.owner),
        ).where(trial.owner == account_id, run.kind.in_(("evolution", "super-adaptive")),
                func.json_extract(data, "$.settings.region") == region))
    if not queries:
        return set()
    sources = (queries[0] if len(queries) == 1 else union(*queries)).subquery()
    return {value for start in range(0, len(ids), 500) for value in db.scalars(
        select(sources.c.alpha_id).where(sources.c.alpha_id.in_(ids[start:start + 500])),
    )}


def _target_exists(db, tables, model, account_id, region, target_id, alpha_id=None):
    try:
        if target_id != _uuid(target_id):
            return False
    except HistoryError:
        return False
    if not tables.has_table(model.__tablename__):
        return False
    query = select(model.id).where(*_scope(model, account_id, region), model.id == target_id)
    if model is M.SubmissionStagingItem:
        if dossier._alpha_id(alpha_id) is None:
            return False
        query = query.where(model.alpha_id == alpha_id, model.status != "REMOVED")
    return db.scalar(query) is not None


def record_link_eligibility(db, account_id, region, *, alpha_id=None, staging_item_id=None, preflight_run_id=None):
    """Verify the event's exact link targets in the transaction that records it.

    Store the returned object under evidence_json.link_eligibility. Projection
    rechecks recorded targets, and a later grant requires a new audit event.
    """
    region = _region(region)
    tables = inspect(db.connection())
    return dict(alpha_id=alpha_id, dossier_verified=alpha_id in _verified_alpha_ids(db, account_id, region, (alpha_id,), tables),
                staging_item_id=staging_item_id, staging_verified=_target_exists(
                    db, tables, M.SubmissionStagingItem, account_id, region, staging_item_id, alpha_id),
                preflight_run_id=preflight_run_id, preflight_verified=_target_exists(
                    db, tables, M.QualityPreflightRun, account_id, region, preflight_run_id))


def _project_links(db, account_id, region, tables, verified, targets, links, alpha_id, preflight_run_id):
    reasons = {}
    dossier_url = None
    if alpha_id is None:
        reasons["dossier"] = "ALPHA_ID_MISSING"
    elif links.get("dossier_verified") is not True or links.get("alpha_id") != alpha_id:
        reasons["dossier"] = "ALPHA_NOT_VERIFIED_AT_RECORDING"
    elif alpha_id not in verified:
        reasons["dossier"] = "ALPHA_UNAUTHORIZED_OR_UNVERIFIED"
    else:
        dossier_url = "/results?" + urlencode({"source": "all", "alpha": alpha_id})
    urls = {}
    staging_id = links.get("staging_item_id")
    for kind, model, target, recorded_id, route in (
        ("staging", M.SubmissionStagingItem, staging_id, staging_id, "/api/submission-hub/staging/"),
        ("preflight", M.QualityPreflightRun, preflight_run_id, links.get("preflight_run_id"),
         "/api/quality-guards/preflight/"),
    ):
        urls[f"{kind}_url"] = None
        if not isinstance(target, str) or not target:
            reasons[kind] = "TARGET_MISSING"
        elif links.get(f"{kind}_verified") is not True or target != recorded_id:
            reasons[kind] = "TARGET_NOT_VERIFIED_AT_RECORDING"
        else:
            target_alpha = alpha_id if kind == "staging" else None
            key = model, target, target_alpha
            if key not in targets:
                targets[key] = _target_exists(db, tables, model, account_id, region, target, target_alpha)
            if targets[key]:
                urls[f"{kind}_url"] = route + quote(target, safe="")
            else:
                reasons[kind] = "TARGET_UNAUTHORIZED_OR_UNVERIFIED"
    return dict(dossier_url=dossier_url, **urls, link_reasons=reasons)


def project_links(db, account_id, region, links):
    tables = inspect(db.connection())
    alpha_id = links.get("alpha_id")
    verified = _verified_alpha_ids(db, account_id, region, [alpha_id] if alpha_id else (), tables)
    return _project_links(db, account_id, region, tables, verified, {}, links, alpha_id, links.get("preflight_run_id"))


def project_event(db, account_id, region, row):
    return _views(db, account_id, region, [row])[0]


def _views(db, account_id, region, rows):
    entries = []
    for row in rows:
        saved = parse_strict_json(row.evidence_json)
        eligibility = saved.get("link_eligibility")
        entries.append((row, saved, eligibility if isinstance(eligibility, dict) else {}))
    tables = inspect(db.connection())
    verified = _verified_alpha_ids(db, account_id, region, (
        row.alpha_id for row, _, links in entries if links.get("dossier_verified") is True and links.get("alpha_id") == row.alpha_id
    ), tables)
    targets = {}
    views = []
    for row, saved, links in entries:
        preflight_id = links.get("preflight_run_id") if row.event_type == "CORRECTION" else row.preflight_run_id
        views.append(dict(
            **{column: getattr(row, column) for column in _MODEL_COLUMNS},
            occurred_at=_iso(row.occurred_at), evidence=_public_evidence({
                key: value for key, value in saved.items() if key not in {"link_eligibility", "manifest"}
            }), **_project_links(db, account_id, region, tables, verified, targets, links, row.alpha_id, preflight_id),
        ))
    return views


def _event(db, account_id, region, event_id):
    row = db.scalar(select(_EVENT).where(*_scope(_EVENT, account_id, region), _EVENT.id == event_id))
    if row is None:
        raise _missing()
    return row


def list_history(service, account_id, region, filters=None, limit=50, cursor=None, watermark=None):
    """Read through the service's verified-scope snapshot context."""
    if type(limit) is not int or not 1 <= limit <= 200:
        raise _invalid("History limit must be in 1..200.")
    region, filters = _region(region), _filters(filters)
    binding, key = _binding(account_id, region, filters), service._cursor_key
    with service._read(account_id, region) as db:
        now = _time(service._now())
        state = _decode(watermark, key, binding, "watermark", now) if watermark is not None else None
        bookmark = _decode(cursor, key, binding, "cursor", now) if cursor is not None else None
        if bookmark is not None:
            if state is not None and any(state[field] != bookmark[field] for field in ("cutoff", "expires_at")):
                raise _invalid("The cursor and watermark belong to different views.")
            state = {field: value for field, value in bookmark.items() if field not in {"occurred_at", "id"}}
        if state is None:
            cutoff = db.scalar(select(func.max(_EVENT.ingest_seq)).where(*_scope(_EVENT, account_id, region))) or 0
            state = dict(namespace=_TOKEN_NAMESPACE, version=_TOKEN_VERSION, binding=binding, cutoff=cutoff,
                         expires_at=_iso(now + _TOKEN_TTL))
        query = _query(account_id, region, filters, state["cutoff"])
        if bookmark is not None:
            last_time = _time(bookmark["occurred_at"])
            query = query.where(or_(_EVENT.occurred_at < last_time,
                                   and_(_EVENT.occurred_at == last_time, _EVENT.id > bookmark["id"])))
        rows = list(db.scalars(query.limit(limit + 1)))
        page = rows[:limit]
        next_cursor = None
        if len(rows) > limit:
            last = page[-1]
            next_cursor = _encode_token({**state, "purpose": "cursor", "occurred_at": _iso(last.occurred_at), "id": last.id}, key)
        return dict(items=_views(db, account_id, region, page), next_cursor=next_cursor,
                    watermark=_encode_token({**state, "purpose": "watermark"}, key))


def get_history_event(service, account_id, region, event_id):
    region, event_id = _region(region), _uuid(event_id)
    with service._read(account_id, region) as db:
        return _views(db, account_id, region, [_event(db, account_id, region, event_id)])[0]


def create_audit_correction(service, account_id, region, event_id, *, request_id, expected_revision, reason,
                            actor_id, evidence_ref=None, source="UI", include_replay=False):
    """Append a correction and its replay receipt under the service writer lock."""
    region, event_id, request_id = _region(region), _uuid(event_id), _uuid(request_id)
    if not isinstance(reason, str) or not reason.strip() or source not in ("UI", "SERVICE", "EXECUTOR"):
        raise _invalid("A correction requires a reason and valid source.")
    if type(expected_revision) is not int or expected_revision < 0:
        raise _invalid("Invalid expected revision.")
    if evidence_ref is not None and not isinstance(evidence_ref, dict):
        raise _invalid("Invalid correction evidence reference.")
    try:
        request_hash = canonical_sha256(("rescue-tuner-command", 1, "CORRECTION", event_id, account_id, region,
                                         expected_revision, reason, evidence_ref, source))
    except (TypeError, ValueError, RecursionError):
        raise _invalid("Invalid correction evidence reference.") from None
    with service._write(account_id, region, actor_id) as db:
        receipt = db.scalar(select(_EVENT).where(*_scope(_EVENT, account_id, region), _EVENT.request_id == request_id))
        if receipt is not None:
            if not hmac.compare_digest(receipt.request_hash, request_hash):
                raise HistoryError("HASH_MISMATCH", "The request ID already belongs to different intent.", 409)
            response = parse_strict_json(receipt.response_json)
            return (response, True) if include_replay else response
        original = _event(db, account_id, region, event_id)
        if expected_revision != 1:
            raise HistoryError("REVISION_CONFLICT", "Audit events have revision 1.", 409, {"current_revision": 1})
        evidence = {}
        alpha_id = original.alpha_id
        staging_item_id = preflight_run_id = None
        if evidence_ref is not None:
            record = service._resolve(db, account_id, region, evidence_ref, alpha_id=alpha_id)
            if (not isinstance(record, dict) or record.get("verified") is not True or record.get("region") != region
                    or any(record.get(key) not in (None, account_id) for key in ("account_id", "owner", "alpha_owner"))
                    or (alpha_id is not None and record.get("alpha_id") != alpha_id)):
                raise _missing()
            evidence = _public_evidence({key: record[key] for key in ("reference", "source", "as_of", "region", "alpha_id")
                                         if key in record})
            alpha_id = alpha_id or record.get("alpha_id")
            staging_item_id, preflight_run_id = record.get("staging_item_id"), record.get("preflight_run_id")
        evidence["link_eligibility"] = record_link_eligibility(
            db, account_id, region, alpha_id=alpha_id, staging_item_id=staging_item_id, preflight_run_id=preflight_run_id,
        )
        row = _EVENT(id=str(uuid4()), account_id=account_id, region=region, occurred_at=_time(service._now()),
                     actor_id=actor_id, source=source, event_type="CORRECTION", status="OK", reason=_safe_text(reason),
                     alpha_id=alpha_id, corrected_event_id=original.id, evidence_json=canonical_json_bytes(evidence).decode())
        response = _views(db, account_id, region, [row])[0]
        row.request_id, row.request_hash = request_id, request_hash
        row.response_status, row.response_json = 201, canonical_json_bytes(response).decode()
        db.add(row)
        return (response, False) if include_replay else response


def export_history(service, account_id, region, *, format, filters=None, watermark):
    if format not in ("csv", "json"):
        raise _invalid("Invalid history export format.")
    region, filters = _region(region), _filters(filters)
    binding = _binding(account_id, region, filters)
    with service._read(account_id, region) as db:
        state = _decode(watermark, service._cursor_key, binding, "watermark", _time(service._now()))
        items = _views(db, account_id, region, db.scalars(_query(account_id, region, filters, state["cutoff"])))
    if format == "json":
        content, media_type = canonical_json_bytes({"items": items}), "application/json"
    else:
        stream = io.StringIO(newline="")
        writer = csv.writer(stream, lineterminator="\r\n")
        writer.writerow(_COLUMNS)
        writer.writerows([_csv_cell(item[column]) for column in _COLUMNS] for item in items)
        content, media_type = stream.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8"
    filename = f"rescue-tuner-history.{format}"
    return dict(content_bytes=content, media_type=media_type, filename=filename,
                headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})
