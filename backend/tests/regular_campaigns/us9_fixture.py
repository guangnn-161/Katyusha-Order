"""Seed two scoped ledgers with duplicated source evidence and a separate 027 job."""
from datetime import timedelta
from uuid import uuid4

from app.ops_center.jobs import BoundaryState, JobCenter, Receipt, Scope
from app.regular_campaigns import dossier, events, groups, ledger, locks
from app.regular_campaigns.models import Campaign, CampaignRun
from .us3_fixture import Case


def _group(db, campaign, row, arms, clock, receipt):
    for arm in arms:
        assert ledger.hold(db, campaign.id, campaign.owner, arm, row.trial, "pilot", total_cap=40, step_cap=10)
    dispatch = groups.register(db, campaign, "pilot", [row.trial], clock())
    groups.observe_child(db, dispatch, row.trial, receipt)
    return dispatch


def _independent(sessions, owner, clock):
    center = JobCenter(sessions, clock=clock)
    scope = Scope(owner, "TWN", owner, "SERVICE")
    row = center.create_job(scope, source_branch="RESCUE_TUNER", source_ref="independent-026",
        source_attempt_key="independent-026", action="SIMULATE", target_ref="fixture-alpha",
        plan_revision=1, plan_hash="a"*64, manifest={"budget_key": "fixture-independent", "source_send_cap": 1, "payload": {}})
    state = BoundaryState(owner, "TWN", "g1", 1, "a"*64, True, source_send_cap=1)
    approved = center.confirm_job(scope, row["id"], row["revision"], state=state, expires_at=clock()+timedelta(minutes=5),
                                  allowed_operations=["DISPATCH"], approved_send_cap=1)
    seal = approved["approval"]["confirmation_id"]
    verify = lambda _db, _job: state
    lease = center.reserve_job(scope, row["id"], approved["revision"], confirmation_id=seal, verify=verify)
    revision = center.start_post(scope, row["id"], lease, seal, {}, verify, source_branch="RESCUE_TUNER")
    center.record_response(scope, row["id"], lease, revision, receipt=Receipt("/simulations/fixture-independent"))
    return row["id"]


def audit_case(sessions, tmp_path, clock, *, many=False):
    case = Case(sessions, tmp_path, clock, auto=True, draft_override={"overfit": True})
    second = Case(sessions, tmp_path, clock, auto=True)
    settings = case.sources.profiles["twn-d1"]["settings"]
    with case.repo.write() as db:
        campaign = db.get(Campaign, case.id)
        campaign.draft = {**campaign.draft, "mode": "AB"}
        original = dossier.ensure(db, campaign, {"candidate_id": "root-1", "expression": "-rank(close)",
            "settings": settings}, clock(), role="PRIMARY", source="fixture", arm="A")
        dossier.ensure(db, campaign, {"candidate_id": "root-1", "expression": "-rank(close)",
            "settings": settings}, clock(), role="PRIMARY", source="fixture", arm="B")
        candidate = dossier.ensure(db, campaign, {"candidate_id": "repair-1", "parent": "root-1",
            "expression": original.expression, "settings": {**settings, "decay": 12}},
            clock(), role="REPAIR", source="fixture", arm="A")
        dossier.ensure(db, campaign, {"candidate_id": "repair-unknown", "parent": "root-1",
            "expression": original.expression, "settings": {**settings, "decay": 13}},
            clock(), role="REPAIR", source="fixture", arm="A")
        for subject, fitness in ((original, 0.9), (candidate, 0.8)):
            evidence = case.fixture.eval_candidate({"expression": "rank(volume)", "settings": settings})["train"]
            evidence["metrics"] = {**evidence["metrics"], "fitness": fitness}
            assert dossier.observe_measurement(db, campaign, subject, evidence, phase="TRAIN",
                                                sources=case.fixture.sources, now=clock())
        if many:
            for index in range(52):
                dossier.ensure(db, campaign,
                               {"candidate_id": f"extra-{index}", "expression": f"ts_mean(open,{index + 5})",
                                "settings": settings}, clock(), role="PRIMARY", source="fixture", arm="A")
        job = _group(db, campaign, original, ("A", "B"), clock, "secret-fixture-receipt")
        events.record(db, campaign.id, "ladder-fixture", clock(), step="ladder", status="FAIL",
                      arm="A", candidate=original.id, job=job.job_id, phase="TRAIN",
                      reason="Authorization: Bearer fixture-bearer-secret")
        locked = locks.close(db, campaign, {"A": ["root-1"], "B": []}, {"A": {}, "B": {}}, clock())
        campaign.state = "COMPLETED"
        campaign.result = {"source": "SYNTHETIC_FIXTURE", "locked": locked.digest, "shortlist": [], "guard": [],
                           "budget": {"received": 1, "held": 0, "reused": 0, "steps": {"pilot": 1}}}
        frozen = db.get(CampaignRun, case.id)
        frozen.pool = {**frozen.pool, "proposal_pool": {"external_costs": [
            {"record_ref": "fixture-generation-1", "provider": "fixture", "charged": "1.25", "unit": "USD"},
            {"provider": "fixture", "charged": "9.99", "unit": "USD"}
        ]}}
        other_owned = db.get(Campaign, second.id)
        duplicate = dossier.ensure(db, other_owned, {"candidate_id": "second", "expression": original.expression,
            "settings": settings}, clock(), role="PRIMARY", source="fixture")
        fresh = dossier.ensure(db, other_owned, {"candidate_id": "third", "expression": "rank(open)",
            "settings": settings}, clock(), role="PRIMARY", source="fixture")
        _group(db, other_owned, duplicate, ("SINGLE",), clock, "secret-fixture-receipt")
        _group(db, other_owned, fresh, ("SINGLE",), clock, "fixture-new-receipt")
        other_owned.state = "COMPLETED"
        foreign = str(uuid4())
        db.add(Campaign(id=foreign, owner="another-fixture-owner", region="TWN", revision=1,
                        state="COMPLETED", stop_mode="NONE", draft={"mode": "SINGLE"}))
    independent = _independent(sessions, case.owner, clock)
    return case, second.id, foreign, independent
