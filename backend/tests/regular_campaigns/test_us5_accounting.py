
import json
import os
from pathlib import Path

from app.regular_campaigns import reports
from .us5_fixture import run_pilot, synthetic_case
from app.regular_campaigns.ledger import hold, join_verified, reused
from app.regular_campaigns.models import Claim
from .us3_fixture import SimulatedCrash
import pytest


def test_weighting_shared_pass_in_only_one_shortlist():
    roster = {
        "shared": {"A": ("RECEIVED", "r"), "B": ("RECEIVED", "r")},
        "extra": {"A": ("RECEIVED", "x")},
        "old": {"B": ("REUSED", "saved")},
        "pending": {"B": ("HELD", None)},
        "reject": {"B": ("RELEASED", "negative")},
    }
    received = reports.weights(roster, {"A": ["shared"], "B": ["old"]})
    assert received["A"] == {"fresh_credit": 1.5, "pass_credit": 0.5}
    assert received["B"] == {"fresh_credit": 0.5, "pass_credit": 0}
    assert reports.weights({}, {})["A"]["fresh_credit"] == 0


def test_late_join_needs_exact_receipt_and_available_budget(durable_case):
    case = durable_case()
    case.plan()
    now = case.clock()
    with case.repo.write() as db:
        trial = case_trial(db, case.id)
        assert hold(db, case.id, case.owner, "A", "new", "pilot", total_cap=1, step_cap=1)
        assert not join_verified(db, campaign_id=case.id, owner=case.owner, arm="A", trial=trial,
                                 step="pilot", total_cap=1, step_cap=1)
        assert join_verified(db, campaign_id=case.id, owner=case.owner, arm="B", trial=trial,
                             step="pilot", total_cap=1, step_cap=1)
        claim = db.get(Claim, (case.id, "B", trial))
        assert claim.state == "HELD"
        reused(db, case.id, "A", "historic", "pilot", "saved")
        assert db.get(Claim, (case.id, "A", "historic")).state == "REUSED"


def test_twn_40_per_arm_70_physical_receipts(sessions, tmp_path, clock):
    case = synthetic_case(sessions, tmp_path, clock)
    result = run_pilot(case)
    assert result["comparison_available"], result["reasons"]
    assert result["physical_received"] == 70
    assert result["shared_received"] == 10
    assert result["duplicate_posts"] == result["physical_held"] == 0
    assert result["absolute_pass_unique"] == 1
    for arm in ("A", "B"):
        ledger = result["arms"][arm]
        assert ledger["received"] == 40
        funnel = ledger["funnel"]
        assert funnel["proposed"]["passed"] == funnel["guard"]["passed"] == 54
        assert funnel["guard"]["not_applicable"] == 0
        assert ledger["steps"]["pilot"]["received"] == 32
        assert ledger["steps"]["robustness"]["received"] == 8
        assert ledger["fresh_credit"] == 35
        assert ledger["absolute_pass"] == 1 and ledger["pass_credit"] == 0.5
        assert ledger["pass_per_40"] == 40 * 0.5 / 35
    outcome = result["arms"]["A"]["outcomes"][0]
    dossier = case.service.dossier("TWN", case.id, outcome["dossier_id"])
    assert dossier["overview"]["brain_url"] is None
    assert any(row["event"] in {"guard · PASS", "guard · WARN"} for row in dossier["observations"])
    assert all(row["arm"] == "A" for row in dossier["observations"])
    assert result["delta"] == 0
    assert case.count("POST") == 9 and case.count("SUBMIT") == 0
    assert case.service.report("TWN", case.id) == result
    if output := os.getenv("CAMPAIGN029_EVIDENCE"):
        (Path(output) / "twn40-comparison.json").write_text(json.dumps({
            "report": result, "groups": case.jobs(), "fixture_calls": {key: case.count(key)
                       for key in ("POST", "GET", "CHECK", "SUBMIT")},
        }, indent=2), encoding="utf-8")


def test_ab_recovers_first_physical_group_without_reposting(sessions, tmp_path, clock):
    case = synthetic_case(sessions, tmp_path, clock)
    case.worker.advance("TWN", case.id)
    job = next(item for item in case.jobs() if item["arm"] == "A")
    case.approve("DISPATCH", job=job)
    case.cut = "after_post"
    with pytest.raises(SimulatedCrash):
        case.worker.tick("TWN", case.id, job["id"])
    case.restart()
    case.worker.tick("TWN", case.id, job["id"])
    saved = next(item for item in case.jobs() if item["id"] == job["id"])
    assert saved["status"] == "RECONCILE_REQUIRED"
    assert case.count("POST") == 1
    assert case.service.report("TWN", case.id)["physical_received"] == 0
    case.approve("RECONCILE_READ", job=saved)
    saved = next(item for item in case.jobs() if item["id"] == job["id"])
    case.command("reconcile", {"job_id": saved["id"], "job_revision": saved["revision"]})
    result = run_pilot(case)
    assert result["physical_received"] == 70
    assert case.count("POST") == 9 and result["duplicate_posts"] == 0


def case_trial(db, campaign_id):
    from sqlalchemy import select
    return db.scalar(select(Claim.trial).where(Claim.campaign_id == campaign_id))
