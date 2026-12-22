"""Account-scoped history and downloads from the Osmosis ledger."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import re
from urllib.parse import quote

from sqlalchemy import and_, case, func, literal, or_, select, text, union_all

from app.db.models import AlphaObservation, SearchRun, SearchTrial, SimResult
from app.db.models import OsmosisApplyJob as Job
from app.db.models import OsmosisPlan as Plan
from app.db.models import OsmosisSnapshot as Snapshot
from app.db.models import OsmosisWriteReceipt as Receipt

from . import service


_COLUMNS = (
    "id", "account_id", "scope_key", "created_at", "source", "plan_id", "job_id", "receipt_id",
    "action", "method", "status", "alpha_id", "before_points", "before_present", "target_points",
    "target_present", "readback_points", "readback_present", "reason", "dossier_url",
)
_PRESENCE = {"before_present": False, "target_present": False, "readback_present": False}


def _invalid(detail):
    return service.OsmosisServiceError("INVALID_REQUEST", detail)


def _filters(scope_key, method, action, status, date_from, date_to):
    filters = dict(scope_key=scope_key, method=method, action=action, status=status)
    for name, value in filters.items():
        if value is not None and (not isinstance(value, str) or not value):
            raise _invalid(f"{name} must be a nonempty string.")
    for name, value in (("date_from", date_from), ("date_to", date_to)):
        try:
            filters[name] = service._iso(service._timestamp(value)) if value is not None else None
        except (OverflowError, ValueError):
            raise _invalid(f"{name} must be an ISO 8601 timestamp.") from None
    return filters


def _cursor_binding(account_id, filters):
    return (hashlib.sha256(account_id.encode("utf-8")).hexdigest(),
            hashlib.sha256(service._dump(filters).encode("utf-8")).hexdigest())


def _encode_cursor(row, binding):
    payload = service._dump([row["created_at"], row["id"], *binding]).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_cursor(cursor, binding):
    try:
        if not isinstance(cursor, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", cursor):
            raise ValueError
        payload = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        values = json.loads(payload.decode("utf-8"))
        if not isinstance(values, list) or len(values) != 4:
            raise ValueError
        created_at, row_id, account_hash, filter_hash = values
        if (account_hash, filter_hash) != binding or not isinstance(row_id, str) or not row_id:
            raise ValueError
        timestamp = service._timestamp(created_at)
        if service._iso(timestamp) != created_at:
            raise ValueError
        return timestamp.replace(tzinfo=None), row_id
    except (OverflowError, ValueError):
        raise _invalid("Invalid history cursor for this account and filter set.") from None


def _branch(entity, **extra):
    fields = {
        "id": entity.id, "account_id": entity.account_id, "scope_key": entity.scope_key,
        "created_at": entity.created_at, "source": Snapshot.source, "plan_id": Plan.id,
        "action": Plan.action, "method": Plan.method, "status": entity.status,
        **{name: literal(value) for name, value in _PRESENCE.items()}, **extra,
    }
    return select(*(fields.get(name, literal(None)).label(name) for name in _COLUMNS[:-1]))


def _ledger(account_id):
    snapshot_join = and_(Snapshot.id == Plan.snapshot_id, Snapshot.account_id == Plan.account_id,
                         Snapshot.scope_key == Plan.scope_key)
    plan_join = and_(Plan.id == Job.plan_id, Plan.account_id == Job.account_id,
                     Plan.scope_key == Job.scope_key)
    job_join = and_(Job.id == Receipt.job_id, Job.account_id == Receipt.account_id,
                    Job.scope_key == Receipt.scope_key)
    plans = (_branch(Plan, reason=func.json_extract(Plan.allocation_json, "$.diagnostics[0].code"))
             .select_from(Plan).join(Snapshot, snapshot_join).where(Plan.account_id == account_id))
    jobs = (_branch(Job, job_id=Job.id, action=Job.action, reason=Job.error_code)
            .select_from(Job).join(Plan, plan_join).join(Snapshot, snapshot_join)
            .where(Job.account_id == account_id))
    receipts = (_branch(
        Receipt, job_id=Job.id, receipt_id=Receipt.id, action=Job.action, alpha_id=Receipt.alpha_id,
        before_points=Receipt.before_points, before_present=literal(True),
        target_points=Receipt.target_points, target_present=literal(True),
        readback_points=Receipt.readback_points, readback_present=Receipt.readback_at.is_not(None),
        reason=Receipt.error_code,
    ).select_from(Receipt).join(Job, job_join).join(Plan, plan_join).join(Snapshot, snapshot_join)
        .where(Receipt.account_id == account_id))
    return union_all(plans, jobs, receipts).subquery()


def _dossier_match(db, ledger):
    # Older and standalone Osmosis databases may lack these tables or ownership columns.
    tables = set(db.scalars(text("SELECT name FROM sqlite_master WHERE type = 'table'")))

    def has_columns(model, *required):
        table = model.__tablename__
        if table not in tables:
            return False
        columns = set(db.scalars(text("SELECT name FROM pragma_table_info(:table)"), {"table": table}))
        return columns.issuperset(required)

    alpha_id, account_id = ledger.c.alpha_id, ledger.c.account_id
    matches = []
    if has_columns(AlphaObservation, "account_id", "alpha_id", "event"):
        matches.append(select(1).where(
            AlphaObservation.account_id == account_id, AlphaObservation.alpha_id == alpha_id,
            AlphaObservation.event == "ALPHA_BOUND",
        ).exists())
    if has_columns(SimResult, "alpha_owner", "alpha_id"):
        matches.append(select(1).where(SimResult.alpha_owner == account_id, SimResult.alpha_id == alpha_id).exists())
    if has_columns(SearchTrial, "owner", "run_id", "data_json") and has_columns(SearchRun, "owner", "run_id", "kind"):
        data = case((func.json_valid(SearchTrial.data_json), SearchTrial.data_json))
        matches.append(select(1).select_from(SearchTrial).join(SearchRun, and_(
            SearchRun.run_id == SearchTrial.run_id, SearchRun.owner == SearchTrial.owner,
        )).where(
            SearchTrial.owner == account_id, SearchRun.kind.in_(("evolution", "super-adaptive")),
            func.json_extract(data, "$.alpha_id") == alpha_id,
        ).exists())
    return and_(alpha_id.is_not(None), or_(*matches)) if matches else literal(False)


def _history_rows(db, account_id, filters, *, after=None, limit=None):
    ledger = _ledger(account_id)
    fields = ledger.c
    statement = select(ledger, _dossier_match(db, ledger).label("dossier_match"))
    for name in ("scope_key", "method", "action", "status"):
        if filters[name] is not None:
            statement = statement.where(fields[name] == filters[name])
    if filters["date_from"] is not None:
        statement = statement.where(fields.created_at >= service._timestamp(filters["date_from"]).replace(tzinfo=None))
    if filters["date_to"] is not None:
        statement = statement.where(fields.created_at < service._timestamp(filters["date_to"]).replace(tzinfo=None))
    if after is not None:
        timestamp, row_id = after
        statement = statement.where(or_(fields.created_at < timestamp,
                                        and_(fields.created_at == timestamp, fields.id > row_id)))
    statement = statement.order_by(fields.created_at.desc(), fields.id.asc()).limit(limit)
    for result in db.execute(statement).mappings():
        row = {name: result[name] for name in _COLUMNS[:-1]}
        row["created_at"] = service._iso(row["created_at"])
        row["dossier_url"] = (
            f"/results?source=all&alpha={quote(row['alpha_id'], safe='')}" if result["dossier_match"] else None
        )
        yield row


def _csv_cell(value):
    if isinstance(value, str) and (
        value.lstrip(" \n").startswith(("\t", "\r")) or value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@"))
    ):
        return "'" + value
    return value


class _OsmosisHistory:
    def list_history(
        self, account_id: str, *, scope_key=None, method=None, action=None, status=None,
        date_from=None, date_to=None, limit: int = 50, cursor: str | None = None,
    ) -> dict:
        if type(limit) is not int or not 1 <= limit <= 200:
            raise _invalid("History limit must be an integer from 1 to 200.")
        filters = _filters(scope_key, method, action, status, date_from, date_to)
        binding = _cursor_binding(account_id, filters)
        after = _decode_cursor(cursor, binding) if cursor is not None else None
        with self._session_factory() as db:
            rows = list(_history_rows(db, account_id, filters, after=after, limit=limit + 1))
        items = rows[:limit]
        next_cursor = _encode_cursor(items[-1], binding) if len(rows) > limit else None
        return {"items": items, "next_cursor": next_cursor}

    def export_history(
        self, account_id: str, *, format: str, scope_key=None, method=None, action=None,
        status=None, date_from=None, date_to=None,
    ) -> dict:
        if format not in ("csv", "json"):
            raise _invalid("History export format must be csv or json.")
        filters = _filters(scope_key, method, action, status, date_from, date_to)
        with self._session_factory() as db:
            rows = _history_rows(db, account_id, filters)
            if format == "json":
                content = json.dumps({"items": list(rows)}, ensure_ascii=False, allow_nan=False).encode("utf-8")
                media_type = "application/json"
            else:
                output = io.StringIO(newline="")
                writer = csv.writer(output, lineterminator="\r\n")
                writer.writerow(_COLUMNS)
                writer.writerows([_csv_cell(row[name]) for name in _COLUMNS] for row in rows)
                content, media_type = output.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8"
        return {"content_bytes": content, "media_type": media_type, "filename": f"osmosis-history.{format}"}
