
from datetime import timedelta

import pytest

from app.db.models import SearchRun
from app.regular_campaigns import events, observer
from app.regular_campaigns.errors import CampaignError


def read(case, **options):
    return observer.read(case.repo, "TWN", case.id, **options)


def test_bookmarks_bind_campaign_scope_filters_and_generation(durable_case):
    case = durable_case()
    view = read(case)
    assert view["mode"] == "FULL"
    assert read(case, after=view["bookmark"])["mode"] == "DELTA"
    assert read(case, after=view["bookmark"], filters={"node": "pilot"})["mode"] == "RESET"
    assert read(case, after=view["bookmark"] + "bad")["mode"] == "RESET"
    case.generation = "rotated"
    assert read(case, after=view["bookmark"])["mode"] == "RESET"
    case.generation = None
    with pytest.raises(CampaignError) as denied:
        read(case)
    assert denied.value.status == 401


def test_replay_gap_and_independent_account_visibility(durable_case):
    case = durable_case()
    case.plan()
    first = read(case)
    with case.repo.write() as db:
        for number in range(3):
            events.record(db, case.id, f"guard:{number}", case.clock(), step="guard", status="PASS",
                          candidate=f"candidate-{number}", phase="TRAIN")
        for owner, region in [(case.owner, "TWN"), ("outside-owner", "TWN"), (case.owner, "USA")]:
            db.add(SearchRun(owner=owner, kind="evolution", preview_id=owner+region, digest="a"*64,
                             protocol_json='{"settings":{"region":"'+region+'"}}', seed=42, budget=1,
                             status="running", job_id=""))
    changed = read(case, after=first["bookmark"], limit=2)
    assert changed["mode"] == "DELTA" and changed["more"]
    follow = read(case, after=changed["bookmark"], limit=2)
    assert len(follow["events"]) == 1 and not follow["more"]
    guard = read(case, filters={"node": "guard"})
    assert {row["node"] for row in guard["rows"]} == {"guard"}
    assert len(guard["account"]["independent"]["items"]) == 1
    assert guard["account"]["quota"]["remaining"] is None
    assert guard["budget"]["held"] == 1
    case.clock.now += timedelta(seconds=11)
    later = read(case)
    assert later["source"]["age_seconds"] >= 11
    assert later["account"]["independent"]["status"] == "PARTIAL"
