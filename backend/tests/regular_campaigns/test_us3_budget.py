
from datetime import timedelta
import hashlib

import pytest

from app.regular_campaigns.errors import CampaignError
from app.regular_campaigns.permits import Capacity, check_capacity, native_account_permit


@pytest.mark.parametrize(("remaining", "expected"), [(None, "QUOTA_UNKNOWN"), (0, "QUOTA_EXHAUSTED"), (1, None)])
def test_last_slot_and_unknown_quota(clock, remaining, expected):
    now = clock()
    snapshot = Capacity(now, remaining, 1, 0, True)
    if expected:
        with pytest.raises(CampaignError) as failure:
            check_capacity(snapshot, now, held_groups=0, held_children=0, size=1, campaign_cap=4)
        assert failure.value.code == expected
    else:
        check_capacity(snapshot, now, held_groups=0, held_children=0, size=1, campaign_cap=4)


@pytest.mark.parametrize(("outside", "held", "verified", "expected"), [
    (1, 0, True, "GROUP_LIMIT"), (0, 1, True, "GROUP_LIMIT"), (0, 0, False, "OWNERSHIP_UNKNOWN"),
])
def test_external_groups_and_account_ownership(clock, outside, held, verified, expected):
    with pytest.raises(CampaignError) as failure:
        check_capacity(Capacity(clock(), 10, 1, outside, verified), clock(),
                       held_groups=held, held_children=0, size=2, campaign_cap=4)
    assert failure.value.code == expected


def test_stale_quota_and_multi_counts_children(clock):
    now = clock()
    with pytest.raises(CampaignError, match="stale"):
        check_capacity(Capacity(now - timedelta(minutes=3), 10, 4), now,
                       held_groups=0, held_children=0, size=1, campaign_cap=4)
    with pytest.raises(CampaignError) as failure:
        check_capacity(Capacity(now, 3, 4), now, held_groups=1, held_children=2, size=2, campaign_cap=4)
    assert failure.value.code == "QUOTA_EXHAUSTED"


def test_budget_stage_cap_and_total_cap(durable_case):
    from app.regular_campaigns import ledger

    case = durable_case()
    with case.repo.write() as db:
        args = (db, case.id, case.owner, "SINGLE")
        assert ledger.hold(*args, "pilot-1", "pilot", total_cap=2, step_cap=1)
        assert not ledger.hold(*args, "pilot-2", "pilot", total_cap=2, step_cap=1)
        assert ledger.hold(*args, "rescue-1", "rescue", total_cap=2, step_cap=1)
        assert not ledger.hold(*args, "robustness-1", "robustness", total_cap=2, step_cap=1)
        assert ledger.totals(db, case.id)["held"] == 2


def test_unverified_heuristics_dispatch_waits_before_reserving(monkeypatch):
    from types import SimpleNamespace
    from app.core import config
    from app.heuristics import service

    study = SimpleNamespace(status="RUNNING")
    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(campaign_live_enabled=True))
    monkeypatch.setattr(service, "_study", lambda *args, **kwargs: study)
    monkeypatch.setattr(service, "_status", lambda work, state, reason: setattr(work, "status", state))
    monkeypatch.setattr(service, "_claim_batch", lambda *args, **kwargs: pytest.fail("Unverified reservation"))
    service._dispatch(SimpleNamespace(commit=lambda: None), "fixture-owner", "test-study", object())
    assert study.status == "WAITING_BRAIN"


def test_external_pending_group_blocks_worker_without_losing_hold(durable_case):
    from pathlib import Path

    case = durable_case()
    case.plan()
    case.approve("DISPATCH")
    key = hashlib.sha256(case.owner.encode()).hexdigest()[:16]
    folder = Path(str(case.spool) + ".locks") / f"katyusha_native_{key}"
    folder.mkdir(parents=True)
    marker = folder / "outside.pending"
    marker.write_text("outside receipt unresolved", encoding="utf-8")
    case.tick()
    assert case.job()["reason"] == "EXTERNAL_OWNER"
    assert case.children() == (0, 0, 1)
    assert case.count("POST") == 0 and marker.exists()


def test_external_runner_marker(tmp_path):
    owner = "synthetic-owner"
    fingerprint = hashlib.sha256(owner.encode()).hexdigest()[:16]
    existing = tmp_path / f"katyusha_native_{fingerprint}"
    existing.mkdir()
    marker = existing / "independent.pending"
    marker.write_text("foreign group", encoding="utf-8")
    with pytest.raises(CampaignError) as failure:
        with native_account_permit(tmp_path, owner):
            pytest.fail("Outside group must block admission")
    assert failure.value.code == "EXTERNAL_OWNER"
    assert marker.read_text(encoding="utf-8") == "foreign group"
