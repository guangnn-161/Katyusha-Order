
import pytest

from app.heuristics.dossier import evaluate_recheck_eligibility, DossierValidationError
from app.regular_campaigns import correlation, dossier, events


def checks(**overrides):
    mapping = dict(LOW_SHARPE="PASS", LOW_FITNESS="WARNING", LOW_TURNOVER="PASS", HIGH_TURNOVER="PASS",
                   CONCENTRATED_WEIGHT="PASS", LOW_SUB_UNIVERSE_SHARPE="PASS", PROD_CORRELATION="ERROR")
    mapping.update(overrides)
    return [{"name": k, "status": v, "value": 0 if k == "SELF_CORRELATION" and v == "PASS" else None}
            for k, v in mapping.items() if v is not None]


def test_only_missing_pending_or_error_can_be_rechecked():
    assert set(evaluate_recheck_eligibility("FixtureA1", checks())) == {"SELF_CORRELATION", "PROD_CORRELATION"}
    assert evaluate_recheck_eligibility("FixtureA1", checks(SELF_CORRELATION="PASS")) == ["PROD_CORRELATION"]
    for candidate in (checks(LOW_FITNESS=None), checks(LOW_FITNESS="FAIL"), checks(LOW_FITNESS="ERROR")):
        with pytest.raises(DossierValidationError):
            evaluate_recheck_eligibility("FixtureA1", candidate)


def test_shared_queue_deduplicates_two_labs(durable_case):
    case = durable_case()
    with case.repo.write() as db:
        first = correlation.enqueue(db, case.owner, "TWN", "fixture-alpha", "SELF",
                                    source="STAGED_SIMULATION", reference="candidate-1", now=case.clock())
        other = correlation.enqueue(db, case.owner, "TWN", "fixture-alpha", "SELF",
                                    source="HEURISTICS", reference="dossier-1", now=case.clock())
        distinct = correlation.enqueue(db, case.owner, "TWN", "fixture-alpha", "PRODUCTION",
                                       source="HEURISTICS", reference="dossier-1", now=case.clock())
        assert first["id"] == other["id"] != distinct["id"]
        assert not first["deduplicated"] and other["deduplicated"]


def test_dossier_reads_the_shared_queue_after_reopen(durable_case, monkeypatch):
    from app.heuristics import dossier as lab
    from app.modules.heuristics.contracts import QueueListResponse, RecheckAcceptedResponse
    from app.regular_campaigns import schema
    from app.db.models import OpsCorrelationQueueItem
    from sqlalchemy import select

    case = durable_case()
    monkeypatch.setattr(schema, "schema_ready", lambda *_: True)
    alpha = "FixtureA1"
    library = [dict(alpha_id=alpha, alpha_type="REGULAR", expression="rank(close)", source="simulation",
                    settings={"region": "TWN", "delay": 1, "universe": "TOP500"}, checks=checks())]
    with case.repo.write() as db:
        result = lab.request_correlation_recheck(db, case.owner, alpha, library_rows=library)
        RecheckAcceptedResponse.model_validate(result)
        ids = {item["queue_id"] for item in result["items"]}
        assert len(ids) == 2
    with case.repo.write() as db:
        rows = list(db.scalars(select(OpsCorrelationQueueItem)))
        assert {row.id for row in rows} == ids
        rows[0].status, rows[0].holds_slot = "RECONCILE_REQUIRED", True
    with case.repo.write() as db:
        again = lab.request_correlation_recheck(db, case.owner, alpha, library_rows=library)
        RecheckAcceptedResponse.model_validate(again)
        assert again["queued_checks"] == []
        assert {item["queue_id"] for item in again["items"]} == ids
        items = QueueListResponse.model_validate(lab.list_recheck_queue(db, case.owner)).items
        assert {item.queue_id for item in items} == ids
        assert {item.status for item in items} == {"queued", "reconcile_required"}
        assert lab.list_recheck_queue(db, "another-owner")["items"] == []
        assert all(item.attempts == 0 for item in items)


def test_legacy_running_and_pp_reservation_share_the_account_slot(durable_case):
    from datetime import timedelta
    from app.db.models import CorrelationRecheckJob, OpsCorrelationQueueItem, OpsDurableJob
    from app.ops_center import jobs
    from app.ops_center.service import JobTransaction
    from uuid import uuid4

    case = durable_case()
    with case.repo.write() as db:
        now = case.clock()
        legacy = CorrelationRecheckJob(id="older-022", account_id=case.owner, dossier_key="legacy-alpha",
                                      alpha_id="alpha1", check_type="SELF_CORR", status="RUNNING",
                                      retry_at=None, lease_until=jobs._utc(now) - timedelta(minutes=1),
                                      requested_at=jobs._utc(now), updated_at=jobs._utc(now))
        db.add(legacy)
        db.flush()
        same = correlation.enqueue(db, case.owner, "TWN", "alpha1", "SELF",
                                   source="STAGED_SIMULATION", reference="candidate1", now=now)
        assert same["source"] == "LEGACY_022" and same["id"] == legacy.id
        assert not correlation.legacy_can_dispatch(db, case.owner, legacy, now)
        scope = jobs.Scope(case.owner, "TWN", case.owner, "SERVICE")
        center = JobTransaction(db, now)

        def queue(check, branch, alpha):
            aid = str(uuid4())
            return center.enqueue(scope, alpha_id=alpha, check_kind=check, subject={},
                requester={"source_branch": branch, "source_ref": aid},
                attempt={"source_branch": branch, "source_ref": aid, "source_attempt_key": aid,
                         "action": "CORRELATION", "target_ref": alpha, "plan_revision": 1, "plan_hash": "a" * 64,
                         "manifest": {"budget_key": aid, "source_send_cap": 1, "payload": {"alpha": alpha}}})["item"]

        pp = queue("PP", "HEURISTICS", "pp-alpha")
        with pytest.raises(jobs.JobCenterError, match="older correlation"):
            center.claim_next(scope, pp["id"], pp["revision"], None, lambda *_: None)
        legacy.status = "SUCCEEDED"
        db.flush()
        job = db.get(OpsDurableJob, pp["job_id"])
        state = jobs.BoundaryState(case.owner, "TWN", "g1", 1, "a"*64, True, source_send_cap=1)
        center.confirm_job(scope, job.id, job.revision, state=state, expires_at=now+timedelta(minutes=5),
                           allowed_operations=["DISPATCH"], approved_send_cap=1)
        db.flush()
        center.claim_next(scope, pp["id"], pp["revision"], job.confirmation_id, lambda *_: state)
        assert db.scalar(jobs._scoped(OpsCorrelationQueueItem, scope).where(
            OpsCorrelationQueueItem.holds_slot.is_(True))).check_kind == "PP"
        shared = correlation.enqueue(db, case.owner, "TWN", "alpha1", "SELF",
                                     source="STAGED_SIMULATION", reference="candidate1", now=now)
        item = jobs._row(db, OpsCorrelationQueueItem, scope, shared["id"])
        with pytest.raises(jobs.JobCenterError, match="account slot"):
            center.claim_next(scope, item.id, item.revision, None, lambda *_: None)


def test_recheck_result_merges_zero_and_keeps_other_check(durable_case, monkeypatch):
    from datetime import timedelta
    from app.db.models import OpsCorrelationQueueItem, OpsDurableJob
    from app.ops_center import jobs
    from app.ops_center.service import JobTransaction
    from app.regular_campaigns.scope import checked

    case = durable_case()
    monkeypatch.setattr(correlation, "schema_ready", lambda *_: True)
    case.plan()
    with case.repo.write() as db:
        campaign = case.repo.find(db, checked(case.repo.identity, "TWN"), "TWN", case.id)
        proposal = {"candidate_id": "candidate1", "expression": "rank(close)",
                    "settings": case.sources.profiles["twn-d1"]["settings"]}
        row = dossier.ensure(db, campaign, proposal, case.clock(), role="PRIMARY", source="fixture")
        dossier.bind(db, campaign, row, {"account": case.owner, "trial": row.trial,
                                         "alpha_id": "FixtureA1", "verified": True}, case.clock())
        events.record(db, campaign.id, "locked", case.clock(), step="shortlist", status="LOCKED", phase="LOCKED")
        dossier.observe(db, row, "NATIVE_CHECK", now=case.clock(), phase="FINAL", source="fixture",
                        checks=checks(SELF_CORRELATION="ERROR", PROD_CORRELATION="PASS"))
        candidate_id = row.id
    args = ("TWN", "recheck", case.view()["revision"], case.id, {"candidate_id": candidate_id, "kinds": ["SELF"]})
    queued = case.service.rechecks(*args)
    assert case.service.rechecks(*args) == queued
    with case.repo.write() as db:
        proof = {"verified": True, "alpha_id": "FixtureA1", "check_kind": "SELF",
                 "check": {"name": "SELF_CORRELATION", "status": "PASS", "value": 0}}
        item = jobs._row(db, OpsCorrelationQueueItem, jobs.Scope(case.owner, "TWN", case.owner, "SERVICE"),
                         queued["items"][0]["id"])
        job = db.get(OpsDurableJob, item.job_id)
        from app.regular_campaigns.approvals import manifest_of

        scope = jobs.Scope(case.owner, "TWN", case.owner, "SERVICE")
        center = JobTransaction(db, case.clock())
        state = jobs.BoundaryState(case.owner, "TWN", "g1", 1, job.plan_hash, True, source_send_cap=1)
        center.confirm_job(scope, job.id, job.revision, state=state, expires_at=case.clock()+timedelta(minutes=5),
                           allowed_operations=["DISPATCH"], approved_send_cap=1)
        lease = center.claim_next(scope, item.id, item.revision, job.confirmation_id, lambda *_: state)
        revision = center.start_post(scope, job.id, lease["owner_token"], job.confirmation_id,
                                     manifest_of(job)["payload"], lambda *_: state, source_branch=job.source_branch)
        center.record_response(scope, job.id, lease["owner_token"], revision,
                               receipt=jobs.Receipt("/alphas/FixtureA1/correlations/self"))
        center.settle_queue(scope, item.id, item.revision, "BRAIN_RELEASED",
                            reason="fixture settled", proof=jobs.Settlement(job.id, "BRAIN_RELEASED", proof))
        correlation.record_settlement(db, case.owner, "TWN", "FixtureA1", "SELF", proof, job.id, case.clock())
    view = case.service.dossier("TWN", case.id, candidate_id)
    saved = {check["name"]: check for check in view["checks"]}
    assert saved["SELF_CORRELATION"]["value"] == 0
    assert saved["PROD_CORRELATION"]["status"] == "PASS"
    assert view["rechecks"]["available"] == []
    assert len([row for row in view["observations"] if row["event"] == "CORRELATION_CHECK"]) == 1
