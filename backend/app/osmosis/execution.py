"""Durable confirmation, write receipts, and read-only Osmosis recovery."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from datetime import timedelta
from math import ceil
import os
import re
from socket import gethostname
from time import sleep
from uuid import UUID, uuid4

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError

from app.db.models import OsmosisApplyJob as Job, OsmosisPlan, OsmosisSnapshot
from app.db.models import OsmosisWriteReceipt as Receipt
from app.ops_center.jobs import DispatchContext, JobCenterError, acknowledged_receipt

# The mixin uses the service's canonicalization and BRAIN boundary at call time.
from . import service
from .planner import order_changes


_HASHES = ("snapshot_hash", "config_hash", "plan_hash")
_UNRESOLVED = ("SENT", "AMBIGUOUS")
_OWNED = ("RUNNING", "VERIFYING")
_STATUSES = (*_OWNED, "QUEUED", "APPLIED", "PARTIAL_APPLIED", "NEEDS_RECONCILE", "ABORTED")
_CHILD_ACTIONS = ("RESUME", "ROLLBACK")
_GROUP_FIELDS = ("dataset", "dataset_tags", "neutralization", "family", "primary_field")
_REJECTION_CODES = {
    "AUTH": "AUTH_REQUIRED", "CAPTCHA": "CAPTCHA_REQUIRED", "RATE_LIMITED": "RATE_LIMITED",
    "REJECTED": "WRITE_REJECTED",
}


def _error(code, message, details=None, *, status=None):
    return service.OsmosisServiceError(code, message, details, status_code=status)


def _worker_state(job):
    return {**job["rollback_plan_json"], "_worker_process": {"host": gethostname(), "pid": os.getpid()}}


def _worker_stopped(job):
    worker = service._serialize(job)["rollback_plan_json"].get("_worker_process") or {}
    pid = worker.get("pid")
    if worker.get("host") != gethostname() or type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        # os.kill(pid, 0) is destructive on Windows. Use a wait-only process handle.
        from ctypes import WinDLL, get_last_error, wintypes

        kernel = WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return get_last_error() == 87  # ERROR_INVALID_PARAMETER for an absent PID
        try:
            return kernel.WaitForSingleObject(handle, 0) == 0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    return False


def _scope_rows(model, account_id, scope_key):
    return select(model).where(model.account_id == account_id, model.scope_key == scope_key)


def _owned_row(db, model, account_id, record_id):
    row = db.scalar(select(model).where(model.account_id == account_id, model.id == record_id))
    if row is None:
        raise _error("NOT_FOUND", "Osmosis record was not found.")
    return row


def _receipts(db, job):
    return list(db.scalars(_scope_rows(Receipt, job.account_id, job.scope_key).where(
        Receipt.job_id == job.id,
    ).order_by(Receipt.alpha_id)))


def _holding_job(db, account_id, scope_key):
    return db.scalar(_scope_rows(Job, account_id, scope_key).where(Job.holds_scope_lock.is_(True)))


def _locked(job_id):
    return _error("SCOPE_LOCKED", "The Osmosis scope is locked.", {"holding_job_id": job_id})


def _not_ready(job_id):
    return _error("RECOVERY_NOT_READY", "The job requires completed reconciliation.",
                  {"job_id": job_id}, status=422)


def _diff(before, target, readback):
    observed = readback.get("points_by_id", {})
    outside = set(readback.get("outside_job_ids", ()))
    for alpha_id in sorted(before.keys() | target.keys() | observed.keys()):
        if alpha_id in outside or alpha_id not in target:
            status, reason = "OUTSIDE_JOB", "OUTSIDE_JOB_DRIFT"
        elif alpha_id not in observed:
            status, reason = "MISSING", "READBACK_MISSING"
        elif observed[alpha_id] != target[alpha_id]:
            status, reason = "MISMATCH", "READBACK_MISMATCH"
        else:
            status, reason = "MATCH", None
        yield {
            "alpha_id": alpha_id, "before_points": before.get(alpha_id),
            "before_present": alpha_id in before, "target_points": target.get(alpha_id),
            "target_present": alpha_id in target, "readback_points": observed.get(alpha_id),
            "readback_present": alpha_id in observed, "status": status, "reason": reason,
        }


def _job_dict(db, job):
    result = service._serialize(job)
    result.pop("owner_token")
    result["rollback_plan_json"].pop("_worker_process", None)
    result["receipts"] = [service._serialize(row) for row in _receipts(db, job)]
    result["diff"] = list(_diff(result["before_state_json"], result["target_state_json"],
                                result["readback_state_json"] or {}))
    return result


def _write_projection(state):
    alphas = {}
    for alpha_id, row in state["scope_state_json"].items():
        eligible = state["eligibility_json"].get(alpha_id, {})
        alphas[alpha_id] = {
            **{key: row[key] for key in (
                "account_id", "scope_key", "status", "hidden_sources", "points_present", "osmosis_points",
            ) if key in row},
            "type": row.get("type", row.get("alpha_type")),
            **{key: eligible[key] for key in (
                "writable", "compensated_eligible", "compensated_check", "os_checks_present", *_GROUP_FIELDS,
            ) if key in eligible},
        }
    raw_rules = state["rules_json"]
    rules = service._rule_inputs(raw_rules)
    # Observation times may change on a fresh read. Rule values, authority and version are pinned.
    stable_rules = [{**rule, "provenance": {
        key: value for key, value in (rule.get("provenance") or {}).items()
        if key not in ("as_of", "observed_at", "captured_at")
    }} for rule in rules]
    return {
        "alphas": alphas,
        "rules": sorted(stable_rules, key=service.canonical_json_bytes),
        "supports_zero_write": raw_rules.get("supports_zero_write") is True,
    }


def _projection_diff(expected, actual):
    left, right = expected["alphas"], actual["alphas"]
    return {
        "missing_ids": sorted(left.keys() - right.keys()),
        "unexpected_ids": sorted(right.keys() - left.keys()),
        "mismatched_ids": sorted(
            alpha_id for alpha_id in left.keys() & right.keys()
            if service.canonical_json_bytes(left[alpha_id]) != service.canonical_json_bytes(right[alpha_id])
        ),
        "rules_changed": service.canonical_json_bytes({k: v for k, v in expected.items() if k != "alphas"})
        != service.canonical_json_bytes({k: v for k, v in actual.items() if k != "alphas"}),
    }


def _scope_reasons(state):
    coverage = state["coverage_json"]
    reasons = []
    if state["status"] != "COMPLETE":
        reasons.append("SCOPE_INCOMPLETE")
    if coverage.get("has_conflicts") or coverage.get("conflicts") or coverage.get("group_conflict_ids"):
        reasons.append("SCAN_CONFLICT")
    return reasons


def _scope_order(before, target, config, projection):
    if projection is None or projection["alphas"].keys() != before.keys():
        raise ValueError("SCOPE_MEMBERSHIP_UNVERIFIED")
    rules, _, _, issues = service._resolve_rules(
        {"observed": projection["rules"]}, config.get("rule_overrides", []),
    )
    if issues:
        raise ValueError("SCOPE_RULES_UNVERIFIED")
    frozen = set(config["policy"]["protect_ids"]).intersection(before) | {
        alpha_id for alpha_id, alpha in projection["alphas"].items() if alpha.get("writable") is not True
    }
    return order_changes(before, target, native_cap=rules["total_points"], frozen=frozen)


def _verify_account(gateway, account_id):
    try:
        verified = gateway is not None and gateway.verify_account() == account_id
    except service.OsmosisServiceError:
        raise
    except Exception:
        verified = False
    if not verified:
        raise _error("AUTH_REQUIRED", "A verified BRAIN session for this account is required.")


def dispatch_points_write(gateway, receipt, *, dispatch: DispatchContext):
    """Send one reserved points write before any scope readback."""
    if receipt["account_id"] != dispatch.scope.account_id:
        raise JobCenterError("AUTH_REQUIRED", "The Osmosis attempt belongs to another account.")
    alpha_id, points = receipt["alpha_id"], receipt["target_points"]
    return dispatch.send(
        "OSMOSIS", {"alpha_id": alpha_id, "osmosisPoints": points},
        lambda: gateway.patch_points(alpha_id, points),
        receipt_from=lambda raw: acknowledged_receipt(raw, f"osmosis-{receipt['id']}"),
    )


def _patch_result(gateway, alpha_id, points, now):
    try:
        reply = gateway.patch_points(alpha_id, points)
    except Exception:
        reply = None
    reply = reply if isinstance(reply, Mapping) else {}
    outcome = reply.get("outcome")
    outcome = outcome if isinstance(outcome, str) else None
    status = reply.get("http_status", reply.get("raw_status"))
    status = status if type(status) is int and 100 <= status <= 599 else None
    retry = service.parse_retry_after(reply.get("retry_after_seconds", reply.get("retry_after")), now())
    if retry is not None and retry >= 2**31:
        retry = 2**31 - 1

    if outcome == "2XX" and status is not None and 200 <= status < 300:
        return "SENT", None, status, retry
    if outcome in _REJECTION_CODES and (
        (status is not None and 400 <= status < 500 and status not in (408, 425))
        or (status is None and reply.get("definitively_rejected") is True)
    ):
        code = "FORBIDDEN" if outcome == "REJECTED" and status == 403 else _REJECTION_CODES[outcome]
        return "FAILED", code, status, retry
    return "AMBIGUOUS", "AMBIGUOUS_WRITE", status, retry


def _make_readback(state, before, target, receipts, now, reasons):
    points = state["points_by_id"] if state is not None else {}
    missing = sorted(target.keys() - points.keys())
    unexpected = sorted(points.keys() - target.keys())
    sent = {row.alpha_id: row for row in receipts if row.sent_at is not None}
    outside = set(unexpected)
    for alpha_id in points.keys() & before.keys():
        receipt = sent.get(alpha_id)
        if receipt is None or receipt.status == "FAILED":
            if points[alpha_id] != before[alpha_id]:
                outside.add(alpha_id)
        elif receipt.status == "CONFIRMED" and points[alpha_id] != target[alpha_id]:
            outside.add(alpha_id)
    if missing:
        reasons.append("READBACK_MISSING")
    if outside:
        reasons.append("OUTSIDE_JOB_DRIFT")
    stamp = service._iso(now)
    return {
        "points_by_id": points, "complete": state is not None and not missing and not _scope_reasons(state),
        "missing_ids": missing, "mismatched_ids": sorted(
            alpha_id for alpha_id in points.keys() & target.keys() if points[alpha_id] != target[alpha_id]
        ),
        "unexpected_ids": unexpected, "outside_job_ids": sorted(outside),
        "observed_at": stamp, "as_of": stamp, "source": "BRAIN",
        "uncertain_reasons": reasons, "reasons": reasons,
    }


def _resolve_receipt(row, points, now, *, reconcile, settled):
    if row.status not in (*_UNRESOLVED, "FAILED"):
        return
    present = row.alpha_id in points
    observed = points.get(row.alpha_id)
    if present:
        row.readback_points, row.readback_at, row.updated_at = observed, now, now
    if row.status == "FAILED":
        return
    if present and observed == row.target_points:
        row.status, row.error_code, row.resolved_at = "CONFIRMED", None, now
    elif present and observed == row.before_points and settled:
        row.status, row.error_code, row.resolved_at = "FAILED", "UNAPPLIED_AFTER_SETTLE", now
    elif reconcile or row.status == "SENT":
        row.status = "AMBIGUOUS"
        row.error_code = "AMBIGUOUS_WRITE" if reconcile else (
            "READBACK_MISMATCH" if present else "READBACK_MISSING"
        )
    row.updated_at = now


class _OsmosisExecution:
    @contextmanager
    def _execution_transaction(self):
        with self._session_factory() as db, db.begin():
            db.execute(text("BEGIN IMMEDIATE"))
            yield db

    def get_job(self, account_id, job_id) -> dict:
        with self._session_factory() as db:
            return _job_dict(db, _owned_row(db, Job, account_id, job_id))

    def list_jobs(self, account_id, scope_key=None, status=None, limit=50) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 200 or (status is not None and status not in _STATUSES):
            raise _error("INVALID_REQUEST", "Invalid job status or limit.", status=400)
        query = select(Job).where(Job.account_id == account_id)
        if scope_key is not None:
            query = query.where(Job.scope_key == service._scope_key(scope_key))
        if status is not None:
            query = query.where(Job.status == status)
        with self._session_factory() as db:
            rows = db.scalars(query.order_by(Job.created_at.desc(), Job.id).limit(limit))
            return [_job_dict(db, row) for row in rows]

    def _check_policy(self, db, account_id, scope_key, config):
        pinned = config.get("policy", {})
        current = self._policies(db, account_id, scope_key, include_inactive=False)
        if pinned.get("version") != service.sha256_canonical(current):
            raise _error("SNAPSHOT_CHANGED", "The active Osmosis policy changed after preview.",
                         {"reason": "POLICY_CHANGED"})

    def _load_seal(self, db, row, hashes):
        plan = service._serialize(row)
        if row.status != "SEALED" or row.feasibility != "FEASIBLE":
            raise _error("PLAN_BLOCKED", "The plan is blocked.", plan["allocation_json"].get("diagnostics"))
        config, allocation = plan["config_json"], plan["allocation_json"]
        snapshot = service._serialize(db.scalars(_scope_rows(OsmosisSnapshot, row.account_id, row.scope_key).where(
            OsmosisSnapshot.id == row.snapshot_id,
        )).one())
        account_scope = row.account_id, row.scope_key
        actual_snapshot = service.compute_snapshot_hash(
            *account_scope, snapshot["as_of"], snapshot["status"],
            *(snapshot[key] for key in service._SNAPSHOT_OBJECTS),
        )
        actual_config = service.compute_config_hash(*account_scope, config)
        actual_plan = service.compute_plan_hash(
            *account_scope, row.action, service.plan_snapshot_hash(snapshot, config), actual_config, row.feasibility,
            allocation, plan["target_state_json"], plan["rollback_plan_json"],
        )
        if ((actual_snapshot, actual_config, actual_plan) != hashes
                or tuple(plan[key] for key in _HASHES) != hashes
                or snapshot["snapshot_hash"] != actual_snapshot
                or (config.get("action"), config.get("method")) != (row.action, row.method)):
            raise _error("HASH_MISMATCH", "The confirmed seal does not match the persisted plan.")
        if row.action == "APPLY":
            report = plan["comparison_report_json"] or {}
            manifest = config.get("manifest") or {}
            blockers = (report.get("blockers") or manifest.get("blockers") or allocation.get("post_checks")
                        or [item for item in allocation.get("diagnostics", ()) if item.get("code") != "POLICY_CONFLICT"])
            if not plan["comparison_report_json"] or blockers:
                raise _error("PLAN_BLOCKED", "Mandatory Apply checks did not pass.", blockers)
        return plan, snapshot

    def _lineage(self, db, parent):
        lineage, seen = [], set()
        while parent is not None:
            if parent.id in seen:
                raise _not_ready(parent.id)
            seen.add(parent.id)
            lineage.append(parent)
            if parent.parent_job_id is None:
                break
            previous_id = parent.parent_job_id
            parent = db.scalar(_scope_rows(Job, parent.account_id, parent.scope_key).where(Job.id == previous_id))
            if parent is None:
                raise _not_ready(previous_id)
        return lineage

    def _recovery_evidence(self, db, job, statuses):
        if job.owner_token is not None:
            raise _locked(job.id)
        readback = service._serialize(job)["readback_state_json"]
        if (job.status not in statuses or job.reconciled_at is None or not readback
                or readback.get("complete") is not True
                or any(row.status in _UNRESOLVED for row in _receipts(db, job))):
            raise _not_ready(job.id)
        return readback

    def _confirm_job(self, account_id, plan_id, confirmation_id, hashes):
        with self._execution_transaction() as db:
            row = _owned_row(db, OsmosisPlan, account_id, plan_id)
            scope_key = row.scope_key
            existing = db.scalar(_scope_rows(Job, account_id, scope_key).where(Job.confirmation_id == confirmation_id))
            if existing is not None:
                if ((existing.plan_id, existing.action) != (plan_id, row.action)
                        or tuple(getattr(existing, key) for key in _HASHES) != hashes):
                    raise _error("HASH_MISMATCH", "This confirmation ID already belongs to a different seal.")
                return _job_dict(db, existing), None
            plan, snapshot = self._load_seal(db, row, hashes)
            config = plan["config_json"]
            self._check_policy(db, account_id, scope_key, config)
            before, target = plan["allocation_json"].get("before"), plan["target_state_json"]
            parent = None
            deadline = origin = None
            if row.action in _CHILD_ACTIONS:
                context = config.get("parent_context") or {}
                parent_id = context.get("parent_job_id")
                parent = db.scalar(_scope_rows(Job, account_id, scope_key).where(Job.id == parent_id))
                if parent is None or config.get("parent_job_id") != parent_id:
                    raise _not_ready(parent_id)
                statuses = ("PARTIAL_APPLIED",) if row.action == "RESUME" else ("APPLIED", "PARTIAL_APPLIED")
                readback = self._recovery_evidence(db, parent, statuses)
                if (context.get("readback_hash") != service.sha256_canonical(readback)
                        or context.get("readback") != readback):
                    raise _error("SNAPSHOT_CHANGED", "The parent's reconciled readback changed.")
                expected_points = readback["points_by_id"]
                projection = readback.get("write_projection")
                origin = self._lineage(db, parent)[-1].id
                deadline = parent.retry_not_before
                if context.get("retry_not_before"):
                    pinned = service._timestamp(context["retry_not_before"]).replace(tzinfo=None)
                    deadline = max(deadline, pinned) if deadline is not None else pinned
            else:
                expected_points = service._before_points(snapshot["scope_state_json"])
                projection = _write_projection(snapshot) if snapshot["status"] == "COMPLETE" else None

            if (not isinstance(before, dict) or not isinstance(target, dict) or before != expected_points
                    or before.keys() != target.keys() or any(
                        points is not None and not service._is_points(points)
                        for points in (*before.values(), *target.values())
                    )):
                raise _error("HASH_MISMATCH", "The sealed before and target do not describe the same known scope.")

            try:
                order = _scope_order(before, target, config, projection)
            except ValueError as exc:
                raise _error("PLAN_BLOCKED", "The sealed scope cannot be safely ordered.", {"reason": str(exc)}) from None

            job_id, now = str(uuid4()), self._now()
            holder = _holding_job(db, account_id, scope_key)
            transferred_id = None
            if holder is not None:
                if parent is None or holder.id != parent.id or parent.status != "PARTIAL_APPLIED":
                    raise _locked(holder.id)
                parent.holds_scope_lock = False
                parent.updated_at = now
                transferred_id = parent.id
                db.flush()
            job = Job(
                id=job_id, account_id=account_id, scope_key=scope_key, plan_id=plan_id,
                parent_job_id=parent.id if parent is not None else None, action=row.action, status="QUEUED",
                holds_scope_lock=True, owner_token=None, confirmation_id=confirmation_id,
                **dict(zip(_HASHES, hashes)), before_state_json=service._dump(before),
                target_state_json=service._dump(target), retry_not_before=deadline,
                rollback_plan_json=service._dump({**plan["rollback_plan_json"], "origin_job_id": origin or job_id,
                                                 "transferred_parent_lock": transferred_id is not None}),
                created_at=now, confirmed_at=now, updated_at=now,
            )
            db.add(job)
            try:
                db.flush()
            except IntegrityError as exc:
                reason = str(exc.orig)
                if ("uq_osmosis_apply_jobs_scope_lock" in reason
                        or reason.endswith("osmosis_apply_jobs.account_id, osmosis_apply_jobs.scope_key")):
                    raise _locked(holder.id if holder is not None else None) from None
                raise
            db.add_all(Receipt(
                id=str(uuid4()), account_id=account_id, scope_key=scope_key, job_id=job_id,
                status="PENDING", created_at=now, updated_at=now, alpha_id=change["alpha_id"],
                before_points=change["before_points"], target_points=change["target_points"],
            ) for change in order["changes"])
            db.flush()
            return _job_dict(db, job), (config, projection, order)

    def confirm_and_execute_plan(
        self, account_id, plan_id, confirmation_id, snapshot_hash, config_hash, plan_hash,
        *, gateway=None, run_dispatch=True,
    ) -> dict:
        try:
            confirmation_id = str(UUID(confirmation_id))
        except (AttributeError, TypeError, ValueError):
            raise _error("INVALID_REQUEST", "confirmation_id must be a UUID.", status=400) from None
        hashes = snapshot_hash, config_hash, plan_hash
        if any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value) for value in hashes):
            raise _error("INVALID_REQUEST", "Seal hashes must be 64 lowercase hexadecimal digits.", status=400)
        job, execution = self._confirm_job(account_id, plan_id, confirmation_id, hashes)
        if execution is None or not run_dispatch:
            return job
        gateway = self._gateway if gateway is None else gateway
        config, projection, order = execution
        token = str(uuid4())
        with self._execution_transaction() as db:
            now = self._now()
            claimed = db.execute(update(Job).where(
                Job.id == job["id"], Job.status == "QUEUED", Job.owner_token.is_(None),
            ).values(status="RUNNING", owner_token=token, started_at=now, updated_at=now,
                     rollback_plan_json=service._dump(_worker_state(job))))
            if claimed.rowcount != 1:
                raise _locked(job["id"])
        try:
            self._preflight(job, config, projection, gateway)
            return self._dispatch(job, config, token, gateway, projection, order)
        except service.OsmosisServiceError as exc:
            if self._abort_unstarted(job, token, exc):
                exc.diagnostics = {**(exc.diagnostics or {}), "job_id": job["id"]}
                raise
            self._park_owner(job["id"], token, exc.error_code)
            raise
        except BaseException:
            self._park_owner(job["id"], token, "BRAIN_UNAVAILABLE")
            raise

    def _owner(self, db, job_id, token, status=None):
        row = db.get(Job, job_id)
        if not row.holds_scope_lock or row.owner_token != token or (status is not None and row.status != status):
            raise _locked(job_id)
        return row

    def _abort_unstarted(self, job, token, error):
        with self._execution_transaction() as db:
            row = db.get(Job, job["id"])
            if (row.owner_token != token or row.status != "RUNNING"
                    or any(receipt.sent_at is not None for receipt in _receipts(db, row))):
                return False
            now = self._now()
            row.status, row.holds_scope_lock, row.owner_token = "ABORTED", False, None
            row.error_code, row.finished_at, row.updated_at = error.error_code, now, now
            if job["rollback_plan_json"].get("transferred_parent_lock"):
                db.flush()
                parent = db.get(Job, row.parent_job_id)
                parent.holds_scope_lock, parent.updated_at = True, now
            return True

    def _park_owner(self, job_id, token, code):
        with self._execution_transaction() as db:
            now = self._now()
            db.execute(update(Job).where(Job.id == job_id, Job.owner_token == token).values(
                status="NEEDS_RECONCILE", owner_token=None, error_code=code,
                reconciled_at=None, finished_at=now, updated_at=now,
            ))

    def _preflight(self, job, config, expected, gateway):
        account, scope = job["account_id"], job["scope_key"]
        _verify_account(gateway, account)
        deadline = job["retry_not_before"]
        if deadline is not None:
            delay = ceil((service._timestamp(deadline).replace(tzinfo=None) - self._now()).total_seconds())
            if delay > 0:
                raise _error("RATE_LIMITED", "The parent job's retry delay is still active.",
                             {"retry_not_before": deadline, "retry_after_seconds": delay})
        with self._session_factory() as db:
            self._check_policy(db, account, scope, config)
        try:
            state = service._read_scope_state(gateway, account, scope)
            _verify_account(gateway, account)
            reasons = _scope_reasons(state)
            if state["coverage_json"].get("eligibility_errors"):
                reasons.append("ELIGIBILITY_UNAVAILABLE")
            if state["rules_json"].get("error_code") or expected is None:
                reasons.append("RULES_OR_PROJECTION_UNAVAILABLE")
            diff = _projection_diff(expected, _write_projection(state)) if expected is not None else {}
            if state["points_by_id"] != job["before_state_json"]:
                reasons.append("POINTS_CHANGED")
            protected = set(config["policy"]["protect_ids"])
            blocked_ids = sorted(
                receipt["alpha_id"] for receipt in job["receipts"]
                if receipt["alpha_id"] in protected
                or state["eligibility_json"].get(receipt["alpha_id"], {}).get("writable") is not True
            )
            if blocked_ids:
                diff["blocked_ids"] = blocked_ids
                reasons.append("WRITE_ELIGIBILITY_CHANGED")
        except service.OsmosisServiceError:
            raise
        except Exception:
            diff, reasons = {}, ["SCOPE_UNAVAILABLE"]
        if reasons or any(diff.values()):
            raise _error("SNAPSHOT_CHANGED", "The fresh scope could not be verified against the sealed before state.",
                         {**diff, "uncertain_reasons": reasons})

    def _record_intent(self, job, config, token, gateway, receipt):
        account, scope = job["account_id"], job["scope_key"]
        interval = float(config.get("pace", {}).get("min_interval_seconds", 0))
        while True:
            _verify_account(gateway, account)
            with self._execution_transaction() as db:
                self._owner(db, job["id"], token, "RUNNING")
                self._check_policy(db, account, scope, config)
                now = self._now()
                last_sent = db.scalar(select(func.max(Receipt.sent_at)).where(
                    Receipt.account_id == account,
                )) if interval > 0 else None
                wait = interval - (now - last_sent).total_seconds() if last_sent is not None else 0
                if wait <= 0:
                    result = db.execute(update(Receipt).where(
                        Receipt.id == receipt["id"], Receipt.job_id == job["id"], Receipt.status == "PENDING",
                    ).values(status="SENT", sent_points=receipt["target_points"], sent_at=now, updated_at=now))
                    if result.rowcount != 1:
                        raise _locked(job["id"])
                    return
            sleep(min(wait, 60))

    def _dispatch(self, job, config, token, gateway, projection, order):
        sent = False
        receipts = {receipt["alpha_id"]: receipt for receipt in job["receipts"]}
        changes = order["changes"]
        reductions = sum(change["phase"] == "REDUCTION" for change in changes)
        phase_failure = None
        for index, change in enumerate(changes):
            if index == reductions and reductions:
                phase_target = {**job["before_state_json"], **{
                    entry["alpha_id"]: entry["target_points"] for entry in changes[:reductions]
                }}
                phase_failure = self._verify_reductions(
                    job, token, gateway, projection, phase_target, order["total_after_reductions"],
                )
                if phase_failure is not None:
                    break
            receipt = receipts[change["alpha_id"]]
            try:
                self._record_intent(job, config, token, gateway, receipt)
            except service.OsmosisServiceError as exc:
                if not sent:
                    raise
                with self._execution_transaction() as db:
                    self._owner(db, job["id"], token, "RUNNING").error_code = exc.error_code
                break
            sent = True
            status, code, http_status, retry = _patch_result(
                gateway, receipt["alpha_id"], receipt["target_points"], self._now,
            )
            with self._execution_transaction() as db:
                row = self._owner(db, job["id"], token, "RUNNING")
                write = db.get(Receipt, receipt["id"])
                now = self._now()
                write.status, write.error_code, write.updated_at = status, code, now
                write.http_status, write.response_at = http_status, now if http_status is not None else None
                write.retry_after_seconds = retry
                if status == "FAILED":
                    write.resolved_at = now
                if code is not None:
                    row.error_code, row.updated_at = code, now
                    if retry is not None:
                        row.retry_not_before = now + timedelta(seconds=retry)
            if status != "SENT":
                break
        with self._execution_transaction() as db:
            row = self._owner(db, job["id"], token, "RUNNING")
            row.status, row.updated_at = "VERIFYING", self._now()
        return self._verify(job, token, gateway, phase_failure=phase_failure)

    def _readback_scope(self, job, gateway):
        account, scope = job["account_id"], job["scope_key"]
        try:
            _verify_account(gateway, account)
            state = service._read_scope_state(gateway, account, scope)
            _verify_account(gateway, account)
            reasons = _scope_reasons(state)
            if state["rules_json"].get("error_code"):
                reasons.append("RULES_OR_PROJECTION_UNAVAILABLE")
            if state["coverage_json"].get("eligibility_errors"):
                reasons.append("ELIGIBILITY_UNAVAILABLE")
            projection = _write_projection(state) if not reasons else None
            return state, projection, reasons
        except service.OsmosisServiceError as exc:
            return None, None, [exc.error_code]
        except Exception:
            return None, None, ["BRAIN_UNAVAILABLE"]

    def _verify_reductions(self, job, token, gateway, expected, target, subtotal):
        state, projection, reasons = self._readback_scope(job, gateway)
        expected = {**expected, "alphas": {
            alpha_id: {**alpha, "osmosis_points": target[alpha_id]}
            for alpha_id, alpha in expected["alphas"].items()
        }}
        diff = _projection_diff(expected, projection) if projection is not None else {}
        points = state["points_by_id"] if state is not None else {}
        observed_total = sum(p or 0 for p in points.values())
        if points != target or observed_total != subtotal:
            reasons.append("PHASE_ONE_POINTS_MISMATCH")
        if any(diff.values()):
            reasons.append("PHASE_ONE_SCOPE_CHANGED")
        with self._execution_transaction() as db:
            row = self._owner(db, job["id"], token, "RUNNING")
            receipts, now = _receipts(db, row), self._now()
            readback = _make_readback(state, job["before_state_json"], target, receipts, now, reasons.copy())
            row.readback_state_json = service._dump({**readback, "phase_one": {
                **readback, "verified": not reasons, "projection_diff": diff,
                "target_total": subtotal, "observed_total": observed_total,
            }})
            if not reasons:
                for receipt in receipts:
                    _resolve_receipt(receipt, points, now, reconcile=False, settled=False)
        return (state, projection, reasons) if reasons else None

    def _verify(self, job, token, gateway, *, reconcile=False, assume_settled=False, phase_failure=None):
        state, projection, reasons = phase_failure or self._readback_scope(job, gateway)
        settled = reconcile and (assume_settled or getattr(gateway, "settled", False) is True)
        with self._execution_transaction() as db:
            row = self._owner(db, job["id"], token, "VERIFYING")
            receipts, now = _receipts(db, row), self._now()
            verified_scope = not reasons
            readback = _make_readback(state, job["before_state_json"], job["target_state_json"], receipts, now, reasons)
            prior_readback = service._serialize(row)["readback_state_json"] or {}
            if "phase_one" in prior_readback:
                readback["phase_one"] = prior_readback["phase_one"]
            if projection is not None:
                readback["write_projection"] = projection
            # A conflicting duplicate scan cannot establish the result of a send.
            if "SCAN_CONFLICT" not in reasons:
                for receipt in receipts:
                    _resolve_receipt(receipt, readback["points_by_id"], now, reconcile=reconcile,
                                     settled=settled and readback["complete"])
            unresolved = any(receipt.status in _UNRESOLVED for receipt in receipts)
            if unresolved:
                reasons.append("AMBIGUOUS_WRITE")
            if not verified_scope or not readback["complete"] or readback["outside_job_ids"] or unresolved:
                row.status = "NEEDS_RECONCILE"
                row.reconciled_at = None
                row.error_code = row.error_code or reasons[0]
            else:
                row.status = "PARTIAL_APPLIED" if readback["mismatched_ids"] else "APPLIED"
                row.reconciled_at = now
            row.readback_state_json = service._dump(readback)
            row.holds_scope_lock, row.owner_token = row.status != "APPLIED", None
            row.finished_at = row.updated_at = now
            return _job_dict(db, row)

    def reconcile_job(self, account_id, job_id, *, gateway=None, assume_settled=False) -> dict:
        gateway = self._gateway if gateway is None else gateway
        token = str(uuid4())
        with self._execution_transaction() as db:
            row = _owned_row(db, Job, account_id, job_id)
            if row.status in _OWNED:
                if not _worker_stopped(row):
                    raise _locked(job_id)
            elif row.status not in ("NEEDS_RECONCILE", "PARTIAL_APPLIED") or not row.holds_scope_lock:
                raise _not_ready(job_id)
            if gateway is None:
                raise _error("AUTH_REQUIRED", "A verified BRAIN session for this account is required.")
            job = service._serialize(row)
            claim = db.execute(update(Job).where(
                Job.id == job_id, Job.status == row.status, Job.owner_token == row.owner_token,
                Job.holds_scope_lock.is_(True),
            ).values(status="VERIFYING", owner_token=token, reconciled_at=None, updated_at=self._now(),
                     rollback_plan_json=service._dump(_worker_state(job))))
            if claim.rowcount != 1:
                raise _locked(job_id)
        try:
            return self._verify(job, token, gateway, reconcile=True, assume_settled=assume_settled is True)
        except BaseException:
            self._park_owner(job_id, token, "BRAIN_UNAVAILABLE")
            raise

    def release_job_lock(self, account_id, job_id) -> dict:
        with self._execution_transaction() as db:
            row = _owned_row(db, Job, account_id, job_id)
            try:
                self._recovery_evidence(db, row, ("PARTIAL_APPLIED",))
            except service.OsmosisServiceError as exc:
                if exc.error_code == "RECOVERY_NOT_READY":
                    raise _error("RECONCILE_REQUIRED", "Reconcile the job before releasing the scope lock.",
                                 {"job_id": job_id}, status=409) from None
                raise
            if row.holds_scope_lock:
                row.holds_scope_lock, row.updated_at = False, self._now()
            return _job_dict(db, row)

    def _preview_child(self, account_id, job_id, action):
        with self._session_factory() as db:
            parent = _owned_row(db, Job, account_id, job_id)
            statuses = ("PARTIAL_APPLIED",) if action == "RESUME" else ("APPLIED", "PARTIAL_APPLIED")
            readback = self._recovery_evidence(db, parent, statuses)
            lineage = self._lineage(db, parent)
            origin = service._serialize(lineage[-1])
            parent = service._serialize(parent)
            plan = service._serialize(_owned_row(db, OsmosisPlan, account_id, parent["plan_id"]))
            snapshot = service._serialize(_owned_row(db, OsmosisSnapshot, account_id, plan["snapshot_id"]))
            policy = self._policies(db, account_id, parent["scope_key"], include_inactive=False)
            changed = {receipt.alpha_id for ancestor in lineage for receipt in _receipts(db, ancestor)
                       if receipt.status == "CONFIRMED"} if action == "ROLLBACK" else set()

        before = readback["points_by_id"]
        target = dict(before)
        diagnostics = []
        projection = readback.get("write_projection")
        if projection is None or readback.get("outside_job_ids") or readback.get("unexpected_ids"):
            diagnostics.append(service._diagnostic("SNAPSHOT_CHANGED", "recovery", "A fresh scope preview is required."))
        config = plan["config_json"]
        parent_capability = config.get("supports_zero_write") is True or (
            config.get("effective_rules", {}).get("supports_zero_write") is True
        )
        if action == "RESUME":
            target = parent["target_state_json"]
            if before.keys() != target.keys():
                diagnostics.append(service._diagnostic("SNAPSHOT_CHANGED", "recovery", "The scope membership changed."))
                target = dict(before)
        else:
            restore = origin["before_state_json"]
            for alpha_id in sorted(changed & before.keys() & restore.keys()):
                target[alpha_id] = restore[alpha_id]

        protected = set(policy["protect_ids"])
        blacklisted = set(policy["blacklist_ids"]) if action == "RESUME" and origin["action"] == "APPLY" else set()
        for alpha_id, points in target.items():
            if points == before[alpha_id]:
                continue
            alpha = (projection or {}).get("alphas", {}).get(alpha_id, {})
            reason = None
            if alpha_id in protected:
                reason = "PROTECTED"
            elif alpha_id in blacklisted and (points or 0) > (before[alpha_id] or 0):
                reason = "BLACKLISTED"
            elif alpha.get("writable") is not True:
                reason = "NOT_WRITABLE"
            elif points == 0 and not (
                parent_capability or (projection or {}).get("supports_zero_write") is True
            ):
                reason = "ZERO_WRITE_UNVERIFIED"
            if reason is not None:
                code = "ROLLBACK_UNSUPPORTED" if action == "ROLLBACK" else "PLAN_BLOCKED"
                diagnostics.append(service._diagnostic(code, "recovery", "The exact recovery write is unavailable.",
                                                       alpha_id=alpha_id, reason=reason))

        config = {
            **config, "action": action, "policy": {**policy, "version": service.sha256_canonical(policy)},
            "parent_job_id": job_id,
            "parent_context": {
                "account_id": account_id, "scope_key": parent["scope_key"], "parent_job_id": job_id,
                "origin_job_id": origin["id"], "readback_hash": service.sha256_canonical(readback),
                "readback": readback, "original_target": parent["target_state_json"],
                "retry_not_before": parent["retry_not_before"],
            },
        }
        order = {"changes": []}
        if not diagnostics:
            try:
                order = _scope_order(before, target, config, projection)
            except ValueError as exc:
                diagnostics.append(service._diagnostic(
                    "PLAN_BLOCKED", "ordering", "The recovery scope cannot be safely ordered.", reason=str(exc),
                ))
        allocation = {"before": before, "shortlist": [], **order, "post_checks": [],
                      "diagnostics": diagnostics, "no_op": not order["changes"]}
        plan_id = self._save_plan(snapshot, config, allocation, "BLOCKED" if diagnostics else "FEASIBLE", target)
        return self.get_plan(account_id, plan_id)

    def preview_resume_plan(self, account_id, job_id) -> dict:
        return self._preview_child(account_id, job_id, "RESUME")

    def preview_rollback_plan(self, account_id, job_id) -> dict:
        return self._preview_child(account_id, job_id, "ROLLBACK")
