"""Read projections shared by Submission Hub pages and attachment exports."""

from __future__ import annotations

import base64
import csv
import hmac
import io
import json
import unicodedata
from datetime import date, datetime, time
from urllib.parse import urlencode

from sqlalchemy import and_, case, func, literal_column, or_, select, union

from app.db.models import (
    AlphaObservation,
    GeniusBoardSnapshot,
    SearchRun,
    SearchTrial,
    SimResult,
    SubmissionAuditEvent,
    SubmissionOsPoolSnapshot,
    SubmissionReceipt,
    SubmissionStagingItem,
)

from . import os_pool, staging
from .service import (
    _TRACKS,
    _dump,
    _enum_filter,
    _identifier,
    _invalid,
    _iso,
    _project,
    _region,
    _timestamp,
    canonical_json_bytes,
    canonical_sha256,
    parse_strict_json,
    sanitize_evidence,
)

_STAGING_NAMES = {f"{key}_json": key for key in ("metrics", "native_checks", "local_corr", "mutual_corr")}
_EVENT_TYPES = (
    "STAGING_ADD", "STAGING_REMOVE", "DIVERSITY_OVERRIDE", "CLASSIFICATION", "OS_POOL_SYNC",
    "GENIUS_SNAPSHOT", "REVIEW_PREVIEW", "REVIEW_CONFIRM", "SUBMISSION_RECEIPT",
)
_EVENT_STATUSES = ("OK", "PARTIAL", "BLOCKED", "PENDING", "FAILED", "AMBIGUOUS")
_EVENT_ROWID = literal_column("submission_audit_events.rowid")
_HISTORY_ORDER = SubmissionAuditEvent.occurred_at.desc(), SubmissionAuditEvent.id.asc()
_PYRAMID_COLUMNS = ("pyramid", "submitted", "staged", "total", "pyramid_multiplier", "source", "status", "reason")


def staging_rows(db, account_id, *, region=None, status=None, track=None):
    model = SubmissionStagingItem
    query = select(model).where(model.account_id == account_id)
    if region is not None:
        query = query.where(model.region == _region(region))
    if _enum_filter(status, ("STAGED", "SUBMITTED", "REMOVED"), "status") is not None:
        query = query.where(model.status == status)
    if _enum_filter(track, _TRACKS, "track") is not None:
        query = query.where(model.track == track)
    return [sanitize_evidence(_project(row, rename=_STAGING_NAMES)) for row in db.scalars(
        query.order_by(model.priority_order, model.id),
    )]


def _current_pyramid_count(board, account_id):
    if board is None:
        return None
    rows = [row for row in board.get("rows", []) if isinstance(row, dict)
            and str(row.get("user_id", row.get("id"))) == account_id]
    if rows and all(row == rows[0] for row in rows) and rows[0].get("verified", True) is True:
        return rows[0].get("pyramidCount")
    return None


def pyramid_matrix(db, account_id, now, *, region=None, board=None):
    """Use the latest fresh, complete OS snapshot in each known region."""
    if region is not None:
        region = _region(region)
    os_model = SubmissionOsPoolSnapshot
    os_query = select(os_model).where(os_model.account_id == account_id)
    receipt_model = SubmissionReceipt
    receipt_query = select(receipt_model).where(
        receipt_model.account_id == account_id, receipt_model.status == "CONFIRMED",
    )
    if region is not None:
        os_query = os_query.where(os_model.region == region)
        receipt_query = receipt_query.where(receipt_model.region == region)
    items = staging_rows(db, account_id, region=region)
    staging_by_id = {item["id"]: item for item in items}
    receipts = []
    for row in db.scalars(receipt_query):
        item = staging_by_id.get(row.staging_item_id, {})
        receipt = {
            "alpha_id": row.alpha_id, "account_id": account_id, "status": "CONFIRMED", "region": row.region,
            "pyramid": item.get("pyramid"), "pyramid_multiplier": item.get("pyramid_multiplier"),
            "metrics": item.get("metrics"), "source": "receipt",
        }
        receipts.append(receipt)

    regions = {row["region"] for row in [*items, *receipts]}
    if region is not None:
        regions.add(region)
    captured = {}
    for row in db.scalars(os_query.order_by(os_model.as_of.desc(), os_model.created_at.desc(), os_model.id.desc())):
        regions.add(row.region)
        if row.region not in captured and row.status == "COMPLETE" and not os_pool.compute_snapshot_freshness(
            row.as_of, row.ttl_hours, now,
        )["expired"]:
            captured[row.region] = json.loads(row.alphas_json)
    alphas = [alpha for group in captured.values() for alpha in group]
    if board is None and region is None:
        model = GeniusBoardSnapshot
        saved = db.scalar(select(model.board_json).where(model.account_id == account_id).order_by(
            model.quarter_date.desc(), model.as_of.desc(), model.created_at.desc(), model.id.desc(),
        ).limit(1))
        if saved is not None:
            board = json.loads(saved)
    count = _current_pyramid_count(board, account_id) if region is None else None
    return staging.build_pyramid_matrix(
        alphas if captured else None, receipts, items, account_id=account_id, region=region,
        missing_regions=regions - captured.keys(), pyramid_count_submitted=count,
    )


def pyramid_view(db, account_id, now, *, region=None):
    matrix = pyramid_matrix(db, account_id, now, region=region)
    items = []
    for name, entry in matrix["categories"].items():
        status = ("COVERED" if name in matrix["covered_categories"] else
                  "UNCOVERED" if name in matrix["uncovered_categories"] else "UNKNOWN")
        items.append({
            "pyramid": name, "submitted": entry["submitted_count"], "staged": entry["staged_count"],
            "total": entry["total_unique_count"], "pyramid_multiplier": entry["multiplier"],
            "source": entry["multiplier_source"], "status": status, "reason": entry["count_reason"],
        })
    return {
        "items": items, "covered_groups": matrix["covered_groups"],
        "pyramid_count": matrix["pyramid_count_submitted"], "gaps": matrix["gaps_submitted"],
        "missing_regions": matrix["missing_regions"], "coverage_reasons": matrix["coverage_reasons"],
    }


def _filters(filters, allowed):
    if filters is None:
        return {}
    if not isinstance(filters, dict) or filters.keys() - set(allowed):
        raise _invalid("Invalid view filters.")
    return {key: value for key, value in filters.items() if value is not None}


def _boundary(value):
    if isinstance(value, str) and len(value) == 10:
        value = date.fromisoformat(value)
    if type(value) is date:
        value = datetime.combine(value, time.min)
    return _iso(_timestamp(value))


def _history_filters(filters):
    filters = _filters(filters, ("region", "event_type", "status", "alpha_id", "from", "to"))
    if "region" in filters:
        filters["region"] = _region(filters["region"])
    _enum_filter(filters.get("event_type"), _EVENT_TYPES, "event_type")
    _enum_filter(filters.get("status"), _EVENT_STATUSES, "status")
    if "alpha_id" in filters:
        _identifier(filters["alpha_id"], "alpha_id")
    try:
        for key in ("from", "to"):
            if key in filters:
                filters[key] = _boundary(filters[key])
    except (TypeError, ValueError, OverflowError):
        raise _invalid("Invalid history date range.") from None
    if "from" in filters and "to" in filters and filters["from"] > filters["to"]:
        raise _invalid("Invalid history date range.")
    return filters


def _history_query(account_id, filters, max_rowid):
    model = SubmissionAuditEvent
    query = select(model).where(model.account_id == account_id, _EVENT_ROWID <= max_rowid)
    for key in ("region", "event_type", "status", "alpha_id"):
        if key in filters:
            query = query.where(getattr(model, key) == filters[key])
    if "from" in filters:
        query = query.where(model.occurred_at >= _timestamp(filters["from"]))
    if "to" in filters:
        query = query.where(model.occurred_at < _timestamp(filters["to"]))
    return query.order_by(*_HISTORY_ORDER)


def _max_rowid(db, account_id):
    return db.scalar(select(func.max(_EVENT_ROWID)).select_from(SubmissionAuditEvent).where(
        SubmissionAuditEvent.account_id == account_id,
    )) or 0


def _encode_bytes(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _encode_token(payload, key):
    body = canonical_json_bytes(payload)
    return _encode_bytes(body + hmac.digest(key, body, "sha256"))


def _decode_token(token, key, binding, kind):
    try:
        if not isinstance(token, str) or not (1 <= len(token) <= 2048):
            raise ValueError
        data = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
        body, signature = data[:-32], data[-32:]
        if _encode_bytes(data) != token or not hmac.compare_digest(signature, hmac.digest(key, body, "sha256")):
            raise ValueError
        payload = parse_strict_json(body)
        if (not isinstance(payload, dict) or payload.get("kind") != kind or payload.get("binding") != binding
                or type(payload.get("watermark")) is not int or payload["watermark"] < 0):
            raise ValueError
        return payload
    except (TypeError, ValueError):
        raise _invalid("Invalid or out-of-scope history token.") from None


def _binding(account_id, filters):
    return canonical_sha256({"version": 1, "account_id": account_id, "filters": filters})


def _verified_alpha_ids(db, account_id, alpha_ids):
    """Mirror the same-account bindings and saved run sources accepted by 022."""
    if not alpha_ids:
        return set()
    from sqlalchemy import inspect as sa_inspect

    inspector = sa_inspect(db.get_bind())
    bindings, sims, trial, run = AlphaObservation, SimResult, SearchTrial, SearchRun
    queries = []
    if inspector.has_table(bindings.__tablename__):
        queries.append(
            select(bindings.alpha_id.label("alpha_id")).where(
                bindings.account_id == account_id, bindings.event == "ALPHA_BOUND"
            )
        )
    if inspector.has_table(sims.__tablename__):
        queries.append(select(sims.alpha_id.label("alpha_id")).where(sims.alpha_owner == account_id))
    if inspector.has_table(trial.__tablename__) and inspector.has_table(run.__tablename__):
        trial_id = case(
            (func.json_valid(trial.data_json), func.json_extract(trial.data_json, "$.alpha_id")), else_=None,
        ).label("alpha_id")
        queries.append(
            select(trial_id).join(run, and_(run.run_id == trial.run_id, run.owner == trial.owner)).where(
                trial.owner == account_id, run.kind.in_(("evolution", "super-adaptive")),
            )
        )
    if not queries:
        return set()
    sources = (queries[0] if len(queries) == 1 else union(*queries)).subquery()
    # Chunk the lookup for export views without exceeding SQLite's bound parameter limit.
    ids = list(alpha_ids)
    verified = set()
    for start in range(0, len(ids), 500):
        verified.update(db.scalars(select(sources.c.alpha_id).where(sources.c.alpha_id.in_(ids[start:start + 500]))))
    return verified


def history_views(db, account_id, rows):
    verified = _verified_alpha_ids(db, account_id, {row.alpha_id for row in rows if row.alpha_id})
    return [{
        **sanitize_evidence(_project(row, exclude=("account_id", "occurred_at"), rename={"evidence_json": "evidence"})),
        "created_at": _iso(row.occurred_at),
        "dossier_url": "/results?" + urlencode({"source": "all", "alpha": row.alpha_id})
        if row.alpha_id in verified else None,
    } for row in rows]


def list_history(db, account_id, filters, limit, cursor, key):
    if type(limit) is not int or not 1 <= limit <= 200:
        raise _invalid("History limit must be in 1..200.")
    filters = _history_filters(filters)
    binding = _binding(account_id, filters)
    bookmark = _decode_token(cursor, key, binding, "cursor") if cursor is not None else None
    max_rowid = bookmark["watermark"] if bookmark is not None else _max_rowid(db, account_id)
    query = _history_query(account_id, filters, max_rowid)
    model = SubmissionAuditEvent
    if bookmark is not None:
        occurred_at = _timestamp(bookmark["occurred_at"])
        query = query.where(or_(
            model.occurred_at < occurred_at,
            and_(model.occurred_at == occurred_at, model.id > bookmark["id"]),
        ))
    rows = list(db.scalars(query.limit(limit + 1)))
    page = rows[:limit]
    state = {"watermark": max_rowid, "binding": binding}
    next_cursor = None
    if len(rows) > limit:
        last = page[-1]
        next_cursor = _encode_token({
            **state, "kind": "cursor", "occurred_at": _iso(last.occurred_at), "id": last.id,
        }, key)
    return {
        "items": history_views(db, account_id, page), "next_cursor": next_cursor,
        "watermark": _encode_token({**state, "kind": "watermark"}, key),
    }


def _csv_cell(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list, bool)):
        return _dump(value)
    if not isinstance(value, str):
        return _dump(value)
    for char in value:
        if char in "=+-@\t\r\n":
            return "'" + value
        if not char.isspace() and unicodedata.category(char) not in ("Cc", "Cf"):
            break
    return value


def _columns(model, rename=None):
    rename = rename or {}
    return tuple(rename.get(column.key, column.key) for column in model.__table__.columns)


def export_view(service, db, account_id, target, format, filters, watermark):
    from .service import _CLASSIFICATION_NAMES, SubmissionClassification

    if target not in ("history", "staging", "pyramids", "classifications") or format not in ("csv", "json"):
        raise _invalid("Unknown export target or format.")
    if watermark is not None and target != "history":
        raise _invalid("Only history exports accept a watermark.")
    if target == "history":
        filters = _history_filters(filters)
        binding = _binding(account_id, filters)
        max_rowid = (_max_rowid(db, account_id) if watermark is None else
                     _decode_token(watermark, service._cursor_key, binding, "watermark")["watermark"])
        rows = list(db.scalars(_history_query(account_id, filters, max_rowid)))
        view = {"items": history_views(db, account_id, rows)}
        columns = (*_columns(SubmissionAuditEvent, {"evidence_json": "evidence"}), "created_at", "dossier_url")
        columns = tuple(key for key in columns if key not in {"account_id", "occurred_at"})
    elif target == "staging":
        view = {"items": staging_rows(db, account_id, **_filters(filters, ("region", "status", "track")))}
        columns = _columns(SubmissionStagingItem, _STAGING_NAMES)
    elif target == "pyramids":
        view = pyramid_view(db, account_id, service._now(), **_filters(filters, ("region",)))
        columns = _PYRAMID_COLUMNS
    else:
        view = {"items": service._classifications(db, account_id, **_filters(
            filters, ("region", "alpha_id", "combined_label", "track", "ac10_locked"),
        ))}
        columns = _columns(SubmissionClassification, _CLASSIFICATION_NAMES)

    if target in ("staging", "classifications"):
        columns = tuple(key for key in columns if key != "account_id")
        for row in view["items"]:
            row.pop("account_id", None)

    if format == "json":
        content, media_type = canonical_json_bytes(view), "application/json"
    else:
        stream = io.StringIO(newline="")
        writer = csv.writer(stream, lineterminator="\r\n")
        writer.writerow(columns)
        writer.writerows([_csv_cell(row[column]) for column in columns] for row in view["items"])
        content, media_type = stream.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8"
    filename = f"submission-hub-{target}.{format}"
    return {
        "content_bytes": content, "media_type": media_type, "filename": filename,
        "headers": {"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    }
