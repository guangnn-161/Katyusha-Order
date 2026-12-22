"""Account-scoped audit history and attachment exports for Spec 025."""

import base64
import csv
import hmac
import io
from datetime import timedelta
from urllib.parse import urlencode

from sqlalchemy import and_, case, func, inspect as sa_inspect, or_, select, union

from app.db import models as M
from app.heuristics import dossier
from app.submission_hub.history import _csv_cell, _encode_bytes, _encode_token

from .service import (
    _EVENT_STATUSES, _by_id, _choice, _hash, _identifier, _invalid,
    _iso, _project, _public_evidence, _region, _scope_query, _time, _uuid,
    canonical_json_bytes, parse_strict_json,
)

_EVENT = M.QualityGuardAuditEvent
_STATUSES = frozenset(status for statuses in _EVENT_STATUSES.values() for status in statuses)
_FILTER_STATUSES = _STATUSES | {"REJECT", "QUARANTINED"}
_ORDER = _EVENT.occurred_at.desc(), _EVENT.id.asc()
_COLUMNS = (
    "id", "occurred_at", "region", "alpha_id", "actor_id", "source", "event_type", "status", "reason", "evidence",
    "dead_core_id", "field_entry_id", "preflight_run_id", "radar_snapshot_id", "diagnostic_report_id",
    "corrected_event_id", "dossier_url",
)
_FILTER_COLUMNS = ("event_type", "status", "region", "alpha_id", "source")
_TOKEN_NAMESPACE = "qg_history_v1"
_TOKEN_TTL = timedelta(hours=24)


def _verified_alpha_ids(db, account_id, alpha_ids):
    """Use the exact Alpha ID and the saved account bindings recognized by 022."""
    ids = sorted({alpha_id for value in alpha_ids if (alpha_id := dossier._alpha_id(value))})
    if not ids:
        return set()
    # Inspect the bound connection so the table and ownership reads share the history snapshot.
    inspector = sa_inspect(db.connection())
    binding, sim, trial, run = M.AlphaObservation, M.SimResult, M.SearchTrial, M.SearchRun
    queries = []
    if inspector.has_table(binding.__tablename__):
        queries.append(dossier._bindings(account_id).with_only_columns(binding.alpha_id.label("alpha_id")))
    if inspector.has_table(sim.__tablename__):
        queries.append(select(sim.alpha_id.label("alpha_id")).where(sim.alpha_owner == account_id))
    if inspector.has_table(trial.__tablename__) and inspector.has_table(run.__tablename__):
        alpha_id = case(
            (func.json_valid(trial.data_json), func.json_extract(trial.data_json, "$.alpha_id")), else_=None,
        ).label("alpha_id")
        queries.append(select(alpha_id).join(run, and_(run.run_id == trial.run_id, run.owner == trial.owner)).where(
            trial.owner == account_id, run.kind.in_(("evolution", "super-adaptive")),
        ))
    if not queries:
        return set()
    sources = (queries[0] if len(queries) == 1 else union(*queries)).subquery()
    verified = set()
    for start in range(0, len(ids), 500):
        verified.update(db.scalars(select(sources.c.alpha_id).where(sources.c.alpha_id.in_(ids[start:start + 500]))))
    return verified


def verified_dossier(db, account_id, alpha_id):
    return alpha_id in _verified_alpha_ids(db, account_id, (alpha_id,))


def _views(db, account_id, rows):
    candidates = []
    for row in rows:
        evidence = _project(row)["evidence_json"]
        candidates.append((row, evidence.get("data", {}), evidence.get("dossier_verified") is True))
    verified = _verified_alpha_ids(db, account_id, (row.alpha_id for row, _, eligible in candidates if eligible))
    return [
        {
            **{key: getattr(row, key) for key in _COLUMNS if key not in ("occurred_at", "evidence", "dossier_url")},
            "occurred_at": _iso(row.occurred_at),
            "evidence": _public_evidence(evidence),
            "dossier_url": "/results?" + urlencode({"source": "all", "alpha": row.alpha_id})
            if eligible and row.alpha_id in verified else None,
        }
        for row, evidence, eligible in candidates
    ]


def _filters(filters):
    aliases = {"from": "from_ts", "to": "to_ts"}
    if filters is None:
        return {}
    if not isinstance(filters, dict) or filters.keys() - {*_FILTER_COLUMNS, "from_ts", "to_ts", *aliases}:
        raise _invalid("Invalid history filters.")
    result = {}
    for key, value in filters.items():
        name = aliases.get(key, key)
        if value is None:
            continue
        if name in result:
            raise _invalid("Duplicate history timestamp filter.")
        if name in ("from_ts", "to_ts"):
            value = _iso(_time(value))
        elif name == "region":
            value = _region(value)
        elif name == "event_type":
            value = _choice(value, tuple(_EVENT_STATUSES), name)
        elif name == "status":
            value = _choice(value, _FILTER_STATUSES, name)
        else:
            value = _identifier(value, name)
        result[name] = value
    if "from_ts" in result and "to_ts" in result and result["from_ts"] > result["to_ts"]:
        raise _invalid("Invalid history date range.")
    return result


def _query(account_id, filters, cutoff):
    query = _scope_query(_EVENT, account_id).where(_EVENT.ingest_seq <= cutoff)
    for key in _FILTER_COLUMNS:
        if key in filters:
            query = query.where(getattr(_EVENT, key) == filters[key])
    if "from_ts" in filters:
        query = query.where(_EVENT.occurred_at >= _time(filters["from_ts"]))
    if "to_ts" in filters:
        query = query.where(_EVENT.occurred_at < _time(filters["to_ts"]))
    return query.order_by(*_ORDER)


def _token_state(db, account_id, binding, now):
    cutoff = db.scalar(select(func.max(_EVENT.ingest_seq)).where(_EVENT.account_id == account_id))
    return {"namespace": _TOKEN_NAMESPACE, "version": 1, "binding": binding, "cutoff": cutoff or 0,
            "expires_at": _iso(now + _TOKEN_TTL)}


def _decode(token, key, binding, purpose, now):
    fields = {"namespace", "version", "binding", "cutoff", "expires_at", "purpose"}
    if purpose == "cursor":
        fields |= {"occurred_at", "id"}
    try:
        if not isinstance(token, str) or not 1 <= len(token) <= 2048:
            raise ValueError
        decoded = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
        body, signature = decoded[:-32], decoded[-32:]
        if not hmac.compare_digest(signature, hmac.digest(key, body, "sha256")) or _encode_bytes(decoded) != token:
            raise ValueError
        state = parse_strict_json(body)
        if (not isinstance(state, dict) or state.keys() != fields or state["namespace"] != _TOKEN_NAMESPACE
                or type(state["version"]) is not int or state["version"] != 1
                or state["binding"] != binding or state["purpose"] != purpose
                or type(state["cutoff"]) is not int or not 0 <= state["cutoff"] <= 2**63 - 1):
            raise ValueError
        expires_at = _time(state["expires_at"])
        if state["expires_at"] != _iso(expires_at) or now >= expires_at:
            raise ValueError
        if purpose == "cursor":
            if state["id"] != _uuid(state["id"]) or state["occurred_at"] != _iso(_time(state["occurred_at"])):
                raise ValueError
        return state
    except (ValueError, TypeError, RecursionError):
        raise _invalid("Invalid, expired, or out-of-scope history token.") from None


def list_history(service, account_id, filters, limit, cursor, watermark):
    if type(limit) is not int or not 1 <= limit <= 200:
        raise _invalid("History limit must be in 1..200.")
    filters = _filters(filters)
    binding = _hash("history/filters", {"account_id": account_id, "filters": filters})
    key = service._cursor_key
    with service._read(account_id) as db:
        now = service._now()
        state = _decode(watermark, key, binding, "watermark", now) if watermark is not None else None
        bookmark = _decode(cursor, key, binding, "cursor", now) if cursor is not None else None
        if bookmark is not None:
            if state is not None and any(state[k] != bookmark[k] for k in ("cutoff", "expires_at")):
                raise _invalid("The cursor and watermark belong to different views.")
            state = {k: v for k, v in bookmark.items() if k not in ("occurred_at", "id")}
        if state is None:
            state = _token_state(db, account_id, binding, now)
        query = _query(account_id, filters, state["cutoff"])
        if bookmark is not None:
            last_time = _time(bookmark["occurred_at"])
            query = query.where(or_(
                _EVENT.occurred_at < last_time,
                and_(_EVENT.occurred_at == last_time, _EVENT.id > bookmark["id"]),
            ))
        rows = list(db.scalars(query.limit(limit + 1)))
        page = rows[:limit]
        next_cursor = None
        if len(rows) > limit:
            last = page[-1]
            next_cursor = _encode_token(
                {**state, "purpose": "cursor", "occurred_at": _iso(last.occurred_at), "id": last.id}, key,
            )
        return {"items": _views(db, account_id, page), "next_cursor": next_cursor,
                "watermark": _encode_token({**state, "purpose": "watermark"}, key)}


def get_history_event(service, account_id, event_id):
    with service._read(account_id) as db:
        return _views(db, account_id, [_by_id(db, _EVENT, account_id, event_id)])[0]


def create_audit_correction(service, account_id, event_id, *, reason, status, evidence, actor_id, source):
    reason = _identifier(reason, "reason")
    if status is not None:
        _choice(status, tuple(_STATUSES), "corrected status")
    if evidence is not None and not isinstance(evidence, dict):
        raise _invalid("Correction evidence must be an object.")
    with service._write(account_id, actor_id) as db:
        original = _by_id(db, _EVENT, account_id, event_id)
        detail = dict(evidence or {})
        reference = detail.get("evidence_ref")
        if reference is not None or detail.keys() == {"kind", "id"}:
            record = service._resolve(db, account_id, original.region, reference if reference is not None else detail,
                                      alpha_id=original.alpha_id)
            detail = {key: record[key] for key in ("reference", "source", "as_of", "original_verdict", "region", "alpha_id")
                      if key in record}
        if status is not None:
            detail["corrected_status"] = status
        row = service._audit(db, account_id, original.region, actor_id, service._now(), "CORRECTION", reason,
                             evidence=detail, source=source, alpha_id=original.alpha_id, corrected_event_id=original.id)
        return _views(db, account_id, [row])[0]


def export_history(service, account_id, *, format, filters, watermark):
    _choice(format, ("csv", "json"), "history export format")
    filters = _filters(filters)
    binding = _hash("history/filters", {"account_id": account_id, "filters": filters})
    with service._read(account_id) as db:
        now = service._now()
        state = (_token_state(db, account_id, binding, now) if watermark is None
                 else _decode(watermark, service._cursor_key, binding, "watermark", now))
        items = _views(db, account_id, list(db.scalars(_query(account_id, filters, state["cutoff"]))))
    if format == "json":
        content, media_type = canonical_json_bytes({"items": items}), "application/json"
    else:
        stream = io.StringIO(newline="")
        writer = csv.writer(stream, lineterminator="\r\n")
        writer.writerow(_COLUMNS)
        writer.writerows([_csv_cell(row[column]) for column in _COLUMNS] for row in items)
        content, media_type = stream.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8"
    filename = f"quality-guards-history.{format}"
    return {
        "content_bytes": content, "media_type": media_type, "filename": filename,
        "headers": {"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    }
