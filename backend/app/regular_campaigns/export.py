"""Page and export the same authorized immutable projection."""
from collections import OrderedDict
import csv
from datetime import timedelta
import io
import json
from secrets import token_urlsafe
from threading import Lock

from app.submission_hub.history import _csv_cell

from . import audit
from .errors import CampaignError
from .scope import checked, recheck

_TTL = timedelta(minutes=45)
_MAX_BOOKMARKS = 24
_bookmarks = OrderedDict()
_lock = Lock()
_COLS = ("id", "kind", "campaign_id", "region", "source", "node", "arm", "lab", "round", "family", "status",
         "expression", "candidate_id", "job_id", "reason", "previous_id", "updated_at", "link",
         "amount", "unit", "tokens", "version", "watermark", "ops_watermark", "configuration", "report", "details")


def _expired():
    return CampaignError("AUDIT_BOOKMARK_EXPIRED", "Audit view expired or changed. Open a fresh view.", status=409)


def _frozen(repo, who, region, campaign_id, view, filters, version, bookmark):
    if view not in {"history", "observer", "report"} or set(filters) - audit.FILTERS:
        raise CampaignError("INVALID_AUDIT_FILTER", "Invalid audit filters.", status=400)
    now = repo.clock()
    binding = (who, region, campaign_id, view, tuple(sorted(filters.items())), version)
    with repo.sessions() as db:
        db.connection().exec_driver_sql("BEGIN")
        repo.verify_schema(db)
        campaign = repo.find(db, who, region, campaign_id)
        if bookmark:
            with _lock:
                saved = _bookmarks.get(bookmark)
                if not saved or saved[0] != binding or now >= saved[1]:
                    raise _expired()
                return bookmark, saved[2]
        if version is None:
            projection = audit.build(db, campaign, now)
        else:
            snapshot = audit._version(db, campaign, version)
            if snapshot is None:
                raise CampaignError("NOT_FOUND", "Audit version unavailable.", status=404)
            projection = snapshot.payload
        history = audit.archives(db, campaign)
    recheck(repo.identity, who, region)
    selected = [row for row in projection["rows"][view] if all(row.get(key) == value for key, value in filters.items())]
    data = {key: projection[key] for key in ("campaign_id", "region", "revision", "watermark", "ops_watermark", "as_of", "report")}
    data.update(items=selected, version=version, view=view, filters=filters, archives=history)
    token = token_urlsafe(32)
    with _lock:
        _bookmarks[token] = (binding, now + _TTL, data)
        while len(_bookmarks) > _MAX_BOOKMARKS:
            _bookmarks.popitem(last=False)
    return token, data


def page(repo, region, campaign_id, *, view="observer", filters=None, version=None, bookmark=None, cursor=None, limit=50):
    who = checked(repo.identity, region)
    if cursor is not None and not bookmark:
        raise _expired()
    bookmark, data = _frozen(repo, who, region, campaign_id, view, filters or {}, version, bookmark)
    start = cursor or 0
    end = start + limit
    result = {**data, "items": data["items"][start:end], "bookmark": bookmark, "count": len(data["items"]),
              "next_cursor": end if end < len(data["items"]) else None}
    recheck(repo.identity, who, region)
    return result


def encode(data, format):
    if format == "json":
        return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if format != "csv":
        raise CampaignError("INVALID_FORMAT", "Audit export requires CSV or JSON.", status=400)
    target = io.StringIO(newline="")
    writer = csv.writer(target)
    writer.writerow(_COLS)
    for index, row in enumerate(data["items"]):
        extra = {key: value for key, value in row.items() if key not in _COLS or key == "details"}
        values = {**row, "version": data["version"], "watermark": data["watermark"], "ops_watermark": data["ops_watermark"],
                  "configuration": data["report"]["configuration"], "report": data["report"] if index == 0 else None,
                  "details": extra}
        writer.writerow(_csv_cell(values.get(key)) for key in _COLS)
    return target.getvalue().encode("utf-8-sig")


def download(repo, region, campaign_id, *, format, bookmark, view="observer", filters=None, version=None):
    who = checked(repo.identity, region)
    if not bookmark:
        raise _expired()
    _, data = _frozen(repo, who, region, campaign_id, view, filters or {}, version, bookmark)
    content = encode(data, format)
    recheck(repo.identity, who, region)
    return {"content": content, "filename": f"campaign-{campaign_id}-audit.{format}",
            "media_type": "text/csv" if format == "csv" else "application/json"}
