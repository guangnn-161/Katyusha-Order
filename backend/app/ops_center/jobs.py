"""Spec 027 persistence and trusted source-adapter boundaries.

Callers verify access and resolve source references before constructing a Scope or
settlement. Native I/O is performed outside SQLite transactions. A boundary
verifier reads current local identity and source gates without performing I/O.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import func, inspect, select

from app.db.base import SessionLocal
from app.db.models import CorrelationRecheckJob as LegacyCorrelation
from app.db.models import OpsCenterAuditEvent as Audit
from app.db.models import OpsCenterPolicy as Policy
from app.db.models import OpsCorrelationQueueItem as Queue
from app.db.models import OpsDurableJob as Job

BRANCHES = frozenset({"MEMETIC", "EVOLUTION", "HEURISTICS", "OSMOSIS", "SUBMISSION_HUB", "RESCUE_TUNER", "STAGED_SIMULATION"})
TERMINAL = frozenset({"COMPLETED", "FAILED", "CANCELLED"})
ACTIVE_QUEUE = ("QUEUED", "RESERVED", "PROCESSING", "RECONCILE_REQUIRED")
OPERATIONS = frozenset({"DISPATCH", "TRACK_RECEIPT", "RECONCILE_READ"})
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,200}")
LOCATION_PATHS = {
    "MEMETIC": r"/simulations/[A-Za-z0-9_-]+/?",
    "EVOLUTION": r"/simulations/[A-Za-z0-9_-]+/?",
    "HEURISTICS": r"/simulations/[A-Za-z0-9_-]+/?",
    "RESCUE_TUNER": r"/simulations/[A-Za-z0-9_-]+/?",
    "STAGED_SIMULATION": r"/simulations/[A-Za-z0-9_-]+/?",
    "OSMOSIS": r"/alphas/[A-Za-z0-9_-]+/?",
    "SUBMISSION_HUB": r"/alphas/[A-Za-z0-9_-]+/submit/?",
}
CORRELATION_PATH = r"/alphas/[A-Za-z0-9_-]+/(?:correlations/(?:prod|self|pp)|check)/?"


class JobCenterError(RuntimeError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code, self.message, self.details = code, message, details
        self.status_code = {"INVALID_INPUT": 400, "AUTH_REQUIRED": 401, "NOT_FOUND": 404,
                            "POLICY_DENIED": 403}.get(code, 409)


def _require(condition, code, message, **details):
    if not condition:
        raise JobCenterError(code, message, **details)


def _utc(value):
    _require(isinstance(value, datetime), "INVALID_INPUT", "A UTC timestamp is required.")
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo is not None else value


def _iso(value):
    return value.isoformat() + "Z" if value is not None else None


def _object(value):
    _require(isinstance(value, dict), "INVALID_INPUT", "A JSON object is required.")
    return _encode(value)


def _encode(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, OverflowError):
        raise JobCenterError("INVALID_INPUT", "The value cannot be encoded as JSON.") from None


def _hash(value):
    return hashlib.sha256(_encode(value).encode("utf-8")).hexdigest()


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _public(value):
    """Expose saved source evidence without transport pointers or credentials."""
    from app.quality_guards.service import _public_evidence

    def strip_transport(item):
        if isinstance(item, dict):
            return {key: strip_transport(child) for key, child in item.items()
                    if not re.search(r"receipt|location|token|session|secret|cookie|header|url|credential",
                                     key, re.IGNORECASE)}
        if isinstance(item, list):
            return [strip_transport(child) for child in item]
        if isinstance(item, str) and ("://" in item or item.startswith(("/simulations/", "/alphas/"))):
            return "[redacted]"
        return item

    return _public_evidence(strip_transport(value))


@dataclass(frozen=True)
class Scope:
    account_id: str
    region: str
    actor_id: str
    channel: str = "SERVICE"

    def __post_init__(self):
        _require(_text(self.account_id) and self.account_id != "@UNVERIFIED" and _text(self.actor_id)
                 and isinstance(self.region, str) and re.fullmatch(r"@ACCOUNT|[A-Z0-9_]+", self.region)
                 and self.channel in {"UI", "HTTP_MCP", "STDIO_MCP", "SERVICE", "WORKER"},
                 "AUTH_REQUIRED", "A verified account, actor and scope are required.")


@dataclass(frozen=True)
class BoundaryState:
    account_id: str
    region: str
    session_generation: str
    plan_revision: int
    plan_hash: str
    gates_passed: bool
    scope_key: str | None = None
    source_send_cap: int | None = None
    warning_ids: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Settlement:
    """Conclusive proof resolved by the source adapter, bound to the original job."""
    job_id: str
    disposition: str
    evidence: dict
    retry_safe: bool = False


@dataclass(frozen=True)
class Receipt:
    reference: str
    location: bool = True


def retry_after_deadline(value, received_at):
    """Return a naive UTC deadline, or None when an HTTP 429 needs operator proof."""
    received_at = _utc(received_at)
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    raw = str(value).strip()
    try:
        if re.fullmatch(r"[0-9]+", raw):
            return received_at + timedelta(seconds=int(raw))
        if not re.fullmatch(
            r"(?:[A-Za-z]{3}, [0-9]{2} [A-Za-z]{3} [0-9]{4} [0-9:]{8} GMT|"
            r"[A-Za-z]+, [0-9]{2}-[A-Za-z]{3}-[0-9]{2} [0-9:]{8} GMT|"
            r"[A-Za-z]{3} [A-Za-z]{3} [ 0-9][0-9] [0-9:]{8} [0-9]{4})", raw
        ):
            return None
        return max(received_at, _utc(parsedate_to_datetime(raw)))
    except (TypeError, ValueError, OverflowError):
        return None


def _receipt_identity(job, receipt, correlation):
    _require(isinstance(receipt, Receipt) and _text(receipt.reference),
             "INVALID_INPUT", "A verified source receipt is required.")
    raw = receipt.reference
    _require(raw.isascii() and not any(char.isspace() for char in raw),
             "INVALID_INPUT", "The source receipt is invalid.")
    if not receipt.location:
        _require(IDENTIFIER.fullmatch(raw), "INVALID_INPUT", "The source receipt is invalid.")
        return raw, _hash(["native", raw])
    try:
        parsed = urlsplit(raw)
    except ValueError:
        raise JobCenterError("INVALID_INPUT", "The receipt location is invalid.") from None
    native_origin = parsed.scheme == "https" and parsed.netloc.lower() == "api.worldquantbrain.com"
    local_path = not (parsed.scheme or parsed.netloc) and raw.startswith("/") and not raw.startswith("//")
    if job.source_branch == "STAGED_SIMULATION" and job.action == "CAMPAIGN_NATIVE_CHECK" and job.send_cap == 0:
        alpha_id = json.loads(job.manifest_json)["alpha_id"]
        pattern = re.escape(f"/alphas/{alpha_id}/check") + "/?"
    else:
        pattern = CORRELATION_PATH if correlation else LOCATION_PATHS[job.source_branch]
    _require((native_origin or local_path) and "?" not in raw and "#" not in raw
             and re.fullmatch(pattern, parsed.path), "INVALID_INPUT",
             "The receipt origin or path is outside the source allowlist.")
    ref = parsed.path.rstrip("/")
    if job.action == "CAMPAIGN_NATIVE_CHECK" and job.source_branch == "STAGED_SIMULATION" and job.send_cap == 0:
        # This is a read target, not an acquisition receipt. Scopes may reuse the same alpha.
        return ref, _hash(["campaign-check", job.id, ref])
    return ref, _hash(["location", ref])


def _scoped(model, scope):
    return select(model).where(model.account_id == scope.account_id, model.region == scope.region)


def _row(db, model, scope, key):
    row = db.scalar(_scoped(model, scope).where(model.id == key))
    _require(row is not None, "NOT_FOUND", "The resource is unavailable in this scope.")
    return row


def _cas(row, expected_revision):
    _require(type(expected_revision) is int and row.revision == expected_revision, "REVISION_CONFLICT",
             "The resource revision changed.", current_revision=row.revision)


def _change(row, now, status=None, **changes):
    now = max(now, row.updated_at)
    if status is not None and row.status != status:
        row.status = status
        if isinstance(row, Job):
            row.state_changed_at = now
    row.updated_at = now
    row.revision += 1
    for key, value in changes.items():
        setattr(row, key, value)


def materialize_policy(db, account_id, now):
    """Use under the caller's write transaction. Preserve virtual revision zero."""
    db.flush()
    policy = db.scalar(select(Policy).where(Policy.account_id == account_id))
    if policy is None:
        policy = Policy(id=str(uuid4()), account_id=account_id, created_at=now, updated_at=now, revision=0)
        db.add(policy)
        db.flush()
    return policy


def _audit(db, scope, now, event_type, status, reason, *, evidence=None, **resource):
    materialize_policy(db, scope.account_id, now)
    row = Audit(id=str(uuid4()), account_id=scope.account_id, region=scope.region, occurred_at=now,
                actor_id=scope.actor_id, channel=scope.channel, event_type=event_type, status=status,
                reason=reason, evidence_json=_object({} if evidence is None else evidence), **resource)
    db.add(row)
    return row


def _job_event(db, scope, job, reason, *, evidence=None):
    return _audit(db, scope, job.updated_at, "JOB_TRANSITION", job.status, reason,
                  job_id=job.id, evidence={"revision": job.revision, **(evidence or {})})


def _queue_event(db, scope, row, now, reason):
    _audit(db, scope, now, "CORRELATION_STATE", row.status, reason,
           queue_id=row.id, evidence={"revision": row.revision})


def _linked_queue(db, job):
    return db.scalar(select(Queue).where(Queue.account_id == job.account_id, Queue.region == job.region,
                                         Queue.job_id == job.id))


def _read_confirmation(job):
    return json.loads(job.confirmation_json) if job.confirmation_json else {}


def _budget(db, job, cap):
    manifest = json.loads(job.manifest_json)
    used = db.scalar(select(func.coalesce(func.sum(Job.sends_used), 0)).where(
        Job.account_id == job.account_id, Job.source_branch == job.source_branch,
        func.json_extract(Job.manifest_json, "$.budget_key") == manifest["budget_key"],
    ))
    _require(used < min(cap, manifest["source_send_cap"]), "BUDGET_EXHAUSTED",
             "The source has no remaining approved sends.")


def _boundary(db, job, confirmation_id, operation, state, now):
    seal = _read_confirmation(job)
    _require(_text(confirmation_id) and job.confirmation_id == confirmation_id
             and job.confirmed_at <= now < job.confirm_expires_at and operation in seal["allowed_operations"]
             and _hash(seal) == job.confirmation_hash, "CONFIRMATION_REQUIRED",
             "Current approval for this operation is required.")
    _require(isinstance(state, BoundaryState) and _text(state.session_generation)
             and state.session_generation == seal["session_generation"]
             and state.account_id == job.account_id and state.region == job.region
             and state.scope_key == job.scope_key, "AUTH_REQUIRED", "The verified session or scope changed.")
    _require((state.plan_revision, state.plan_hash) == (job.plan_revision, job.plan_hash),
             "BASIS_CHANGED", "The verified source plan changed.")
    _require(state.gates_passed is True and state.warning_ids <= set(seal["acknowledged_warning_ids"]),
             "PREFLIGHT_BLOCKED", "The current gates or warnings require review.")
    if operation == "DISPATCH":
        _require(job.sends_used < job.send_cap and type(state.source_send_cap) is int,
                 "BUDGET_EXHAUSTED", "The attempt has no approved send.")
        _budget(db, job, min(state.source_send_cap, seal["approved_send_cap"]))


def _owner(job, token, now=None):
    _require(_text(token) and job.owner_token == token
             and (now is None or job.lease_expires_at > now),
             "STATE_CONFLICT", "This worker no longer owns the attempt.")


def _lease(job, now, seconds):
    _require(type(seconds) is int and 0 < seconds <= 900, "INVALID_INPUT", "Invalid worker lease.")
    return dict(owner_token=str(uuid4()), reserved_at=job.reserved_at if job.post_intent_at else now,
                lease_expires_at=now + timedelta(seconds=seconds))


def _proof(job, proof, *allowed):
    _require(isinstance(proof, Settlement) and proof.job_id == job.id
             and proof.disposition in allowed and isinstance(proof.evidence, dict) and bool(proof.evidence),
             "RECONCILE_REQUIRED", "Conclusive source evidence for this attempt is required.")
    return {"disposition": proof.disposition, "retry_safe": proof.retry_safe is True,
            "source_evidence": proof.evidence}


class JobCenter:
    def __init__(self, sessions=SessionLocal, *, clock=lambda: datetime.now(timezone.utc)):
        self.sessions, self.clock = sessions, clock

    @contextmanager
    def _write(self):
        with self.sessions() as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            yield db, _utc(self.clock())
            db.commit()

    def _create(self, db, scope, now, *, source_branch, source_ref, source_attempt_key, action,
                target_ref, plan_revision, plan_hash, manifest, operation_kind="BRAIN", send_cap=1,
                osmosis_job_id=None, scope_key=None, parent=None):
        _require(source_branch in BRANCHES and all(map(_text, (source_ref, source_attempt_key, action, target_ref)))
                 and type(plan_revision) is int and plan_revision >= 0
                 and isinstance(plan_hash, str) and re.fullmatch(r"[a-f0-9]{64}", plan_hash)
                 and operation_kind in {"LOCAL", "BRAIN"} and type(send_cap) is int and send_cap in (0, 1)
                 and (operation_kind == "BRAIN" or send_cap == 0), "INVALID_INPUT", "Invalid source attempt.")
        _require((scope_key is not None) == (source_branch == "OSMOSIS")
                 and (scope_key is None or isinstance(scope_key, str)
                      and re.fullmatch(re.escape(scope.region) + r"/D(?:0|[1-9][0-9]*)", scope_key))
                 and (osmosis_job_id is None or scope_key and _text(osmosis_job_id)),
                 "INVALID_INPUT", "Invalid Osmosis scope.")
        frozen = _object(manifest)
        if send_cap:
            _require(_text(manifest.get("budget_key")) and type(manifest.get("source_send_cap")) is int
                     and manifest["source_send_cap"] > 0 and "payload" in manifest,
                     "INVALID_INPUT", "The source budget and exact outbound payload are required.")
        query = _scoped(Job, scope).where(Job.source_branch == source_branch)
        attempt = parent.attempt_no + 1 if parent else 1
        previous = db.scalar(query.where(Job.source_attempt_key == source_attempt_key))
        identity = dict(source_ref=source_ref, source_branch=source_branch, action=action, target_ref=target_ref,
                        source_attempt_key=source_attempt_key, attempt_no=attempt, plan_revision=plan_revision,
                        plan_hash=plan_hash, manifest_json=frozen, operation_kind=operation_kind, send_cap=send_cap,
                        scope_key=scope_key, osmosis_job_id=osmosis_job_id, retry_of_job_id=parent.id if parent else None)
        if previous:
            _require(all(getattr(previous, key) == value for key, value in identity.items()),
                     "HASH_MISMATCH", "The source attempt is already bound to another manifest.")
            return previous
        _require(db.scalar(query.where(Job.source_ref == source_ref, Job.attempt_no == attempt)) is None,
                 "STATE_CONFLICT", "The source already has this attempt number.")
        if osmosis_job_id is not None:
            from app.db.models import OsmosisApplyJob
            linked = db.scalar(select(OsmosisApplyJob).where(
                OsmosisApplyJob.account_id == scope.account_id, OsmosisApplyJob.scope_key == scope_key,
                OsmosisApplyJob.id == osmosis_job_id))
            _require(linked is not None, "NOT_FOUND", "The source Osmosis job is unavailable.")
            _require(db.scalar(select(Job).where(Job.account_id == scope.account_id, Job.scope_key == scope_key,
                                               Job.osmosis_job_id == osmosis_job_id)) is None,
                     "STATE_CONFLICT", "The source Osmosis job is already linked.")
        materialize_policy(db, scope.account_id, now)
        job = Job(id=str(uuid4()), account_id=scope.account_id, region=scope.region, created_at=now,
                  state_changed_at=now, updated_at=now, status="QUEUED", revision=1, sends_used=0,
                  checkpoint_json="{}", evidence_json="{}", **identity)
        db.add(job)
        _job_event(db, scope, job, "ATTEMPT_ADMITTED")
        return job

    def create_job(self, scope, **attempt):
        with self._write() as (db, now):
            return project_job(self._create(db, scope, now, **attempt))

    def get_job(self, scope, job_id):
        with self.sessions() as db:
            return project_job(_row(db, Job, scope, job_id))

    def list_jobs(self, scope, *, status=None, source_branch=None, limit=50, offset=0):
        with self.sessions() as db:
            query = _scoped(Job, scope)
            if status is not None:
                query = query.where(Job.status == status)
            if source_branch is not None:
                query = query.where(Job.source_branch == source_branch)
            return [project_job(job, detail=False) for job in db.scalars(
                query.order_by(Job.created_at.desc(), Job.id).limit(limit).offset(offset))]

    def _confirm(self, db, scope, job, now, *, state, expires_at, allowed_operations,
                 approved_send_cap, acknowledged_warning_ids=()):
        expires_at = _utc(expires_at)
        operations = frozenset(allowed_operations)
        _require(job.operation_kind == "BRAIN" and operations and operations <= OPERATIONS and expires_at > now
                 and type(approved_send_cap) is int and approved_send_cap >= 0,
                 "INVALID_INPUT", "Invalid source approval.")
        _require(job.status in {"QUEUED", "RESERVED"} if "DISPATCH" in operations else
                 job.status in {"QUEUED", "RESERVED", "RECEIPT_KNOWN", "POLLING", "RECONCILE_REQUIRED"},
                 "STATE_CONFLICT", "The attempt cannot be authorized in its current state.")
        _require(isinstance(state, BoundaryState) and (state.account_id, state.region, state.scope_key) ==
                 (job.account_id, job.region, job.scope_key) and _text(state.session_generation),
                 "AUTH_REQUIRED", "The verified session or scope changed.")
        _require((state.plan_revision, state.plan_hash) == (job.plan_revision, job.plan_hash),
                 "BASIS_CHANGED", "The requested plan is no longer current.")
        if "DISPATCH" in operations:
            _require(job.send_cap == 1 and type(state.source_send_cap) is int
                     and 0 < approved_send_cap <= min(state.source_send_cap,
                                                       json.loads(job.manifest_json)["source_send_cap"]),
                     "BUDGET_EXHAUSTED", "The approval exceeds the source send budget.")
            _budget(db, job, approved_send_cap)
        else:
            _require(approved_send_cap == 0, "INVALID_INPUT", "Read approval has a zero send cap.")
        previous = job.confirmation_id
        seal = dict(job_id=job.id, account_id=job.account_id, region=job.region, scope_key=job.scope_key,
                    action=job.action, target_ref=job.target_ref, plan_revision=job.plan_revision,
                    plan_hash=job.plan_hash, manifest_hash=_hash(json.loads(job.manifest_json)),
                    source_attempt_key=job.source_attempt_key, session_generation=state.session_generation,
                    actor_id=scope.actor_id, expires_at=_iso(expires_at), allowed_operations=sorted(operations),
                    acknowledged_warning_ids=sorted(set(acknowledged_warning_ids)),
                    approved_send_cap=approved_send_cap, confirmed_at=_iso(now))
        _change(job, now, confirmation_id=str(uuid4()), confirmation_json=_object(seal),
                confirmation_hash=_hash(seal), confirmed_at=now, confirm_expires_at=expires_at)
        _job_event(db, scope, job, "CONFIRMED",
                   evidence={"confirmation_id": job.confirmation_id, "previous_confirmation_id": previous,
                             "confirmation_hash": job.confirmation_hash})
        return job

    def confirm_job(self, scope, job_id, expected_revision, **approval):
        with self._write() as (db, now):
            job = _row(db, Job, scope, job_id)
            _cas(job, expected_revision)
            return project_job(self._confirm(db, scope, job, now, **approval))

    def _reserve(self, db, scope, job, now, confirmation_id, verify, lease_seconds):
        _require(job.status == "QUEUED", "STATE_CONFLICT", "The attempt is not waiting.")
        if job.operation_kind == "BRAIN":
            _boundary(db, job, confirmation_id, "DISPATCH", verify(db, job), now)
        _change(job, now, "RESERVED", stop_reason=None, **_lease(job, now, lease_seconds))
        _job_event(db, scope, job, "WORKER_RESERVED")
        return job.owner_token

    def reserve_job(self, scope, job_id, expected_revision, *, confirmation_id=None,
                    verify=None, lease_seconds=120):
        with self._write() as (db, now):
            job = _row(db, Job, scope, job_id)
            _cas(job, expected_revision)
            _require(_linked_queue(db, job) is None, "STATE_CONFLICT", "Claim this attempt through the queue.")
            return self._reserve(db, scope, job, now, confirmation_id, verify, lease_seconds)

    def start_post(self, scope, job_id, owner_token, confirmation_id, payload, verify, *, source_branch):
        with self._write() as (db, now):
            job = _row(db, Job, scope, job_id)
            _owner(job, owner_token, now)
            _require(job.status == "RESERVED" and job.source_branch == source_branch,
                     "STATE_CONFLICT", "The source attempt cannot start a send.")
            _boundary(db, job, confirmation_id, "DISPATCH", verify(db, job), now)
            _require(_hash(payload) == _hash(json.loads(job.manifest_json)["payload"]),
                     "BASIS_CHANGED", "The outbound payload changed.")
            item = _linked_queue(db, job)
            if item is not None:
                _require(item.status == "RESERVED" and item.holds_slot, "STATE_CONFLICT",
                         "This correlation attempt has no slot.")
                _check_throttle(db, scope.account_id, now)
            _change(job, now, "POSTING", sends_used=1, post_intent_at=max(now, job.reserved_at))
            _job_event(db, scope, job, "POST_INTENT")
            return job.revision

    def _remember(self, db, scope, job, receipt, now, **changes):
        item = _linked_queue(db, job)
        ref, digest = _receipt_identity(job, receipt, item is not None)
        if job.receipt_hash is not None:
            _require(job.receipt_hash == digest, "HASH_MISMATCH", "The attempt already has a different receipt.")
            if job.status != "RECONCILE_REQUIRED":
                return
        _require(job.status in {"RESERVED", "POSTING", "RECONCILE_REQUIRED"}, "STATE_CONFLICT",
                 "This attempt cannot adopt a receipt.")
        duplicate = db.scalar(select(Job.id).where(Job.account_id == job.account_id,
            Job.source_branch == job.source_branch, Job.receipt_hash == digest, Job.id != job.id))
        _require(duplicate is None, "HASH_MISMATCH", "This receipt was already bound to an attempt.")
        fields = {} if job.receipt_hash else {
            "receipt_ref": ref, "receipt_hash": digest, "receipt_at": max(now, job.post_intent_at or job.created_at),
        }
        _change(job, now, "RECEIPT_KNOWN", stop_reason=None, **fields, **changes)
        _job_event(db, scope, job, "RECEIPT_PERSISTED", evidence={"receipt_id": digest})
        if item is not None and item.status in {"RESERVED", "RECONCILE_REQUIRED"}:
            _change(item, now, "PROCESSING")
            _queue_event(db, scope, item, now, "RECEIPT_PERSISTED")

    def _ambiguous(self, db, scope, job, now, reason):
        _change(job, now, "RECONCILE_REQUIRED", owner_token=None, lease_expires_at=None, stop_reason=reason)
        _job_event(db, scope, job, reason)
        item = _linked_queue(db, job)
        if item is not None and item.holds_slot and item.status != "RECONCILE_REQUIRED":
            _change(item, now, "RECONCILE_REQUIRED")
            _queue_event(db, scope, item, now, reason)

    def record_response(self, scope, job_id, owner_token, posting_revision, *, receipt=None, proof=None,
                        http_status=None, retry_after=None, reason="RECEIPT_UNRESOLVED", release_owner=False):
        """First-response callback. Commit receipt or ambiguity before returning to the transport."""
        with self._write() as (db, now):
            job = _row(db, Job, scope, job_id)
            if receipt is not None and job.receipt_hash is not None and job.owner_token == owner_token:
                ref, digest = _receipt_identity(job, receipt, _linked_queue(db, job) is not None)
                _require((ref, digest) == (job.receipt_ref, job.receipt_hash), "HASH_MISMATCH",
                         "This callback conflicts with the persisted receipt.")
                return project_job(job)
            _cas(job, posting_revision)
            _owner(job, owner_token)
            _require(job.status == "POSTING", "STATE_CONFLICT", "No write is awaiting a response.")
            item = _linked_queue(db, job)
            if http_status == 429 and item is not None:
                _record_throttle(db, scope, item, now, retry_after)
            elif retry_after is not None and item is not None and retry_after_deadline(retry_after, now) is not None:
                _record_throttle(db, scope, item, now, retry_after)
            if receipt is not None:
                changes = {"owner_token": None, "lease_expires_at": None} if release_owner else {}
                self._remember(db, scope, job, receipt, now, **changes)
            elif proof is not None:
                evidence = _proof(job, proof, "NOT_ACQUIRED", "REJECTED")
                self._terminal(db, scope, job, now, "FAILED", reason, evidence)
            else:
                self._ambiguous(db, scope, job, now, reason)
            return project_job(job)

    def adopt_receipt(self, scope, job_id, expected_revision, receipt, proof, *, owner_token=None):
        """A worker that proved the receipt during reconciliation keeps its read lease."""
        with self._write() as (db, now):
            job = _row(db, Job, scope, job_id)
            _cas(job, expected_revision)
            evidence = _proof(job, proof, "RECEIPT_RECOVERED")
            _require(job.operation_kind == "BRAIN" and job.status in {"QUEUED", "RESERVED", "RECONCILE_REQUIRED"},
                     "STATE_CONFLICT", "This attempt cannot adopt historic evidence.")
            item = _linked_queue(db, job)
            _require(item is None or item.holds_slot, "STATE_CONFLICT", "The correlation attempt has no slot.")
            if owner_token is not None:
                _require(job.status == "RECONCILE_REQUIRED", "STATE_CONFLICT", "This attempt is not reconciling.")
                _owner(job, owner_token, now)
            else:
                _require(job.owner_token is None or job.lease_expires_at <= now, "STATE_CONFLICT",
                         "A worker still owns this attempt.")
            if job.status == "QUEUED":
                _change(job, now, "RESERVED", reserved_at=now)
                _job_event(db, scope, job, "VERIFIED_SOURCE_ATTEMPT_RESERVED")
            changes = {"evidence_json": _object({**json.loads(job.evidence_json), "receipt_provenance": evidence})}
            if owner_token is None:
                changes.update(owner_token=None, lease_expires_at=None)
            self._remember(db, scope, job, receipt, now, **changes)
            return project_job(job)

    def admit_campaign_check(self, scope, job_id, expected_revision, alpha_id):
        """Bind a verified alpha to a scoped read-only campaign attempt."""
        with self._write() as (db, now):
            job = _row(db, Job, scope, job_id)
            _cas(job, expected_revision)
            _require(job.status == "QUEUED" and job.action == "CAMPAIGN_NATIVE_CHECK"
                     and job.source_branch == "STAGED_SIMULATION" and job.send_cap == 0
                     and IDENTIFIER.fullmatch(alpha_id) and json.loads(job.manifest_json).get("alpha_id") == alpha_id,
                     "INVALID_INPUT", "The alpha check scope is invalid.")
            _change(job, now, "RESERVED", reserved_at=now)
            _job_event(db, scope, job, "VERIFIED_ALPHA_CHECK_SCOPE")
            self._remember(db, scope, job, Receipt(f"/alphas/{alpha_id}/check"), now)
            return project_job(job)

    def recover_job(self, scope, job_id, expected_revision):
        with self._write() as (db, now):
            job = _row(db, Job, scope, job_id)
            _cas(job, expected_revision)
            if job.owner_token is None or job.lease_expires_at > now:
                return project_job(job)
            if job.status == "POSTING":
                self._ambiguous(db, scope, job, now, "POST_INTERRUPTED")
            elif job.status == "RESERVED":
                intent = db.scalar(select(Audit.id).where(
                    Audit.account_id == job.account_id, Audit.region == job.region,
                    Audit.job_id == job.id, Audit.status == "POSTING").limit(1))
                _require(intent is None and job.post_intent_at is None and job.receipt_ref is None,
                         "RECONCILE_REQUIRED", "History does not prove this reservation was unsent.")
                _change(job, now, "QUEUED", owner_token=None, lease_expires_at=None, stop_reason="UNSENT_RECOVERED")
                _job_event(db, scope, job, "UNSENT_RECOVERED")
                item = _linked_queue(db, job)
                if item is not None and item.status == "RESERVED":
                    _change(item, now, "QUEUED", holds_slot=False)
                    _queue_event(db, scope, item, now, "UNSENT_RECOVERED")
            elif job.status in {"RECEIPT_KNOWN", "POLLING", "RECONCILE_REQUIRED"}:
                self._pause(db, scope, job, now, "MONITOR_INTERRUPTED")
            return project_job(job)

    def _pause(self, db, scope, job, now, reason):
        _require(job.status in {"RECEIPT_KNOWN", "POLLING", "RECONCILE_REQUIRED"},
                 "STATE_CONFLICT", "This attempt has no tracking to pause.")
        _change(job, now, owner_token=None, lease_expires_at=None, stop_reason=reason,
                checkpoint_json=_object({**json.loads(job.checkpoint_json), "monitoring_status": "PAUSED"}))
        _job_event(db, scope, job, reason)

    def pause_tracking(self, scope, job_id, expected_revision, *, reason="TRACKING_PAUSED"):
        with self._write() as (db, now):
            job = _row(db, Job, scope, job_id)
            _cas(job, expected_revision)
            self._pause(db, scope, job, now, reason)
            return project_job(job)

    def _tracking(self, db, scope, job, now, confirmation_id, operation, verify, lease_seconds, owner_token):
        _require(operation in {"TRACK_RECEIPT", "RECONCILE_READ"}
                 and (job.status in {"RECEIPT_KNOWN", "POLLING"} if operation == "TRACK_RECEIPT"
                      else job.status == "RECONCILE_REQUIRED"), "STATE_CONFLICT",
                 "The attempt is unavailable for this type of read.")
        _boundary(db, job, confirmation_id, operation, verify(db, job), now)
        if owner_token is not None:
            _owner(job, owner_token, now)
        else:
            _require(job.owner_token is None or job.lease_expires_at <= now, "STATE_CONFLICT",
                     "A worker is already monitoring the attempt.")
            _change(job, now, "POLLING" if job.status == "RECEIPT_KNOWN" else None,
                    stop_reason=None if job.status != "RECONCILE_REQUIRED" else job.stop_reason,
                    checkpoint_json=_object({**json.loads(job.checkpoint_json), "monitoring_status": "ACTIVE"}),
                    **_lease(job, now, lease_seconds))
            _job_event(db, scope, job, "TRACKING_STARTED")
        return job.owner_token, job.receipt_ref

    def start_tracking(self, scope, job_id, expected_revision, confirmation_id, verify, *,
                       operation="TRACK_RECEIPT", lease_seconds=120):
        with self._write() as (db, now):
            job = _row(db, Job, scope, job_id)
            _cas(job, expected_revision)
            return self._tracking(db, scope, job, now, confirmation_id, operation, verify, lease_seconds, None)[0]

    def read_at_boundary(self, scope, job_id, owner_token, confirmation_id, verify, read_once,
                         *, operation="TRACK_RECEIPT", source_branch=None, receipt=None):
        """Pass only the saved private pointer and a timeout bounded by lease and approval."""
        with self._write() as (db, now):
            job = _row(db, Job, scope, job_id)
            _require(source_branch is None or source_branch == job.source_branch, "STATE_CONFLICT",
                     "The read does not belong to this source attempt.")
            _owner(job, owner_token, now)
            try:
                _, ref = self._tracking(db, scope, job, now, confirmation_id, operation, verify, 0, owner_token)
            except JobCenterError as exc:
                self._pause(db, scope, job, now, exc.code)
                failure = exc
            else:
                if receipt is not None:
                    _require(_receipt_identity(job, receipt, _linked_queue(db, job) is not None)[1]
                             == job.receipt_hash, "HASH_MISMATCH", "The read does not match the saved receipt.")
                deadline = min(job.lease_expires_at, job.confirm_expires_at)
                failure = None
        if failure is not None:
            raise failure
        timeout = (deadline - _utc(self.clock())).total_seconds()
        _require(timeout > 0, "CONFIRMATION_REQUIRED", "The read authorization expired.")
        return read_once(ref, timeout)

    def _terminal(self, db, scope, job, now, status, reason, settlement=None, **extra):
        evidence = json.loads(job.evidence_json)
        if settlement is not None:
            evidence["settlement"] = settlement
        _change(job, now, status, terminal_at=max(now, job.updated_at), owner_token=None, lease_expires_at=None,
                stop_reason=reason, evidence_json=_object(evidence), **extra)
        _job_event(db, scope, job, reason)

    def record_settlement(self, scope, job_id, expected_revision, proof, *, checkpoint, owner_token=None):
        with self._write() as (db, now):
            job = _row(db, Job, scope, job_id)
            _cas(job, expected_revision)
            if job.owner_token is not None:
                _owner(job, owner_token)
            settlement = _proof(job, proof, "LOCAL_COMPLETED", "COMPLETED", "FAILED", "REJECTED", "NOT_ACQUIRED")
            if proof.disposition in {"FAILED", "REJECTED", "NOT_ACQUIRED"}:
                _require(job.status not in TERMINAL, "STATE_CONFLICT", "The attempt has already ended.")
                self._terminal(db, scope, job, now, "FAILED", "SOURCE_FAILED", settlement,
                               checkpoint_json=_object(checkpoint))
            else:
                local = job.operation_kind == "LOCAL"
                _require((local and job.status == "RESERVED" and proof.disposition == "LOCAL_COMPLETED")
                         or (not local and job.status in {"RECEIPT_KNOWN", "POLLING"} and job.receipt_ref
                             and proof.disposition == "COMPLETED"), "STATE_CONFLICT",
                         "The attempt has no matching source settlement.")
                if job.status == "RECEIPT_KNOWN":
                    _change(job, now, "POLLING")
                    _job_event(db, scope, job, "SOURCE_OUTCOME_OBSERVED")
                _change(job, now, "EVIDENCE_PENDING", owner_token=None, lease_expires_at=None,
                        checkpoint_json=_object(checkpoint), stop_reason="EVIDENCE_PENDING",
                        evidence_json=_object({**json.loads(job.evidence_json), "settlement": settlement}))
                _job_event(db, scope, job, "SOURCE_SETTLED")
            return project_job(job)

    def complete_job(self, scope, job_id, expected_revision, proof, *, checkpoint):
        with self._write() as (db, now):
            job = _row(db, Job, scope, job_id)
            _cas(job, expected_revision)
            evidence = json.loads(job.evidence_json)
            _require(job.status == "EVIDENCE_PENDING" and evidence.get("settlement"),
                     "STATE_CONFLICT", "Source settlement is required before completion.")
            completion = _proof(job, proof, "EVIDENCE_COMPLETE")
            _require(isinstance(checkpoint, dict) and checkpoint, "INVALID_INPUT", "A source checkpoint is required.")
            job.evidence_json = _object({**evidence, "completion": completion["source_evidence"]})
            self._terminal(db, scope, job, now, "COMPLETED", "SOURCE_COMPLETED", checkpoint_json=_object(checkpoint))
            return project_job(job)

    def cancel_job(self, scope, job_id, expected_revision, *, reason, proof=None):
        with self._write() as (db, now):
            job = _row(db, Job, scope, job_id)
            _cas(job, expected_revision)
            _require(job.status not in TERMINAL, "STATE_CONFLICT", "The attempt has already ended.")
            _require(_text(reason), "INVALID_INPUT", "A cancellation reason is required.")
            settlement = None
            if job.post_intent_at is not None or job.receipt_ref is not None:
                settlement = _proof(job, proof, "NOT_ACQUIRED", "CANCELLED", "BRAIN_RELEASED")
                if job.status == "POSTING":
                    self._ambiguous(db, scope, job, now, "SETTLEMENT_UNDER_REVIEW")
            job.evidence_json = _object({**json.loads(job.evidence_json), "decision_reason": reason})
            self._terminal(db, scope, job, now, "CANCELLED", "CANCELLED", settlement)
            item = _linked_queue(db, job)
            if item is not None:
                _close_queue(db, scope, item, now, "CANCELLED", settlement or {"disposition": "CANCELLED_UNSENT"})
            return project_job(job)

    def reconcile_job(self, scope, job_id, expected_revision, *, proof=None, receipt=None):
        """Local evidence only. A missing match preserves ambiguity."""
        if receipt is not None:
            return self.adopt_receipt(scope, job_id, expected_revision, receipt, proof)
        if proof is not None:
            return self.record_settlement(scope, job_id, expected_revision, proof, checkpoint={})
        with self.sessions() as db:
            job = _row(db, Job, scope, job_id)
            _cas(job, expected_revision)
            return project_job(job)

    def retry_job(self, scope, job_id, expected_revision, *, source_attempt_key, reason, approval,
                  osmosis_job_id=None):
        with self._write() as (db, now):
            old = _row(db, Job, scope, job_id)
            _cas(old, expected_revision)
            return project_job(self._retry(db, scope, old, now, source_attempt_key, reason, approval, osmosis_job_id))

    def _retry(self, db, scope, old, now, source_attempt_key, reason, approval, osmosis_job_id):
        settlement = json.loads(old.evidence_json).get("settlement", {})
        _require(old.status in TERMINAL and (settlement.get("disposition") in {"NOT_ACQUIRED", "REJECTED"}
                 or settlement.get("retry_safe") is True), "RECONCILE_REQUIRED",
                 "The original attempt has no verified retry-safe settlement.")
        _require(_text(reason) and _text(source_attempt_key) and source_attempt_key != old.source_attempt_key
                 and old.operation_kind == "BRAIN" and old.send_cap == 1 and "DISPATCH" in approval["allowed_operations"],
                 "INVALID_INPUT", "A fresh source attempt, send approval and reason are required.")
        job = self._create(db, scope, now, source_branch=old.source_branch, source_ref=old.source_ref,
                           source_attempt_key=source_attempt_key, action=old.action, target_ref=old.target_ref,
                           plan_revision=old.plan_revision, plan_hash=old.plan_hash, scope_key=old.scope_key,
                           manifest=json.loads(old.manifest_json), osmosis_job_id=osmosis_job_id, parent=old)
        _require(job.confirmation_id is None, "STATE_CONFLICT", "A linked retry already exists.")
        self._confirm(db, scope, job, now, **approval)
        _job_event(db, scope, job, "LINKED_RETRY", evidence={"retry_of_job_id": old.id, "reason": _public(reason)})
        item = _linked_queue(db, old)
        if item is not None:
            _require(item.status == "QUEUED" and not item.holds_slot, "STATE_CONFLICT",
                     "The original queue item must be released for a retry.")
            _change(item, now, job_id=job.id)
            _queue_event(db, scope, item, now, "LINKED_RETRY")
        return job

    def enqueue(self, scope, *, alpha_id, check_kind, priority=1, subject, requester, attempt):
        """Requester and alpha ownership are verified by the source adapter before enqueue."""
        _require(scope.region != "@ACCOUNT" and _text(alpha_id) and check_kind in {"PRODUCTION", "SELF", "PP"}
                 and type(priority) is int and priority in (0, 1, 2)
                 and requester.get("source_branch") in BRANCHES and _text(requester.get("source_ref")),
                 "INVALID_INPUT", "Invalid correlation request.")
        requester = {"source_branch": requester["source_branch"], "source_ref": requester["source_ref"],
                     "region": scope.region}
        with self._write() as (db, now):
            item = db.scalar(select(Queue).where(Queue.account_id == scope.account_id, Queue.alpha_id == alpha_id,
                Queue.check_kind == check_kind, Queue.status.in_(ACTIVE_QUEUE)))
            deduplicated = item is not None
            if item is None:
                legacy_kind = {"SELF": "SELF_CORR", "PRODUCTION": "PROD_CORR"}.get(check_kind)
                if legacy_kind and inspect(db.connection()).has_table(LegacyCorrelation.__tablename__):
                    legacy = db.scalar(select(LegacyCorrelation.id).where(
                        LegacyCorrelation.account_id == scope.account_id, LegacyCorrelation.alpha_id == alpha_id,
                        LegacyCorrelation.check_type == legacy_kind,
                        LegacyCorrelation.status.in_(("QUEUED", "RUNNING", "WAITING_AUTH", "RETRY_WAIT")),
                    ).limit(1))
                    _require(legacy is None, "SCOPE_LOCKED", "An existing correlation request owns this check.")
                basis = {**subject, "alpha_id": alpha_id, "check_kind": check_kind}
                _require(attempt.get("operation_kind", "BRAIN") == "BRAIN" and attempt.get("send_cap", 1) == 1,
                         "INVALID_INPUT", "Correlation requires a BRAIN mutation attempt.")
                job = self._create(db, scope, now, **attempt)
                _require(job.status == "QUEUED" and _linked_queue(db, job) is None, "STATE_CONFLICT",
                         "A fresh attempt is needed for this correlation request.")
                item = Queue(id=str(uuid4()), account_id=scope.account_id, region=scope.region, created_at=now,
                             updated_at=now, status="QUEUED", revision=1, alpha_id=alpha_id, check_kind=check_kind,
                             priority=priority, holds_slot=False, subject_json=_object(basis))
                db.add(item)
                _queue_event(db, scope, item, now, "ENQUEUED")
                _change(item, now, job_id=job.id)
                _queue_event(db, scope, item, now, "JOB_LINKED")
            item_scope = Scope(scope.account_id, item.region, scope.actor_id, scope.channel)
            hidden = item.region != scope.region
            _audit(db, item_scope, now, "CORRELATION_REQUESTED", item.status,
                   "DUPLICATE_REQUEST" if deduplicated else "REQUESTED", queue_id=item.id,
                   evidence={"private_requester" if hidden else "requester": requester})
            if hidden:
                return {"acknowledged": True, "deduplicated": True}
            return {"acknowledged": True, "deduplicated": deduplicated,
                    "item": _queue_view(db, scope, item, now)}

    def list_queue(self, scope, *, status=None, check_kind=None, limit=50, offset=0):
        with self.sessions() as db:
            db.connection().exec_driver_sql("BEGIN")
            now = _utc(self.clock())
            waiting = _waiting(db, scope.account_id)
            summary = _account_queue(db, scope.account_id, now, len(waiting))
            query = _scoped(Queue, scope)
            if status is not None:
                query = query.where(Queue.status == status)
            if check_kind is not None:
                query = query.where(Queue.check_kind == check_kind)
            rows = list(db.scalars(query.order_by(Queue.priority.desc(), Queue.enqueue_seq).limit(limit).offset(offset)))
            positions = {item.id: index for index, item in enumerate(waiting, 1)}
            return {**summary, "items": [
                _queue_view(db, scope, row, now, position=positions.get(row.id), summary=summary)
                for row in rows]}

    def get_queue_item(self, scope, item_id):
        with self.sessions() as db:
            db.connection().exec_driver_sql("BEGIN")
            return _queue_view(db, scope, _row(db, Queue, scope, item_id), _utc(self.clock()))

    def claim_next(self, scope, candidate_id, expected_revision, confirmation_id, verify, *, lease_seconds=120):
        """The verifier is account-wide and local. Hidden eligible heads are never skipped."""
        with self._write() as (db, now):
            candidate = _row(db, Queue, scope, candidate_id)
            _cas(candidate, expected_revision)
            _check_throttle(db, scope.account_id, now)
            _require(not _legacy_slot(db, scope.account_id), "SCOPE_LOCKED", "An older correlation request holds the account slot.")
            _require(db.scalar(select(Queue.id).where(Queue.account_id == scope.account_id,
                     Queue.holds_slot.is_(True))) is None, "SCOPE_LOCKED", "The account slot is held.")
            for item in _waiting(db, scope.account_id):
                job = db.get(Job, item.job_id) if item.job_id else None
                if job is None or job.status != "QUEUED":
                    continue
                try:
                    state = verify(db, job)
                    _boundary(db, job, job.confirmation_id, "DISPATCH", state, now)
                except JobCenterError as exc:
                    if item.id == candidate_id:
                        raise
                    if exc.code not in {"AUTH_REQUIRED", "CONFIRMATION_REQUIRED", "BASIS_CHANGED",
                                        "PREFLIGHT_BLOCKED", "BUDGET_EXHAUSTED"}:
                        raise
                    continue
                _require(item.id == candidate_id, "QUEUE_HEAD_CHANGED", "Another item has scheduling precedence.")
                token = self._reserve(db, scope, job, now, confirmation_id, lambda _db, _job: state, lease_seconds)
                _change(item, now, "RESERVED", holds_slot=True)
                _queue_event(db, scope, item, now, "SLOT_RESERVED")
                return {"job_id": job.id, "job_revision": job.revision, "queue_revision": item.revision,
                        "owner_token": token}
            raise JobCenterError("QUEUE_HEAD_CHANGED", "No eligible item matches the claim.")

    def settle_queue(self, scope, item_id, expected_revision, disposition, *, proof=None, receipt=None,
                     reason, deadline=None, hold_event_id=None):
        _require(_text(reason), "INVALID_INPUT", "A settlement reason is required.")
        with self._write() as (db, now):
            item = _row(db, Queue, scope, item_id)
            _cas(item, expected_revision)
            _require(item.status not in TERMINAL and item.job_id is not None, "STATE_CONFLICT",
                     "The correlation attempt is already closed or unlinked.")
            job = _row(db, Job, scope, item.job_id)
            settlement = _proof(job, proof, disposition)
            settlement["reason"] = reason
            if disposition == "THROTTLE_VERIFIED":
                _clear_throttle(db, scope, item, now, deadline, hold_event_id, settlement)
                return _queue_view(db, scope, item, now)
            _require(item.holds_slot or (disposition == "CANCELLED_UNSENT" and item.status == "QUEUED"),
                     "STATE_CONFLICT", "The item does not hold the account slot.")
            if disposition == "RECEIPT_RECOVERED":
                _require(item.status == "RECONCILE_REQUIRED" and job.status == "RECONCILE_REQUIRED",
                         "STATE_CONFLICT", "The attempt does not need receipt recovery.")
                job.evidence_json = _object({**json.loads(job.evidence_json), "receipt_provenance": settlement})
                self._remember(db, scope, job, receipt, now)
            elif disposition == "NOT_ACQUIRED":
                _require(item.status in {"RESERVED", "RECONCILE_REQUIRED"}, "STATE_CONFLICT",
                         "This item cannot go back to the queue.")
                if job.status not in TERMINAL:
                    self._terminal(db, scope, job, now, "FAILED", "SLOT_NOT_ACQUIRED", settlement)
                else:
                    _require(job.status == "FAILED" and
                             json.loads(job.evidence_json).get("settlement", {}).get("disposition")
                             in {"NOT_ACQUIRED", "REJECTED"}, "STATE_CONFLICT", "Prior settlement conflicts.")
                _change(item, now, "QUEUED", holds_slot=False)
                _audit(db, scope, now, "CORRELATION_STATE", item.status, "SLOT_NOT_ACQUIRED",
                       queue_id=item.id, evidence={"revision": item.revision, "settlement": _public(settlement)})
            elif disposition == "CANCELLED_UNSENT":
                _require(job.post_intent_at is None and job.receipt_ref is None and job.status not in TERMINAL,
                         "RECONCILE_REQUIRED", "The attempt is not provably unsent.")
                self._terminal(db, scope, job, now, "CANCELLED", "CANCELLED_UNSENT", settlement)
                _close_queue(db, scope, item, now, "CANCELLED", settlement)
            elif disposition in {"BRAIN_RELEASED", "TERMINAL_FAILED"}:
                _require(disposition != "BRAIN_RELEASED" or job.receipt_ref is not None,
                         "RECONCILE_REQUIRED", "A matching receipt is required for this release.")
                if disposition == "BRAIN_RELEASED" and job.status in {"RECEIPT_KNOWN", "POLLING"}:
                    if job.status == "RECEIPT_KNOWN":
                        _change(job, now, "POLLING")
                        _job_event(db, scope, job, "SOURCE_OUTCOME_OBSERVED")
                    _change(job, now, "EVIDENCE_PENDING", owner_token=None, lease_expires_at=None,
                            stop_reason="EVIDENCE_PENDING",
                            evidence_json=_object({**json.loads(job.evidence_json), "settlement": settlement}))
                    _job_event(db, scope, job, "SOURCE_SETTLED")
                elif job.status not in TERMINAL and disposition == "TERMINAL_FAILED":
                    self._terminal(db, scope, job, now, "FAILED", "SOURCE_FAILED", settlement)
                elif disposition == "BRAIN_RELEASED":
                    _require(job.status in {"EVIDENCE_PENDING", "COMPLETED"}, "RECONCILE_REQUIRED",
                             "The job must adopt its receipt before releasing the slot.")
                _close_queue(db, scope, item, now, "COMPLETED" if disposition == "BRAIN_RELEASED" else "FAILED",
                             settlement)
            else:
                raise JobCenterError("INVALID_INPUT", "Unknown correlation disposition.")
            return _queue_view(db, scope, item, now)


def _waiting(db, account_id):
    return list(db.scalars(select(Queue).where(Queue.account_id == account_id, Queue.status == "QUEUED")
                           .order_by(Queue.priority.desc(), Queue.enqueue_seq)))


def _throttle(db, account_id):
    deadline = db.scalar(select(func.max(Queue.retry_not_before)).where(Queue.account_id == account_id))
    if inspect(db.connection()).has_table(LegacyCorrelation.__tablename__):
        legacy = db.scalar(select(func.max(LegacyCorrelation.retry_at)).where(
            LegacyCorrelation.account_id == account_id, LegacyCorrelation.status == "RETRY_WAIT",
        ))
        deadline = max((value for value in (deadline, legacy) if value is not None), default=None)
    marker = db.scalar(select(Audit).where(Audit.account_id == account_id, Audit.region == "@ACCOUNT",
        Audit.event_type == "CORRELATION_THROTTLE", Audit.status.in_(("HOLD", "CLEARED")))
        .order_by(Audit.ingest_seq.desc()).limit(1))
    return deadline, marker if marker is not None and marker.status == "HOLD" else None


def _throttle_details(deadline, hold, now):
    return {"retry_not_before": _iso(deadline),
            "wait_seconds": None if hold else max(0, math.ceil((deadline - now).total_seconds())) if deadline else 0,
            "hold_reason": "RETRY_AFTER_UNVERIFIED" if hold else "RETRY_AFTER" if deadline and deadline > now else None}


def _check_throttle(db, account_id, now):
    deadline, hold = _throttle(db, account_id)
    _require(not hold and (deadline is None or deadline <= now), "THROTTLED",
             "The account correlation queue is on hold.", **_throttle_details(deadline, hold, now))


def _record_throttle(db, scope, item, now, header):
    deadline = retry_after_deadline(header, now)
    current, _ = _throttle(db, scope.account_id)
    if deadline is not None:
        deadline = max(deadline, current or deadline, item.created_at)
        _change(item, now, retry_not_before=deadline)
    account_scope = Scope(scope.account_id, "@ACCOUNT", scope.actor_id, scope.channel)
    _audit(db, account_scope, now, "CORRELATION_THROTTLE", "WAITING" if deadline else "HOLD",
           "RETRY_AFTER" if deadline else "RETRY_AFTER_UNVERIFIED",
           evidence={"retry_not_before": _iso(deadline or current)})
    _queue_event(db, scope, item, now, "ACCOUNT_THROTTLE_RECORDED")


def _clear_throttle(db, scope, item, now, deadline, hold_event_id, proof):
    current, hold = _throttle(db, scope.account_id)
    _require(hold is not None and hold.id == hold_event_id, "REVISION_CONFLICT", "The account hold changed.")
    deadline = max(_utc(deadline), current or item.created_at, item.created_at)
    _change(item, now, retry_not_before=deadline)
    account_scope = Scope(scope.account_id, "@ACCOUNT", scope.actor_id, scope.channel)
    _audit(db, account_scope, now, "CORRELATION_THROTTLE", "CLEARED", "THROTTLE_VERIFIED",
           evidence={"hold_event_id": hold.id, "retry_not_before": _iso(deadline), "proof": _public(proof)})
    _queue_event(db, scope, item, now, "THROTTLE_VERIFIED")


def _close_queue(db, scope, item, now, status, settlement):
    _change(item, now, status, holds_slot=False, closed_at=max(now, item.created_at),
            settlement_json=_object(settlement))
    _queue_event(db, scope, item, now, "SLOT_SETTLED")
    if status == "COMPLETED":
        from app.regular_campaigns.correlation import record_settlement

        record_settlement(db, item.account_id, item.region, item.alpha_id, item.check_kind,
                          settlement["source_evidence"], item.job_id, now)


def _legacy_slot(db, account_id):
    if not inspect(db.connection()).has_table(LegacyCorrelation.__tablename__):
        return False
    return db.scalar(select(LegacyCorrelation.id).where(
        LegacyCorrelation.account_id == account_id, LegacyCorrelation.status == "RUNNING",
    ).limit(1)) is not None


def _account_queue(db, account_id, now, waiting_count):
    deadline, hold = _throttle(db, account_id)
    occupied = db.scalar(select(Queue.id).where(Queue.account_id == account_id, Queue.holds_slot.is_(True)))
    return {"account_slot": "HELD" if occupied or _legacy_slot(db, account_id) else "FREE", "account_waiting": waiting_count,
            **_throttle_details(deadline, hold, now)}


def _receipt_view(job):
    if job is None or job.receipt_hash is None:
        return None
    return {"id": job.receipt_hash, "received_at": _iso(job.receipt_at), "status": job.status,
            "source": job.source_branch}


def _queue_view(db, scope, item, now, *, position=None, summary=None):
    if summary is None:
        waiting = _waiting(db, scope.account_id)
        summary = _account_queue(db, scope.account_id, now, len(waiting))
        position = next((index for index, row in enumerate(waiting, 1) if row.id == item.id), None)
    job = db.get(Job, item.job_id) if item.job_id else None
    events = db.scalars(_scoped(Audit, scope).where(Audit.queue_id == item.id,
        Audit.event_type == "CORRELATION_REQUESTED").order_by(Audit.ingest_seq))
    requesters = []
    for event in events:
        requester = json.loads(event.evidence_json).get("requester")
        if requester is not None and requester["region"] == scope.region and requester not in requesters:
            requesters.append(requester)
    history = []
    prior = job
    while prior is not None:
        if receipt := _receipt_view(prior):
            history.append(receipt)
        prior = db.get(Job, prior.retry_of_job_id) if prior.retry_of_job_id else None
    return {"id": item.id, "region": item.region, "alpha_id": item.alpha_id, "check_kind": item.check_kind,
            "priority": item.priority, "position": position, "status": item.status, "revision": item.revision,
            "holds_slot": item.holds_slot, "job_id": item.job_id, "requesters": _public(requesters),
            "receipt": _receipt_view(job), "receipt_history": list(reversed(history)),
            "created_at": _iso(item.created_at), "updated_at": _iso(item.updated_at),
            "reason": _public(job.stop_reason) if job else None, "links": {},
            **{key: summary[key] for key in ("retry_not_before", "wait_seconds", "hold_reason")}}


def project_job(job, *, detail=True):
    view = {"id": job.id, "region": None if job.region == "@ACCOUNT" else job.region, "scope_key": job.scope_key,
            "source_branch": job.source_branch, "source_ref": _public(job.source_ref), "status": job.status,
            "revision": job.revision, "updated_at": _iso(job.updated_at), "state_changed_at": _iso(job.state_changed_at),
            "reason": _public(job.stop_reason), "links": {}}
    if not detail:
        return view
    seal = _read_confirmation(job)
    checkpoint = json.loads(job.checkpoint_json)
    approval = None if not seal else {
        "confirmation_id": job.confirmation_id, "confirmation_hash": job.confirmation_hash,
        "confirmed_at": _iso(job.confirmed_at), "expires_at": _iso(job.confirm_expires_at),
        "approved_send_cap": seal["approved_send_cap"], "allowed_operations": seal["allowed_operations"],
        "status": "RECORDED", "reason": None,
    }
    actions = {
        "QUEUED": ["CONFIRM", "DISPATCH", "CANCEL"],
        "RESERVED": ["CANCEL"],
        "RECEIPT_KNOWN": ["CONFIRM", "TRACK_RECEIPT", "PAUSE_TRACKING"],
        "POLLING": ["CONFIRM", "TRACK_RECEIPT", "PAUSE_TRACKING"],
        "RECONCILE_REQUIRED": ["CONFIRM", "RECONCILE", "PAUSE_TRACKING"],
    }
    return {**view, "operation_kind": job.operation_kind, "action": _public(job.action),
            "target_ref": _public(job.target_ref), "attempt_no": job.attempt_no, "retry_of_job_id": job.retry_of_job_id,
            "plan_revision": job.plan_revision, "plan_hash": job.plan_hash, "approval": approval,
            "budget": {"cap": job.send_cap, "used": job.sends_used, "remaining": job.send_cap - job.sends_used},
            "receipt": _receipt_view(job), "checkpoint": _public(checkpoint),
            "evidence": _public(json.loads(job.evidence_json)),
            "monitoring_status": ("SETTLED" if job.status in TERMINAL or job.status == "EVIDENCE_PENDING"
                                  else checkpoint.get("monitoring_status", "NONE")),
            "available_actions": actions.get(job.status, []), "terminal_at": _iso(job.terminal_at)}

def response_receipt(raw):
    """Decode a first response produced by a write-only, single-attempt transport."""
    if isinstance(raw, Mapping):
        headers = raw.get("headers") or {}
        receipt = raw.get("receipt")
        if isinstance(receipt, Mapping):
            headers = {**headers, **(receipt.get("headers") or {})}
            raw = {**raw, **receipt}
            receipt = receipt.get("location")
        pointer = next((value for key, value in headers.items() if key.lower() == "location"), None)
        pointer = pointer or raw.get("location") or raw.get("Location")
        if not pointer and isinstance(receipt, str):
            return Receipt(receipt, location=receipt.startswith(("/", "https://")))
        if not pointer:
            key = raw.get("provider_group_id") or raw.get("group_id") or raw.get("receipt_id")
            return Receipt(key, location=False) if isinstance(key, str) else None
    else:
        pointer = getattr(raw, "headers", {}).get("Location")
    return Receipt(pointer) if isinstance(pointer, str) else None


def _response_status(raw):
    if isinstance(raw, Mapping):
        status = raw.get("http_status", raw.get("status_code", raw.get("status")))
        retry = raw.get("retry_after", raw.get("retry_after_seconds"))
        headers = raw.get("headers") or {}
    else:
        status, retry, headers = getattr(raw, "status_code", None), None, getattr(raw, "headers", {})
    return status, next((value for key, value in headers.items() if key.lower() == "retry-after"), retry)


@dataclass(frozen=True)
class DispatchContext:
    """An adapter's private handoff. Use a new context for each native write attempt."""
    center: JobCenter
    scope: Scope
    job_id: str
    owner_token: str
    confirmation_id: str
    verify: Callable

    def send(self, source_branch, payload, write_once, *, receipt_from=response_receipt, proof_from=None):
        revision = self.center.start_post(self.scope, self.job_id, self.owner_token, self.confirmation_id,
                                          payload, self.verify, source_branch=source_branch)
        status = retry = None
        try:
            result = write_once()
            status, retry = _response_status(result)
            receipt = receipt_from(result)
            proof = proof_from(result) if proof_from is not None and receipt is None else None
            outcome = {"proof": proof} if proof is not None else {}
            saved = self.center.record_response(self.scope, self.job_id, self.owner_token, revision,
                                                receipt=receipt, http_status=status, retry_after=retry, **outcome)
            if proof is not None and saved["status"] == "FAILED":
                return result
        except Exception as exc:
            code = getattr(exc, "code", getattr(exc, "error_code", None))
            details = getattr(exc, "details", None)
            if (isinstance(details, Mapping) and details.get("http_status") == 429) or code == "RATE_LIMITED":
                status = 429
                retry = getattr(exc, "retry_after", retry)
            reason = code if code in {"AUTH_REQUIRED", "CAPTCHA_REQUIRED", "RATE_LIMITED"} else "RECEIPT_UNRESOLVED"
            self.center.record_response(self.scope, self.job_id, self.owner_token, revision, http_status=status,
                                        retry_after=retry, reason=reason)
            raise JobCenterError("RECONCILE_REQUIRED", "The original send needs reconciliation.") from None
        _require(saved["receipt"] is not None, "RECONCILE_REQUIRED", "The original send needs reconciliation.")
        return result

    def read(self, source_branch, read_once, *, receipt=None, operation="TRACK_RECEIPT"):
        return self.center.read_at_boundary(self.scope, self.job_id, self.owner_token, self.confirmation_id,
                                            self.verify, read_once, source_branch=source_branch,
                                            operation=operation, receipt=receipt)

    def check_dispatch(self, source_branch, *, minimum_seconds=0):
        """Guard an existing workflow's bounded live gate check before the native write."""
        with self.center.sessions() as db:
            job = _row(db, Job, self.scope, self.job_id)
            now = _utc(self.center.clock())
            _owner(job, self.owner_token, now)
            _require(job.status == "RESERVED" and job.source_branch == source_branch,
                     "STATE_CONFLICT", "The gate check does not belong to this attempt.")
            _boundary(db, job, self.confirmation_id, "DISPATCH", self.verify(db, job), now)
            _require(min(job.confirm_expires_at, job.lease_expires_at) >= now + timedelta(seconds=minimum_seconds),
                     "CONFIRMATION_REQUIRED", "The gate check exceeds the remaining authorization.")


def resolve_dispatch(resolver, source):
    """The resolver must return a context once enabled. A missing context is a hard stop."""
    context = resolver(source)
    _require(isinstance(context, DispatchContext), "CONFIRMATION_REQUIRED",
             "This native operation has no durable dispatch context.")
    return context


def acknowledged_receipt(raw, equivalent):
    """A synchronous 2xx can acknowledge a source intent with no Location header."""
    receipt = response_receipt(raw)
    status, _ = _response_status(raw)
    if receipt is None and type(status) is int and 200 <= status < 300:
        return Receipt(equivalent, location=False)
    return receipt


def bounded_read(read_once, timeout, *, native_timeout):
    """Fence legacy transports with fixed timeout settings."""
    _require(timeout >= native_timeout, "CONFIRMATION_REQUIRED", "The native read exceeds the approved window.")
    return read_once()
