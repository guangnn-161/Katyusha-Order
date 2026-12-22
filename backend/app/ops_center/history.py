"""Scoped Spec 027 append-only history, signed keysets and frozen exports."""

from __future__ import annotations

import base64
import csv
import hmac
import io
import re
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import urlencode
from uuid import uuid4

from sqlalchemy import func, inspect, select

from app.db import models as M
from app.heuristics import dossier
from app.osmosis import service as osmosis
from app.quality_guards.service import _public_evidence, _safe_text
from app.rescue_tuner.history import HistoryError, _invalid, _iso, _missing, _time, _uuid, _verified_alpha_ids
from app.submission_hub.history import _csv_cell, _encode_bytes, _encode_token
from app.submission_hub.service import canonical_json_bytes, canonical_sha256, parse_strict_json

_EVENT = M.OpsCenterAuditEvent
_EVENT_TYPES = frozenset({
    "POLICY_CHANGED", "JOB_TRANSITION", "CORRELATION_REQUESTED", "CORRELATION_STATE", "CORRELATION_THROTTLE",
    "OVERFIT_EVALUATED", "DISTILLED", "PLAYBOOK_PUBLISHED", "COST_ROI_RECORDED", "OSMOSIS_ORDER_PREVIEW",
    "SPC_PREVIEW", "MCP_CALL", "COMMAND_CALL", "CORRECTION",
})
_STATUSES = frozenset({
    "OK", "QUEUED", "RESERVED", "POSTING", "RECEIPT_KNOWN", "RECONCILE_REQUIRED", "POLLING", "EVIDENCE_PENDING",
    "COMPLETED", "FAILED", "CANCELLED", "PROCESSING", "WAITING", "HOLD", "CLEARED", "COMPLETE", "INCOMPLETE",
    "VALID", "INVALID", "DENIED", "ERROR", "REPLAY", "CONFLICT",
})
_COLUMNS = (
    "id", "ingest_seq", "occurred_at", "region", "actor_id", "channel", "event_type", "status", "reason",
    "alpha_id", "job_id", "queue_id", "overfit_id", "knowledge_id", "spc_id", "corrected_event_id", "tool_name",
    "latency_ms", "evidence", "dossier_url", "osmosis_url", "osmosis_scope_key", "link_reasons",
)
_MODEL_COLUMNS = _COLUMNS[:2] + _COLUMNS[3:18]
_TOKEN_NAMESPACE = "ops_center_history"
_TOKEN_VERSION = 1
_TOKEN_TTL = timedelta(hours=24)
_ACCOUNT_SCOPE = "@ACCOUNT"


def _region(region):
    if region == _ACCOUNT_SCOPE:
        return region
    if not isinstance(region, str) or not re.fullmatch(r"[A-Za-z0-9_]+", region):
        raise _invalid("Invalid history region.")
    return region.upper()


def _filters(filters):
    if filters is None:
        return {}
    aliases = {"from_ts": "from", "to_ts": "to"}
    if not isinstance(filters, dict) or filters.keys() - {"event_type", "status", "from", "to", *aliases}:
        raise _invalid("Invalid history filters.")
    result = {}
    for key, value in filters.items():
        key = aliases.get(key, key)
        if key in result:
            raise _invalid("Duplicate history timestamp filter.")
        if value is not None:
            if key in {"from", "to"}:
                if isinstance(value, datetime) and value.utcoffset() is None:
                    raise _invalid("History filters require a UTC offset.")
                value = _iso(value)
            elif not isinstance(value, str) or value not in (_EVENT_TYPES if key == "event_type" else _STATUSES):
                raise _invalid(f"Invalid history {key}.")
        result[key] = value
    if result.get("from") and result.get("to") and result["from"] > result["to"]:
        raise _invalid("Invalid history date range.")
    return {key: value for key, value in result.items() if value is not None}


def _scope(account, region):
    return _EVENT.account_id == account, _EVENT.region == region


def _query(account, region, filters, cutoff):
    query = select(_EVENT).where(*_scope(account, region), _EVENT.ingest_seq <= cutoff)
    for key in ("event_type", "status"):
        if key in filters:
            query = query.where(getattr(_EVENT, key) == filters[key])
    if "from" in filters:
        query = query.where(_EVENT.occurred_at >= _time(filters["from"]))
    if "to" in filters:
        query = query.where(_EVENT.occurred_at < _time(filters["to"]))
    return query.order_by(_EVENT.ingest_seq.desc())


def _binding(account, region, filters):
    return canonical_sha256((_TOKEN_NAMESPACE, _TOKEN_VERSION, "filters", account, region, filters))


def _decode(token, key, binding, purpose, now):
    fields = {"namespace", "version", "binding", "cutoff", "expires_at", "purpose"}
    if purpose == "cursor":
        fields.add("last_seq")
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
        if purpose == "cursor" and (type(state["last_seq"]) is not int or not 1 <= state["last_seq"] <= state["cutoff"]):
            raise ValueError
        return state
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise _invalid("Invalid, expired, or out-of-scope history token.") from None


def _ensure_read_snapshot(db):
    # SQLite legacy transaction control doesn't begin on SELECT.
    conn = db.connection()
    if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN")


def _verified_osmosis(db, tables, account, region, scope_key, reference):
    if region == _ACCOUNT_SCOPE or not isinstance(reference, str) or not reference:
        return False
    try:
        canonical = osmosis._scope_key(scope_key)
    except (ValueError, TypeError, osmosis.OsmosisServiceError):
        return False
    if canonical != scope_key or canonical.split("/")[0] != region:
        return False
    # Resolve against 023's local plan/job scope in the same transaction.
    for model in (M.OsmosisPlan, M.OsmosisApplyJob):
        if tables.has_table(model.__tablename__) and db.scalar(select(model.id).where(
                model.account_id == account, model.scope_key == canonical, model.id == reference)) is not None:
            return True
    return False


def record_link_eligibility(db, account, region, *, alpha_id=None, osmosis_scope_key=None, osmosis_plan_ref=None):
    """Verify exact source subjects before recording an audit event."""
    region = _region(region)
    tables = inspect(db.connection())
    verified = (region != _ACCOUNT_SCOPE and dossier._alpha_id(alpha_id) is not None
                and alpha_id in _verified_alpha_ids(db, account, region, (alpha_id,), tables))
    return dict(alpha_id=alpha_id, dossier_verified=verified, osmosis_scope_key=osmosis_scope_key,
                osmosis_plan_ref=osmosis_plan_ref, osmosis_verified=_verified_osmosis(
                    db, tables, account, region, osmosis_scope_key, osmosis_plan_ref,
                ))


def _links(db, tables, account, region, alpha_id, scope_key, plan_ref, eligibility, alphas, osmosis_targets):
    dossier_url = osmosis_url = visible_scope = None
    reasons = {}
    if not alpha_id:
        reasons["dossier"] = "ALPHA_ID_MISSING"
    elif eligibility.get("dossier_verified") is not True or eligibility.get("alpha_id") != alpha_id:
        reasons["dossier"] = "ALPHA_NOT_VERIFIED_AT_RECORDING"
    elif alpha_id not in alphas:
        reasons["dossier"] = "ALPHA_UNAUTHORIZED_OR_UNVERIFIED"
    else:
        dossier_url = "/results?" + urlencode({"source": "all", "alpha": alpha_id})
    if not scope_key or not plan_ref:
        reasons["osmosis"] = "TARGET_MISSING"
    elif (eligibility.get("osmosis_verified") is not True or eligibility.get("osmosis_scope_key") != scope_key
          or eligibility.get("osmosis_plan_ref") != plan_ref):
        reasons["osmosis"] = "TARGET_NOT_VERIFIED_AT_RECORDING"
    else:
        key = scope_key, plan_ref
        if key not in osmosis_targets:
            osmosis_targets[key] = _verified_osmosis(db, tables, account, region, scope_key, plan_ref)
        if osmosis_targets[key]:
            osmosis_url, visible_scope = "/osmosis", scope_key
        else:
            reasons["osmosis"] = "TARGET_UNAUTHORIZED_OR_UNVERIFIED"
    return dict(dossier_url=dossier_url, osmosis_url=osmosis_url, osmosis_scope_key=visible_scope, link_reasons=reasons)


def _views(db, account, region, rows):
    entries = []
    for row in rows:
        if row.account_id != account or row.region != region:
            raise _missing()
        saved = parse_strict_json(row.evidence_json)
        eligibility = saved.pop("link_eligibility", None)
        entries.append((row, saved, eligibility if isinstance(eligibility, dict) else {}))
    tables = inspect(db.connection())
    verified = _verified_alpha_ids(db, account, region, (
        row.alpha_id for row, _, eligibility in entries
        if region != _ACCOUNT_SCOPE and eligibility.get("dossier_verified") is True
        and eligibility.get("alpha_id") == row.alpha_id
    ), tables)
    targets = {}
    views = []
    for row, saved, eligibility in entries:
        fields = {column: getattr(row, column) for column in _MODEL_COLUMNS}
        fields.update(occurred_at=_iso(row.occurred_at), region=None if region == _ACCOUNT_SCOPE else region,
                      reason=_safe_text(row.reason), evidence=_public_evidence(saved))
        fields.update(_links(db, tables, account, region, row.alpha_id, row.osmosis_scope_key,
                             row.osmosis_plan_ref, eligibility, verified, targets))
        views.append(fields)
    return views


def project_event(db, account, region, row):
    return _views(db, account, _region(region), [row])[0]


def _event(db, account, region, event_id):
    row = db.scalar(select(_EVENT).where(*_scope(account, region), _EVENT.id == event_id))
    if row is None:
        raise _missing()
    return row


def list_history(service, account, region, filters=None, limit=50, cursor=None, watermark=None):
    """Use the service's verified read context for the cutoff, rows and link evidence."""
    if type(limit) is not int or not 1 <= limit <= 200:
        raise _invalid("History limit must be in 1..200.")
    region, filters = _region(region), _filters(filters)
    with service._read(account, region) as db:
        _ensure_read_snapshot(db)
        binding, key, now = _binding(account, region, filters), service._cursor_key, _time(service._now())
        state = _decode(watermark, key, binding, "watermark", now) if watermark is not None else None
        bookmark = _decode(cursor, key, binding, "cursor", now) if cursor is not None else None
        if bookmark is not None:
            if state is not None and any(state[field] != bookmark[field] for field in ("cutoff", "expires_at")):
                raise _invalid("The cursor and watermark belong to different views.")
            state = {field: value for field, value in bookmark.items() if field != "last_seq"}
        if state is None:
            cutoff = db.scalar(select(func.max(_EVENT.ingest_seq)).where(*_scope(account, region))) or 0
            state = dict(namespace=_TOKEN_NAMESPACE, version=_TOKEN_VERSION, binding=binding, cutoff=cutoff,
                         expires_at=_iso(now + _TOKEN_TTL))
        query = _query(account, region, filters, state["cutoff"])
        if bookmark is not None:
            query = query.where(_EVENT.ingest_seq < bookmark["last_seq"])
        rows = list(db.scalars(query.limit(limit + 1)))
        items = _views(db, account, region, rows[:limit])
        next_cursor = (_encode_token({**state, "purpose": "cursor", "last_seq": rows[limit - 1].ingest_seq}, key)
                       if len(rows) > limit else None)
        return dict(items=items, next_cursor=next_cursor,
                    watermark=_encode_token({**state, "purpose": "watermark"}, key), brain_calls=0)


def get_history_event(service, account, region, event_id):
    region, event_id = _region(region), _uuid(event_id)
    with service._read(account, region) as db:
        _ensure_read_snapshot(db)
        return project_event(db, account, region, _event(db, account, region, event_id)) | {"brain_calls": 0}


def _validate_json(value):
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        for item in value.values():
            _validate_json(item)
    elif isinstance(value, list):
        for item in value:
            _validate_json(item)
    elif type(value) in (str, int, bool) or value is None:
        return
    elif type(value) in (float, Decimal):
        number = Decimal(str(value))
        if not number.is_finite() or (number and not -324 <= number.adjusted() <= 308):
            raise ValueError("Invalid JSON number.")
    else:
        raise ValueError("Expected strict JSON values.")


def _next_sequence(db):
    # The write context holds BEGIN IMMEDIATE. Allocate before INSERT so the
    # immutable event can store a replay body containing its own sequence.
    stored = db.connection().exec_driver_sql(
        "SELECT seq FROM sqlite_sequence WHERE name = ?", (_EVENT.__tablename__,),
    ).scalar()
    maximum = db.scalar(select(func.max(_EVENT.ingest_seq)))
    return max(stored or 0, maximum or 0) + 1


def create_audit_correction(service, account, region, event_id, *, request_id, expected_revision,
                            reason, correction, actor_id, evidence_refs=(), channel="UI", include_replay=False):
    """Append a correction and atomic replay receipt under the verified write lock."""
    region, event_id, request_id = _region(region), _uuid(event_id), _uuid(request_id)
    if (not isinstance(reason, str) or not reason.strip() or type(expected_revision) is not int
            or not isinstance(correction, dict) or channel not in ("UI", "HTTP_MCP", "STDIO_MCP", "SERVICE", "WORKER")
            or not isinstance(evidence_refs, (list, tuple))):
        raise _invalid("Invalid correction intent.")
    refs = list(evidence_refs)
    try:
        _validate_json(correction)
        if any(not isinstance(ref, dict) or ref.keys() != {"kind", "id"}
               or not all(isinstance(value, str) and value.strip() for value in ref.values()) for ref in refs):
            raise ValueError
        refs.sort(key=canonical_json_bytes)
        request_hash = canonical_sha256(("ops-center-command", 1, "CORRECTION", event_id, account, region,
                                         actor_id, channel, expected_revision, reason, correction, refs))
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise _invalid("Invalid correction JSON or evidence references.") from None
    with service._write(account, region, actor_id) as db:
        original = _event(db, account, region, event_id)
        now = _time(service._now())
        receipt = db.scalar(select(_EVENT).where(*_scope(account, region), _EVENT.request_id == request_id))
        if receipt is not None:
            if not hmac.compare_digest(receipt.request_hash, request_hash):
                raise HistoryError("HASH_MISMATCH", "The request ID already belongs to different intent.", 409)
            response = parse_strict_json(receipt.response_json)
            db.add(_EVENT(id=str(uuid4()), account_id=account, region=region, occurred_at=now, actor_id=actor_id,
                          channel=channel, event_type="COMMAND_CALL", status="REPLAY", reason="CORRECTION_REPLAY",
                          evidence_json="{}"))
            return (response, True) if include_replay else response
        if expected_revision != 1:
            raise HistoryError("REVISION_CONFLICT", "Audit events have revision 1.", 409, {"current_revision": 1})
        alpha_id, scope_key, plan_ref = original.alpha_id, original.osmosis_scope_key, original.osmosis_plan_ref
        verified_refs = []
        for ref in refs:
            saved = service._resolve(db, account, region, ref)
            if (not isinstance(saved, dict) or saved.get("verified") is not True or saved.get("region") != region
                    or any(saved.get(key) not in (None, account) for key in ("account_id", "owner", "alpha_owner"))):
                raise _missing()
            alpha = saved.get("alpha_id")
            scope, plan = saved.get("osmosis_scope_key"), saved.get("osmosis_plan_ref")
            if ((alpha is not None and alpha_id not in (None, alpha))
                    or ((scope is not None or plan is not None) and
                        (not scope or not plan or (scope_key, plan_ref) not in ((None, None), (scope, plan))))):
                raise _missing()
            alpha_id, scope_key, plan_ref = alpha or alpha_id, scope or scope_key, plan or plan_ref
            verified_refs.append({**ref, "source": saved.get("source"), "as_of": saved.get("as_of")})
        eligibility = record_link_eligibility(db, account, region, alpha_id=alpha_id, osmosis_scope_key=scope_key,
                                              osmosis_plan_ref=plan_ref)
        if (refs and ((alpha_id is not None and not eligibility["dossier_verified"])
                      or (plan_ref is not None and not eligibility["osmosis_verified"]))):
            raise _missing()
        evidence = _public_evidence(dict(correction=correction, source_refs=verified_refs))
        evidence["link_eligibility"] = eligibility
        row = _EVENT(ingest_seq=_next_sequence(db), id=str(uuid4()), account_id=account, region=region,
                     occurred_at=now, actor_id=actor_id, channel=channel, event_type="CORRECTION", status="OK",
                     reason=_safe_text(reason), corrected_event_id=original.id,
                     alpha_id=alpha_id if eligibility["dossier_verified"] else None,
                     osmosis_scope_key=scope_key if eligibility["osmosis_verified"] else None,
                     osmosis_plan_ref=plan_ref if eligibility["osmosis_verified"] else None,
                     evidence_json=canonical_json_bytes(evidence).decode("utf-8"))
        response = project_event(db, account, region, row) | {"brain_calls": 0}
        row.request_id, row.request_hash = request_id, request_hash
        row.response_status, row.response_json = 201, canonical_json_bytes(response).decode("utf-8")
        db.add(row)
        return (response, False) if include_replay else response


def export_history(service, account, region, *, format, filters=None, watermark):
    if format not in ("csv", "json"):
        raise _invalid("Invalid history export format.")
    region, filters = _region(region), _filters(filters)
    with service._read(account, region) as db:
        _ensure_read_snapshot(db)
        state = _decode(watermark, service._cursor_key, _binding(account, region, filters), "watermark",
                        _time(service._now()))
        items = _views(db, account, region, db.scalars(_query(account, region, filters, state["cutoff"])))
    if format == "json":
        content, media_type = canonical_json_bytes({"items": items}), "application/json"
    else:
        stream = io.StringIO(newline="")
        writer = csv.writer(stream, lineterminator="\r\n")
        writer.writerow(_COLUMNS)
        writer.writerows([_csv_cell(item[column]) for column in _COLUMNS] for item in items)
        content, media_type = stream.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8"
    filename = f"ops-center-history.{format}"
    return dict(content_bytes=content, media_type=media_type, filename=filename,
                headers={"Content-Disposition": f'attachment; filename="{filename}"',
                         "Cache-Control": "no-store", "X-Katyusha-Brain-Calls": "0"})
