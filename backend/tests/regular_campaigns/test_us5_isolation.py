
from dataclasses import replace

from app.regular_campaigns import arms, locks
from app.regular_campaigns.models import Campaign, ComparisonLock, ComparisonRound
from .us5_fixture import B_ONLY, run_pilot, synthetic_case


def test_predecision_projection_rejects_aggregate_and_final_coverage():
    days = ["2020-01-02", "2020-01-03"]
    clean = dict(source="FIXTURE", phase="TRAIN", dates=days, period=days, metrics={"fitness": 1.5},
                 pnl_points=[[day, 1.2] for day in days])
    base = {"train": clean, "validation": {}, "final": {"secret": 100}, "aggregate": {"score": 100}}
    assert arms.phase_evidence(base, "train", days) == arms.phase_evidence(
        {**base, "final": {"secret": -100}, "whole_is": {"sharpe": -999}}, "train", days)
    assert arms.phase_evidence({"train": {**clean, "dates": [*days, "2022-01-01"]}}, "train", days) is None
    assert arms.phase_evidence({"train": {**clean, "aggregate": True}}, "train", days) is None
    assert arms.phase_evidence({"train": {**clean, "pnl_points": [["2022-01-01", 2]]}}, "train", days) is None


def test_frozen_policy_ignores_other_arm_and_unscoped_priors():
    profile = {"periods": {"train": ["2020-01-02", "2020-01-03"]}, "settings": {"region": "TWN"}}
    pool = {"expressions": ["rank(close)", "rank(open)"], "comparison": {
        "a_order": ["rank(close)", "rank(open)"],
        "train_priorities": {"rank(open)": {"score": 2, "source": "saved_train", "dates": profile["periods"]["train"]}},
        "full_is": {"rank(close)": 100}, "cached_b": {"rank(close)": 99},
    }}
    snap = arms.freeze(profile, pool, {})
    changed = arms.freeze(profile, {**pool, "comparison": {**pool["comparison"],
        "full_is": {"rank(open)": -100}, "cached_b": {"rank(open)": -99}}}, {})
    assert snap == changed
    assert arms.order("A", snap)[0] == "rank(close)"
    assert arms.order("B", snap)[0] == "rank(open)"


def test_swapping_final_keeps_rounds_and_joint_shortlist(sessions, tmp_path, clock):
    original = synthetic_case(sessions, tmp_path, clock, multiplier=1)
    baseline = run_pilot(original)
    flipped = synthetic_case(sessions, tmp_path, clock, multiplier=-1)
    replay = run_pilot(flipped)
    with original.repo.sessions() as db:
        first = db.get(ComparisonLock, original.id)
        other = db.get(ComparisonLock, flipped.id)
        assert first.bundle == other.bundle and first.digest == other.digest
        for stage in ("pilot", "rescue", "robustness"):
            a = db.get(ComparisonRound, (original.id, stage))
            b = db.get(ComparisonRound, (flipped.id, stage))
            assert a.plans == b.plans
    assert baseline["arms"]["A"]["absolute_pass"] == replay["arms"]["A"]["absolute_pass"]
    assert baseline["delta"] == replay["delta"] == 0
    assert baseline["final"]["arms"]["A"]["sharpe"] == -replay["final"]["arms"]["A"]["sharpe"]


def test_private_b_evidence_and_reversed_receipts_keep_a_plan(sessions, tmp_path, clock, monkeypatch):
    original = synthetic_case(sessions, tmp_path, clock)
    baseline = run_pilot(original)
    changed = synthetic_case(sessions, tmp_path, clock)
    evaluate = changed.fixture.eval_candidate
    read = changed.gate.read

    def private_b(candidate, **options):
        evidence = evaluate(candidate, **options)
        if candidate["expression"] == B_ONLY[0]:
            for phase in ("train", "validation"):
                evidence[phase]["metrics"]["fitness"] = 0.01
        return evidence

    def reverse_children(*args, **options):
        reply = read(*args, **options)
        return replace(reply, children=tuple(reversed(reply.children)))

    monkeypatch.setattr(changed.fixture, "eval_candidate", private_b)
    monkeypatch.setattr(changed.gate, "read", reverse_children)
    replay = run_pilot(changed)
    with original.repo.sessions() as db:
        first = db.get(ComparisonLock, original.id)
        other = db.get(ComparisonLock, changed.id)
        assert first.bundle["audits"]["A"] == other.bundle["audits"]["A"]
        assert first.bundle["shortlists"]["B"] != other.bundle["shortlists"]["B"]
        for stage in ("pilot", "rescue", "robustness"):
            a = db.get(ComparisonRound, (original.id, stage))
            b = db.get(ComparisonRound, (changed.id, stage))
            assert a.plans["A"] == b.plans["A"]
    assert baseline["arms"]["A"]["absolute_pass"] == replay["arms"]["A"]["absolute_pass"]


def test_joint_lock_requires_both_arms_even_when_one_empty(durable_case):
    case = durable_case()
    with case.repo.write() as db:
        campaign = db.get(Campaign, case.id)
        campaign.draft = {**campaign.draft, "mode": "AB"}
        assert not locks.visible(db, campaign.id, "A")
        assert not locks.visible(db, campaign.id, "B")
        locks.close(db, campaign, {"A": [], "B": []}, {"A": [], "B": []}, case.clock())
        assert locks.visible(db, campaign.id, "A") and locks.visible(db, campaign.id, "B")
