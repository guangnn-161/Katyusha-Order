from datetime import timedelta
import csv
from io import StringIO
import json

import pytest

from app.regular_campaigns import events
from app.regular_campaigns.errors import CampaignError

from .us9_fixture import audit_case


def _form(result, kind):
    return json.loads(result["content"])["items"] if kind == "json" else list(
        csv.DictReader(StringIO(result["content"].decode("utf-8-sig"))))


def test_export_matches_all_pages_with_spreadsheet_safety_and_fixed_cutoff(sessions, tmp_path, clock):
    case, *_ = audit_case(sessions, tmp_path, clock)
    settings = dict(view="observer", filters={"node": "generated"})
    first = case.service.audit("TWN", case.id, limit=1, **settings)
    assert first["next_cursor"]
    bookmark = first["bookmark"]
    linked_rows = list(first["items"])
    cursor = first["next_cursor"]
    while cursor:
        page = case.service.audit("TWN", case.id, limit=1, bookmark=bookmark, cursor=cursor, **settings)
        linked_rows += page["items"]
        cursor = page["next_cursor"]
    original = case.service.export_audit("TWN", case.id, format="json", bookmark=bookmark, **settings)
    from app.regular_campaigns import dossier
    from app.regular_campaigns.models import Campaign, Candidate

    with case.repo.write() as db:
        row = db.get(Campaign, case.id)
        dossier.ensure(db, row, {"candidate_id": "arrives-late", "settings": next(
            item.settings for item in db.query(Candidate).filter_by(campaign_id=case.id)), "expression": "rank(vwap)"},
            clock(), role="PRIMARY", source="FIXTURE", arm="A")
    after = case.service.export_audit("TWN", case.id, format="json", bookmark=bookmark, **settings)
    exported = _form(after, "json")
    assert exported == linked_rows and original["content"] == after["content"]
    csv_rows = _form(case.service.export_audit("TWN", case.id, format="csv", bookmark=bookmark, **settings), "csv")
    assert [row["id"] for row in csv_rows] == [row["id"] for row in exported]
    assert any(row["expression"].startswith("-rank") for row in exported)
    assert any(row["expression"].startswith("'-rank") for row in csv_rows)
    assert case.service.audit("TWN", case.id, **settings)["count"] == first["count"] + 1


def test_archive_is_append_only_and_bookmarks_bind_filters_account_and_expiry(sessions, tmp_path, clock):
    from uuid import uuid4

    case, *_ = audit_case(sessions, tmp_path, clock)
    base = case.service.audit("TWN", case.id, view="history")
    original = next(row for row in base["items"] if row["event_cursor"] is not None)
    request_id = str(uuid4())
    version1 = case.service.archive_audit("TWN", request_id, case.view()["revision"], case.id)
    assert case.service.archive_audit("TWN", request_id, case.view()["revision"], case.id) == version1
    with case.repo.write() as db:
        cursor = events.record(db, case.id, "note-correction", clock(), step="ladder", status="CORRECTED",
                               phase="TRAIN", corrects=original["event_cursor"], reason="fixture correction")
    version2 = case.service.archive_audit("TWN", str(uuid4()), case.view()["revision"], case.id)
    assert version2["previous_version"] == version1["version"] == 1
    old = case.service.audit("TWN", case.id, view="history", version=1)
    new = case.service.audit("TWN", case.id, view="history", version=2)
    assert all(row["event_cursor"] != cursor for row in old["items"])
    assert any(row["event_cursor"] == cursor and row["previous_id"] for row in new["items"])
    for page, version in ((old, 1), (new, 2)):
        for kind in ("json", "csv"):
            body = case.service.export_audit("TWN", case.id, format=kind, bookmark=page["bookmark"],
                                             view="history", version=version)
            assert [row["id"] for row in _form(body, kind)] == [row["id"] for row in page["items"]]
    with pytest.raises(CampaignError):
        case.service.export_audit("TWN", case.id, format="csv", bookmark=old["bookmark"],
                                  view="history", version=1, filters={"status": "PASS"})
    identity = case.generation
    case.generation = "new-session"
    with pytest.raises(CampaignError):
        case.service.export_audit("TWN", case.id, format="json", bookmark=old["bookmark"], view="history", version=1)
    case.generation = identity
    clock.now += timedelta(hours=2)
    with pytest.raises(CampaignError):
        case.service.export_audit("TWN", case.id, format="json", bookmark=old["bookmark"], view="history", version=1)


def test_revocation_during_serialization_prevents_delivery(sessions, tmp_path, clock, monkeypatch):
    from app.regular_campaigns import export

    case, *_ = audit_case(sessions, tmp_path, clock)
    page = case.service.audit("TWN", case.id, view="history")
    original = export.encode

    def revoke(*args, **kwargs):
        body = original(*args, **kwargs)
        case.generation = None
        return body

    monkeypatch.setattr(export, "encode", revoke)
    with pytest.raises(CampaignError, match="identity|Identity|Verified"):
        case.service.export_audit("TWN", case.id, format="csv", bookmark=page["bookmark"], view="history")
