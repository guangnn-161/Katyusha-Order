"""Spec 027 T011 durable jobs and account-wide correlation acceptance."""

import json
from collections import deque
from datetime import timedelta
from email.utils import format_datetime
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.db import models as M
from app.ops_center.jobs import DispatchContext, JobCenter, JobCenterError, Receipt, Settlement, response_receipt

from test_ops_center_027 import (
    A, B, EUR, NOW, USA, cmd, iso, job_attempt, migrated_db, offline, osm_snapshot, scenario,
)

QUEUE = "/correlation-queue"
BRANCHES = [
    ("MEMETIC", A, USA, "SIMULATE", "/simulations/native-memetic"),
    ("EVOLUTION", A, EUR, "SIMULATE", "/simulations/native-evolution"),
    ("HEURISTICS", A, USA, "SIMULATE", "/simulations/native-heuristics"),
    ("OSMOSIS", B, EUR, "APPLY", "/alphas/native-osmosis"),
    ("SUBMISSION_HUB", B, USA, "SUBMIT", "/alphas/native-submission/submit"),
    ("RESCUE_TUNER", B, EUR, "SIMULATE", "/simulations/native-rescue"),
]


class Interrupted(BaseException):
    """Loss of the worker process before its first-response callback."""


class ScriptedNative:
    def __init__(self, scenario):
        self.s = scenario
        self.responses = deque()
        self.sends, self.reads = [], []

    def send(self, row, attempt, response):
        self.responses.append(response)
        context = worker_context(self.s, row)

        def post():
            with self.s.sessions() as db:
                saved = db.get(M.OpsDurableJob, row["id"])
                assert saved.status == "POSTING"
                assert saved.post_intent_at is not None and saved.sends_used == 1
                assert saved.receipt_ref is None
                intent = db.scalar(select(M.OpsCenterAuditEvent).where(
                    M.OpsCenterAuditEvent.job_id == saved.id, M.OpsCenterAuditEvent.reason == "POST_INTENT",
                ))
                assert intent is not None and json.loads(intent.evidence_json)["revision"] == saved.revision
                self.sends.append((saved.id, saved.revision))
            outcome = self.responses.popleft()
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        return context, context.send(attempt["source_branch"], attempt["manifest"]["payload"], post)

    def poll(self, row, path, *, operation="TRACK_RECEIPT"):
        def read(receipt, timeout):
            with self.s.sessions() as db:
                saved = db.get(M.OpsDurableJob, row["id"])
                assert saved.status == ("POLLING" if operation == "TRACK_RECEIPT" else "RECONCILE_REQUIRED")
                assert saved.receipt_ref == path == receipt
                if path is not None:
                    assert saved.receipt_hash and saved.receipt_at >= saved.post_intent_at
                assert 0 < timeout <= 120
            self.reads.append((row["id"], receipt))
            return {"status": "VERIFIED"}

        return worker_context(self.s, row).read(row["source_branch"], read, operation=operation)


def worker_context(s, row):
    with s.sessions() as db:
        saved = db.get(M.OpsDurableJob, row["id"])
        assert saved.owner_token and saved.confirmation_id
        return DispatchContext(s.center, s.scope(), saved.id, saved.owner_token, saved.confirmation_id, s.boundary)


def create_job(s, branch="MEMETIC", *, identifier="offline-job", action="SIMULATE"):
    scope_key = f"{s.state.region}/D1" if branch == "OSMOSIS" else None
    if scope_key:
        with s.engine.begin() as db:
            osm_snapshot(db.connection.driver_connection, s.state.account, s.state.region)
    attempt = job_attempt(identifier, branch=branch, action=action, scope_key=scope_key)
    source = s.save(branch, identifier, attempt=attempt)
    row = s.post("/jobs", cmd(region=s.state.region, source_branch=branch, source_ref=source,
                              action=action, **({"scope_key": scope_key} if scope_key else {})))
    assert (row["status"], row["revision"], row["brain_calls"]) == ("QUEUED", 1, 0)
    return row, attempt


def job_path(row):
    return f"/jobs/{row['id']}"


def approval(s, row, *, operations=("DISPATCH", "TRACK_RECEIPT", "RECONCILE_READ"), seconds=600, **changes):
    return dict(plan_revision=row["plan_revision"], plan_hash=row["plan_hash"], target_ref=row["target_ref"],
                operation=list(operations), expires_at=iso(s.state.now + timedelta(seconds=seconds)),
                acknowledged_warning_ids=[], approved_send_cap=2 if "DISPATCH" in operations else 0) | changes


def transition(s, row, action, *, status=200, code=None, revision=None, **fields):
    body = cmd(row["revision"] if revision is None else revision, region=s.state.region, action=action, **fields)
    return s.post(job_path(row) + "/transition", body, status=status, code=code)


def confirm(s, row, **options):
    return transition(s, row, "CONFIRM", approval=approval(s, row, **options))


def admit(s, row, action="DISPATCH", **changes):
    fields = {"confirmation_id": row["approval"]["confirmation_id"]} if row["approval"] else {}
    return transition(s, row, action, **(fields | changes))


def reconcile(s, row, mode, evidence=(), *, status=200, code=None, **fields):
    return s.post(job_path(row) + "/reconcile",
                  cmd(row["revision"], region=s.state.region, mode=mode, reason="Verified offline decision",
                      evidence_refs=list(evidence), **fields), status=status, code=code)


def proof_ref(s, row, disposition, *, kind="JOB_EVIDENCE", **facts):
    return s.save(kind, f"{disposition}-{row['id']}", job_id=row["id"], **facts,
                  settlement=Settlement(row["id"], disposition, {"source": "scripted native evidence"}))


def restart(s):
    s.center = JobCenter(s.sessions, clock=lambda: s.state.now)
    s.state.now += timedelta(seconds=121)


@pytest.mark.parametrize("branch,account,region,action,location", BRANCHES)
def test_six_source_branches_resume_durable_receipt(scenario, branch, account, region, action, location):
    s = scenario
    s.state.account, s.state.region = account, region
    native = ScriptedNative(s)
    row, attempt = create_job(s, branch, action=action)
    approved = confirm(s, row)
    confirmation = approved["approval"]["confirmation_id"]
    admitted = admit(s, approved, status=202)
    assert (admitted["job_id"], admitted["admitted_revision"], admitted["brain_calls"]) == (
        row["id"], approved["revision"] + 1, 0,
    )
    assert "owner_token" not in admitted and "receipt" not in admitted
    pointer = "https://api.worldquantbrain.com" + location
    native_response = {"status_code": 201, "headers": {"Location": pointer}, "token": "private-script-token"}
    context, response = native.send(row, attempt, native_response)
    saved = s.get(job_path(row))
    receipt = saved["receipt"]
    assert (saved["status"], saved["budget"]["used"], receipt["source"]) == ("RECEIPT_KNOWN", 1, branch)
    assert set(receipt) == {"id", "received_at", "source", "status"}
    assert len(receipt["id"]) == 64 and receipt["received_at"] == iso(NOW)
    serialized = json.dumps(saved)
    for private in (pointer, location, "private-script-token", context.owner_token, s.state.generation):
        assert private not in serialized

    _, posting = native.sends[0]
    duplicate = s.center.record_response(s.scope(), row["id"], context.owner_token, posting,
                                         receipt=response_receipt(response))
    assert duplicate["revision"] == saved["revision"] and duplicate["receipt"]["id"] == receipt["id"]
    with pytest.raises(JobCenterError) as conflict:
        s.center.record_response(s.scope(), row["id"], context.owner_token, posting,
                                 receipt=Receipt("different-receipt", location=False))
    assert conflict.value.code == "HASH_MISMATCH"

    s.state.account = B if account == A else A
    s.get(job_path(row), status=404, code="NOT_FOUND")
    assert s.get("/jobs")["items"] == []
    s.state.account, s.state.region = account, EUR if region == USA else USA
    s.get(job_path(row), status=404, code="NOT_FOUND")
    s.state.region = region
    assert [job["id"] for job in s.get("/jobs")["items"]] == [row["id"]]

    restart(s)
    recovered = s.center.recover_job(s.scope(), row["id"], saved["revision"])
    assert recovered["status"] == "RECEIPT_KNOWN" and recovered["receipt"]["id"] == receipt["id"]
    assert recovered["monitoring_status"] == "PAUSED"
    admit(s, recovered, "TRACK_RECEIPT", status=202)
    assert native.poll(row, location) == {"status": "VERIFIED"}
    assert native.sends == [(row["id"], posting)] and native.reads == [(row["id"], location)]
    assert s.get(job_path(row))["approval"]["confirmation_id"] == confirmation
    events = s.get("/history", params={"region": region, "event_type": "JOB_TRANSITION"})["items"]
    assert sum(event["reason"] == "RECEIPT_PERSISTED" for event in events) == 1


def test_confirmation_and_worker_fences_prevent_unapproved_sends(scenario):
    s = scenario
    row, attempt = create_job(s)
    admit(s, row, status=409, code="CONFIRMATION_REQUIRED")
    transition(s, row, "CONFIRM", approval=approval(s, row, target_ref="other-alpha"),
               status=409, code="BASIS_CHANGED")
    first = confirm(s, row, seconds=10)
    transition(s, first, "DISPATCH", revision=row["revision"],
               confirmation_id=first["approval"]["confirmation_id"], status=409, code="REVISION_CONFLICT")
    second = confirm(s, first, seconds=10)
    admit(s, second, confirmation_id=first["approval"]["confirmation_id"],
          status=409, code="CONFIRMATION_REQUIRED")
    s.state.now += timedelta(seconds=10)
    assert s.get(job_path(row))["approval"]["status"] == "EXPIRED"
    admit(s, second, status=409, code="CONFIRMATION_REQUIRED")

    third = confirm(s, second)
    s.state.generation = "other-session"
    admit(s, third, status=401, code="AUTH_REQUIRED")
    s.state.generation = "offline-session"
    s.state.boundary_overrides = {"plan_revision": third["plan_revision"] + 1}
    admit(s, third, status=409, code="BASIS_CHANGED")
    s.state.boundary_overrides = {"source_send_cap": 0}
    admit(s, third, status=409, code="BUDGET_EXHAUSTED")
    s.state.boundary_overrides = {}
    s.state.gates_passed = False
    admit(s, third, status=409, code="PREFLIGHT_BLOCKED")
    s.state.gates_passed = True
    admitted = admit(s, third, status=202)
    context = worker_context(s, row)

    def forbidden_post():
        pytest.fail("A fenced or changed attempt reached its native write")

    with pytest.raises(JobCenterError) as changed:
        context.send("MEMETIC", {"target": "tampered"}, forbidden_post)
    assert changed.value.code == "BASIS_CHANGED"
    restart(s)
    with pytest.raises(JobCenterError) as expired:
        context.send("MEMETIC", attempt["manifest"]["payload"], forbidden_post)
    assert expired.value.code == "STATE_CONFLICT"
    recovered = s.center.recover_job(s.scope(), row["id"], admitted["admitted_revision"])
    assert (recovered["status"], recovered["budget"]["used"], recovered["receipt"]) == ("QUEUED", 0, None)
    admit(s, recovered, status=202)
    assert worker_context(s, row).owner_token != context.owner_token
    with pytest.raises(JobCenterError, match="no longer owns"):
        context.send("MEMETIC", attempt["manifest"]["payload"], forbidden_post)
    cancelled = s.post(job_path(row) + "/cancel",
                       cmd(s.get(job_path(row))["revision"], region=USA, reason="Cancel unsent job"), status=200)
    assert cancelled["status"] == "CANCELLED" and cancelled["budget"]["used"] == 0


@pytest.mark.parametrize("result", ["recover_receipt", "linked_retry"])
def test_interrupted_post_stays_charged_until_explicit_reconciliation(scenario, result):
    s = scenario
    native = ScriptedNative(s)
    row, attempt = create_job(s)
    approved = confirm(s, row)
    admit(s, approved, status=202)
    with pytest.raises(Interrupted):
        native.send(row, attempt, Interrupted())
    _, revision = native.sends[0]
    assert s.get(job_path(row))["status"] == "POSTING"
    restart(s)
    s.center.recover_job(s.scope(), row["id"], revision)
    ambiguous = s.get(job_path(row))
    assert (ambiguous["status"], ambiguous["budget"], ambiguous["receipt"]) == (
        "RECONCILE_REQUIRED", {"cap": 1, "used": 1, "remaining": 0}, None,
    )
    assert reconcile(s, ambiguous, "LOCAL_EVIDENCE") == ambiguous
    s.post(job_path(row) + "/cancel", cmd(ambiguous["revision"], region=USA, reason="No conclusive match"),
           status=409, code="RECONCILE_REQUIRED")
    retry = s.save("JOB_EVIDENCE", "next-attempt", job_id=row["id"], retry={"source_attempt_key": "verified-retry"})
    reconcile(s, ambiguous, "RETRY", [retry], approval=approval(s, ambiguous),
              status=409, code="RECONCILE_REQUIRED")
    reconcile(s, ambiguous, "AUTHORIZED_READ", status=409, code="CONFIRMATION_REQUIRED")
    reconcile(s, ambiguous, "AUTHORIZED_READ", confirmation_id=approved["approval"]["confirmation_id"], status=202)
    assert native.poll(row, None, operation="RECONCILE_READ") == {"status": "VERIFIED"}
    paused = transition(s, s.get(job_path(row)), "PAUSE_TRACKING")
    assert (paused["status"], paused["monitoring_status"]) == ("RECONCILE_REQUIRED", "PAUSED")

    if result == "recover_receipt":
        recovered = proof_ref(s, row, "RECEIPT_RECOVERED", receipt=Receipt("/simulations/recovered"))
        known = reconcile(s, paused, "LOCAL_EVIDENCE", [recovered])
        assert (known["id"], known["status"], known["budget"]["used"]) == (row["id"], "RECEIPT_KNOWN", 1)
        assert known["receipt"]["id"]
        final = proof_ref(s, row, "EVIDENCE_COMPLETE", checkpoint={"native_result": "verified"})
        reconcile(s, known, "CLOSE_SETTLED", [final], status=409, code="STATE_CONFLICT")
        settlement = proof_ref(s, row, "COMPLETED", checkpoint={"native_result": "ready"})
        pending = reconcile(s, known, "CLOSE_SETTLED", [settlement])
        assert pending["status"] == "EVIDENCE_PENDING" and pending["evidence"]["settlement"]["disposition"] == "COMPLETED"
        reconcile(s, pending, "CLOSE_SETTLED", status=409, code="RECONCILE_REQUIRED")
        completed = reconcile(s, pending, "CLOSE_SETTLED", [final])
        assert completed["status"] == "COMPLETED" and completed["evidence"]["completion"]["source"]
    else:
        proof = proof_ref(s, row, "NOT_ACQUIRED")
        failed = reconcile(s, paused, "CLOSE_SETTLED", [proof])
        assert failed["status"] == "FAILED" and failed["budget"]["used"] == 1
        reconcile(s, failed, "RETRY", [retry], status=400, code="INVALID_INPUT")
        retried = reconcile(s, failed, "RETRY", [retry], approval=approval(s, failed), status=201)
        assert (retried["retry_of_job_id"], retried["attempt_no"], retried["status"]) == (row["id"], 2, "QUEUED")
        assert retried["approval"]["confirmation_id"] != approved["approval"]["confirmation_id"]
        assert retried["budget"]["used"] == 0
        assert s.get(job_path(row)) == failed
        assert len(s.get("/jobs")["items"]) == 2
    assert native.sends == [(row["id"], revision)]


def enqueue(s, identifier, kind, *, priority=1, branch="MEMETIC", alpha="shared-alpha", status=201):
    attempt = job_attempt(identifier, branch=branch, action="CHECK", target=alpha)
    source = s.save("CORRELATION_REQUEST", identifier, alpha_id=alpha, check_kind=kind, attempt=attempt,
                    requester={"source_ref": identifier, "source_branch": branch})
    response = s.post(QUEUE + "/enqueue", cmd(region=s.state.region, alpha_id=alpha, check_kind=kind,
                                             source_ref=source, priority=priority), status=status)
    assert response["brain_calls"] == 0 and response["acknowledged"] is True
    return response, attempt


def get_item(s, item):
    return s.get(f"{QUEUE}/{item['id']}")


def confirm_item(s, item, **options):
    return confirm(s, s.get(f"/jobs/{item['job_id']}"), **options)


def claim(s, item, job, *, status=202, code=None):
    return s.request("POST", QUEUE + "/claim-next", status=status, code=code,
                     json=cmd(item["revision"], region=s.state.region, candidate_id=item["id"],
                              confirmation_id=job["approval"]["confirmation_id"]))


def settle(s, item, disposition, evidence, *, status=200, code=None, **fields):
    return s.post(f"{QUEUE}/{item['id']}/settle",
                  cmd(item["revision"], region=s.state.region, disposition=disposition,
                      evidence_refs=list(evidence), reason="Verified correlation disposition", **fields),
                  status=status, code=code)


def test_ui_reads_hkg_for_a_verified_account_with_multiple_regions(scenario, monkeypatch):
    s = scenario
    hkg, kor = "HKG", "KOR"
    s.state.region = hkg
    hkg_job, _ = create_job(s, identifier="hkg-job")
    hkg_item = enqueue(s, "hkg-correlation", "PRODUCTION")[0]["item"]
    s.state.region = USA
    usa_job, _ = create_job(s, identifier="usa-job")
    usa_item = enqueue(s, "usa-correlation", "SELF")[0]["item"]
    s.state.account, s.state.region = B, hkg
    other_item = enqueue(s, "other-hkg-correlation", "PRODUCTION")[0]["item"]
    s.state.account, s.state.region = A, USA

    # An identity explicitly pinned to USA must continue to reject HKG.
    s.get("/jobs", params={"region": hkg}, status=401, code="AUTH_REQUIRED")
    M.SimResult.__table__.create(s.engine, checkfirst=True)
    with s.sessions.begin() as db:
        db.add_all([
            M.SimResult(alpha_id="owned-hkg-alpha", alpha_owner=A, region=hkg),
            M.SimResult(alpha_id="owned-usa-alpha", alpha_owner=A, region=USA),
            M.SimResult(alpha_id="other-hkg-alpha", alpha_owner=B, region=hkg),
            M.SimResult(alpha_id="other-kor-alpha", alpha_owner=B, region=kor),
        ])

    # The production browser identity verifies account and actor without a pinned region.
    actor = s.scope().actor_id
    monkeypatch.setattr(s.service, "_identity", lambda: (s.state.account, actor))
    scope = {"region": hkg}
    jobs = s.get("/jobs", params=scope)["items"]
    assert {row["id"] for row in jobs} == {hkg_job["id"], hkg_item["job_id"]}
    assert all(row["region"] == hkg for row in jobs)
    assert s.get(job_path(hkg_job), params=scope)["id"] == hkg_job["id"]

    items = s.get(QUEUE, params=scope)["items"]
    assert [item["id"] for item in items] == [hkg_item["id"]]
    assert s.get(f"{QUEUE}/{hkg_item['id']}", params=scope)["id"] == hkg_item["id"]

    for path in (job_path(usa_job), f"{QUEUE}/{usa_item['id']}", f"{QUEUE}/{other_item['id']}"):
        s.get(path, params=scope, status=404, code="NOT_FOUND")
    for path in ("/jobs", QUEUE):
        s.get(path, params={"region": kor}, status=403, code="SCOPE_UNAVAILABLE")

    s.post(job_path(hkg_job) + "/cancel",
           cmd(hkg_job["revision"], region=hkg, reason="Offline scope test"),
           status=401, code="AUTH_REQUIRED")
    assert s.get(job_path(hkg_job), params=scope)["status"] == "QUEUED"


def test_account_queue_priority_fifo_dedup_hidden_head_and_slot(scenario):
    s = scenario
    native = ScriptedNative(s)
    production = enqueue(s, "production", "PRODUCTION", priority=0)[0]["item"]
    first = enqueue(s, "self-first", "SELF", priority=2, branch="EVOLUTION")[0]["item"]
    duplicate = enqueue(s, "self-duplicate", "SELF", priority=0, branch="HEURISTICS", status=200)[0]
    assert duplicate["deduplicated"] and duplicate["item"]["id"] == first["id"]
    assert duplicate["item"]["priority"] == 2 and duplicate["item"]["position"] == 1
    assert [r["source_branch"] for r in duplicate["item"]["requesters"]] == ["EVOLUTION", "HEURISTICS"]
    prod_job, self_job = (confirm_item(s, item) for item in (production, first))

    s.state.region = EUR
    hidden = enqueue(s, "private-requester", "SELF", branch="RESCUE_TUNER", status=200)[0]
    assert hidden == {"acknowledged": True, "deduplicated": True, "brain_calls": 0}
    pp_result, pp_attempt = enqueue(s, "pp-eur", "PP", priority=2)
    pp = pp_result["item"]
    pp_job = confirm_item(s, pp)
    eur = s.get(QUEUE)
    assert [(i["check_kind"], i["position"]) for i in eur["items"]] == [("PP", 2)]
    assert eur["account_waiting"] == 3 and eur["account_slot"] == "FREE"
    blocked = claim(s, pp, pp_job, status=409, code="QUEUE_HEAD_CHANGED")
    for private in (first["id"], self_job["id"], "self-first", "USA"):
        assert private not in blocked.text
    s.get(f"{QUEUE}/{first['id']}", status=404, code="NOT_FOUND")

    s.state.region = USA
    assert [(i["id"], i["position"]) for i in s.get(QUEUE)["items"]] == [(first["id"], 1), (production["id"], 3)]
    claim(s, production, prod_job, status=409, code="QUEUE_HEAD_CHANGED")
    claim(s, first, self_job)
    processing = get_item(s, first)
    assert processing["holds_slot"] and processing["position"] is None
    claim(s, first, self_job, status=409, code="REVISION_CONFLICT")

    s.state.region = EUR
    claim(s, pp, pp_job, status=409, code="SCOPE_LOCKED")
    s.state.account = B
    separate = enqueue(s, "self-other-account", "SELF")[0]["item"]
    assert separate["id"] != first["id"] and separate["position"] == 1
    claim(s, separate, confirm_item(s, separate))
    assert s.get(QUEUE)["account_slot"] == "HELD"

    s.state.account, s.state.region = A, USA
    saved = s.sources[A, USA, "CORRELATION_REQUEST", "self-first"]["attempt"]
    native.send(self_job, saved, {"headers": {"Location": "/alphas/shared-alpha/correlations/self"}})
    processing = get_item(s, first)
    assert processing["status"] == "PROCESSING" and processing["receipt_history"] == [processing["receipt"]]
    joined = enqueue(s, "self-after-receipt", "SELF", branch="RESCUE_TUNER", status=200)[0]["item"]
    assert joined["id"] == first["id"] and joined["receipt"] == processing["receipt"]
    release = proof_ref(s, self_job, "BRAIN_RELEASED", kind="CORRELATION_EVIDENCE")
    settled = settle(s, processing, "BRAIN_RELEASED", [release])
    assert settled["item"]["status"] == "COMPLETED" and not settled["item"]["holds_slot"]
    assert settled["job"]["status"] == "EVIDENCE_PENDING"
    assert settled["item"]["receipt"]["id"] == processing["receipt"]["id"]

    s.state.region = EUR
    assert get_item(s, pp)["position"] == 1
    claim(s, pp, pp_job)
    native.send(pp_job, pp_attempt, {"headers": {"Location": "/alphas/shared-alpha/correlations/pp"}})
    assert len(native.sends) == 2


@pytest.mark.parametrize("invalid_header", [None, "tomorrow"])
def test_retry_after_maximum_and_indefinite_hold_require_verified_cas(scenario, invalid_header):
    s = scenario
    native = ScriptedNative(s)
    first_result, first_attempt = enqueue(s, "throttle-first", "PRODUCTION", priority=2)
    first = first_result["item"]
    first_job = confirm_item(s, first, seconds=900)
    claim(s, first, first_job)
    with pytest.raises(JobCenterError) as initial_429:
        native.send(first_job, first_attempt, {"status": 429, "headers": {"Retry-After": "90"}})
    assert initial_429.value.code == "RECONCILE_REQUIRED"
    ambiguous = get_item(s, first)
    assert ambiguous["holds_slot"] and ambiguous["status"] == "RECONCILE_REQUIRED"

    s.state.region = EUR
    second_result, second_attempt = enqueue(s, "throttle-second", "PP", priority=2)
    second = second_result["item"]
    second_job = confirm_item(s, second, seconds=900)
    s.state.now += timedelta(seconds=1, microseconds=500000)
    s.center = JobCenter(s.sessions, clock=lambda: s.state.now)
    stalled = claim(s, second, second_job, status=409, code="THROTTLED")
    deadline = NOW + timedelta(seconds=90)
    assert stalled.headers["Retry-After"] == "89"
    assert stalled.json()["error"]["details"] == {
        "retry_not_before": iso(deadline), "wait_seconds": 89, "hold_reason": "RETRY_AFTER",
    }
    assert s.get(QUEUE)["retry_not_before"] == iso(deadline)

    s.state.region = USA
    failed_proof = proof_ref(s, first_job, "TERMINAL_FAILED", kind="CORRELATION_EVIDENCE")
    closed = settle(s, ambiguous, "TERMINAL_FAILED", [failed_proof])["item"]
    assert not closed["holds_slot"] and closed["status"] == "FAILED"
    s.state.region, s.state.now = EUR, deadline
    claim(s, second, second_job)
    later = deadline + timedelta(seconds=180)
    native.send(second_job, second_attempt, {"status": 202, "headers": {
        "Location": "/alphas/shared-alpha/correlations/pp", "Retry-After": format_datetime(later, usegmt=True),
    }})
    assert get_item(s, second)["retry_not_before"] == iso(later)
    released = proof_ref(s, second_job, "BRAIN_RELEASED", kind="CORRELATION_EVIDENCE")
    settle(s, get_item(s, second), "BRAIN_RELEASED", [released])

    s.state.region = USA
    third_result, third_attempt = enqueue(s, "throttle-third", "SELF", priority=2)
    third = third_result["item"]
    third_job = confirm_item(s, third, seconds=900)
    assert s.get(QUEUE)["retry_not_before"] == iso(later)
    claim(s, third, third_job, status=409, code="THROTTLED")
    s.state.now = later
    claim(s, third, third_job)
    headers = {"Retry-After": invalid_header} if invalid_header is not None else {}
    with pytest.raises(JobCenterError) as unresolved:
        native.send(third_job, third_attempt, {"status": 429, "headers": headers})
    assert unresolved.value.code == "RECONCILE_REQUIRED"
    third_held = get_item(s, third)
    assert (third_held["holds_slot"], third_held["retry_not_before"], third_held["wait_seconds"]) == (
        True, iso(later), None,
    )
    account_events = s.get("/history", params={"view": "account", "event_type": "CORRELATION_THROTTLE"})["items"]
    hold, = [event for event in account_events if event["status"] == "HOLD"]

    s.state.region = EUR
    waiting = enqueue(s, "waiting-after-hold", "SELF", alpha="waiting-alpha")[0]["item"]
    waiting_job = confirm_item(s, waiting, seconds=900)
    s.state.now = later + timedelta(minutes=10)
    s.center = JobCenter(s.sessions, clock=lambda: s.state.now)
    assert s.get(QUEUE)["hold_reason"] == "RETRY_AFTER_UNVERIFIED"
    blocked = claim(s, waiting, waiting_job, status=409, code="THROTTLED")
    assert "Retry-After" not in blocked.headers

    s.state.region = USA
    settle(s, third_held, "THROTTLE_VERIFIED", [], status=409, code="RECONCILE_REQUIRED")
    proof = proof_ref(s, third_job, "THROTTLE_VERIFIED", kind="CORRELATION_EVIDENCE")
    stale = s.save("RETRY_DEADLINE", "old-marker", job_id=third_job["id"],
                   deadline=iso(later - timedelta(seconds=1)), hold_event_id=str(uuid4()))
    settle(s, third_held, "THROTTLE_VERIFIED", [proof], retry_deadline_ref=stale,
           status=409, code="REVISION_CONFLICT")
    verified = s.save("RETRY_DEADLINE", "verified-marker", job_id=third_job["id"],
                      deadline=iso(later - timedelta(seconds=1)), hold_event_id=hold["id"])
    cleared = settle(s, third_held, "THROTTLE_VERIFIED", [proof], retry_deadline_ref=verified)["item"]
    assert cleared["holds_slot"] and cleared["retry_not_before"] == iso(later)
    assert cleared["wait_seconds"] == 0 and cleared["hold_reason"] is None
    settle(s, third_held, "THROTTLE_VERIFIED", [proof], retry_deadline_ref=verified,
           status=409, code="REVISION_CONFLICT")
    s.state.region = EUR
    claim(s, waiting, waiting_job, status=409, code="SCOPE_LOCKED")
    s.state.region = USA
    release = proof_ref(s, third_job, "NOT_ACQUIRED", kind="CORRELATION_EVIDENCE")
    assert not settle(s, cleared, "NOT_ACQUIRED", [release])["item"]["holds_slot"]
    s.state.region = EUR
    claim(s, waiting, waiting_job)
    assert len(native.sends) == 3
