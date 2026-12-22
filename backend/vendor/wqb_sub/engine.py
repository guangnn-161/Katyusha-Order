"""Finite, restartable simulation worker."""
from __future__ import annotations

import time
import math
import uuid
from collections import Counter

from .brain import WQBError


def _delay(value, fallback=1.0):
    try:
        number = float(value)
        return max(0.0, number) if math.isfinite(number) else fallback
    except (TypeError, ValueError):
        return fallback


def _settings_differences(expected, actual, path="settings"):
    if isinstance(expected, dict) and isinstance(actual, dict):
        differences = []
        for key in sorted(expected.keys() | actual.keys()):
            child = f"{path}.{key}"
            if key not in expected:
                differences.append({"path": child, "kind": "REMOTE_ONLY", "remote": actual[key]})
            elif key not in actual:
                differences.append({"path": child, "kind": "MISSING_REMOTE", "submitted": expected[key]})
            else:
                differences.extend(_settings_differences(expected[key], actual[key], child))
        return differences
    if expected != actual:
        return [{"path": path, "kind": "VALUE_MISMATCH", "submitted": expected, "remote": actual}]
    return []


class Engine:
    def __init__(self, store, client, *, clock=time.time, lease_seconds=300,
                 max_transient_failures=8):
        if (isinstance(max_transient_failures, bool) or not isinstance(max_transient_failures, int)
                or max_transient_failures < 1):
            raise ValueError("max_transient_failures must be a positive integer")
        self.store = store
        self.client = client
        self.clock = clock
        self.lease_seconds = lease_seconds
        self.max_transient_failures = max_transient_failures
        self.worker_id = str(uuid.uuid4())

    def tick(self, max_jobs=10):
        """Run one remote stage per ready job, without sleeping or resubmitting uncertainty.

        Every call is finite. A caller may invoke ticks repeatedly as a worker or
        drive them explicitly over HTTP/MCP. All waiting deadlines live in SQLite.
        """
        if isinstance(max_jobs, bool) or not isinstance(max_jobs, int) or not 1 <= max_jobs <= 1000:
            raise ValueError("max_jobs must be an integer in 1..1000")
        jobs = []
        seen = []
        # Concurrent callers may share an Engine instance; each tick still has
        # a distinct lease identity so stale results cannot replace newer work.
        owner = f"{self.worker_id}:{uuid.uuid4()}"
        for _ in range(max_jobs):
            claims = self.store.claim_ready(limit=1, worker_id=owner,
                lease_seconds=self.lease_seconds, exclude_ids=tuple(seen))
            if not claims:
                break
            job = claims[0]
            seen.append(job["id"])
            try:
                updated = self._step(job)
            except WQBError as exc:
                updated = self._handle_error(job, exc)
            except Exception:
                # Never persist arbitrary exception strings: network exceptions
                # can contain request/authentication details.
                code = "SUBMISSION_UNCERTAIN" if job["status"] == "SUBMITTING" else "WORKER_ERROR"
                updated = self._handle_error(job, WQBError(code,
                    "The operation did not return a verified response.", retry_after=5))
            jobs.append(updated)
            if updated["status"] == "AUTH_REQUIRED":
                # Do not keep probing the same expired authenticated session.
                break
        return {"processed": len(jobs), "counts": dict(Counter(j["status"] for j in jobs)),
                "jobs": jobs}

    def _finish(self, job, **fields):
        return self.store.finish_claim(job["id"], job["lease_owner"], **fields)

    def _step(self, job):
        stage = job["status"]
        if stage == "SUBMITTING":
            location = self.client.start_simulation(job["payload"])
            if not isinstance(location, str) or not location:
                raise WQBError("SUBMISSION_UNCERTAIN", "The simulation POST returned no receipt.")
            return self.store.record_submission(job["id"], job["lease_owner"], location)
        if stage == "POLLING":
            response = self.client.poll_simulation(job["simulation_url"])
            body = response.get("body")
            if not isinstance(body, dict):
                raise WQBError("INVALID_RESPONSE", "Simulation polling returned an invalid object.")
            status = str(body.get("status", "")).upper()
            if status in {"ERROR", "FAIL", "FAILED", "CANCELLED", "CANCELED"}:
                err = {"code": "SIMULATION_FAILED", "message":
                       "BRAIN reported a terminal simulation error; inspect simulation_response.",
                       "at": self.clock()}
                return self._finish(job, status="FAILED", simulation_response=body,
                    error=err, errors=[*job["errors"], err], completed_at=self.clock(),
                    consecutive_transient_failures=0)
            alpha = body.get("alpha") or body.get("alphaId") or body.get("alpha_id")
            if isinstance(alpha, dict):
                alpha = alpha.get("id")
            if alpha:
                # Persist ID before result retrieval so a restart never loses it.
                return self._finish(job, status="FETCHING_RESULT", alpha_id=str(alpha),
                    simulation_response=body, error=None,
                    consecutive_transient_failures=0,
                    next_poll_at=self.clock() + _delay(response.get("retry_after"), 0))
            if status in {"COMPLETE", "COMPLETED", "DONE"}:
                raise WQBError("MISSING_ALPHA_ID", "Completed simulation has no alpha identifier.")
            return self._finish(job, status="POLLING", simulation_response=body, error=None,
                consecutive_transient_failures=0,
                next_poll_at=self.clock() + max(1.0, _delay(response.get("retry_after"))))
        if stage == "FETCHING_RESULT":
            result = self.client.alpha(job["alpha_id"])
            if not isinstance(result, dict):
                raise WQBError("INVALID_RESPONSE", "Alpha results must be a JSON object.")
            result_id = result.get("id")
            if not result_id or not isinstance(result.get("settings"), dict):
                raise WQBError("INVALID_RESPONSE", "The alpha result has no verified identifier or settings.")
            if str(result_id) != str(job["alpha_id"]):
                raise WQBError("RESULT_ID_MISMATCH", "Alpha result identifier differs from the receipt.")
            remote_settings = result.get("settings")
            differences = _settings_differences(job["settings"], remote_settings)
            periods = {name: result[name] for name in ("is", "os", "train", "test")
                       if isinstance(result.get(name), dict)}
            return self._finish(job, status="COMPLETED", result=result,
                metrics=result.get("is") if isinstance(result.get("is"), dict) else {},
                metrics_by_period=periods, remote_settings=remote_settings,
                settings_match=not differences, settings_differences=differences,
                error=None, completed_at=self.clock(), consecutive_transient_failures=0)
        raise WQBError("INVALID_STATE", "The worker claimed an unsupported job state.")

    def _handle_error(self, job, exc):
        stage = job["status"]
        err = {"code": exc.code, "message": exc.message, "at": self.clock()}
        if exc.status is not None:
            err["status"] = exc.status
        if exc.retry_after is not None:
            err["retry_after"] = _delay(exc.retry_after)
        fields = {"error": err, "errors": [*job["errors"], err]}
        if exc.status in {401, 403} or exc.code in {"AUTH_REQUIRED", "AUTH_DENIED", "PERSONA_REQUIRED"}:
            fields.update(status="AUTH_REQUIRED", resume_status="QUEUED" if stage == "SUBMITTING" else stage)
        elif exc.status == 429 or exc.code == "RATE_LIMITED":
            self._defer(job, fields, "QUEUED" if stage == "SUBMITTING" else stage,
                        _delay(exc.retry_after, 30))
        elif stage == "SUBMITTING":
            definite_rejection = exc.status is not None and 400 <= exc.status < 500
            if definite_rejection and exc.code != "SUBMISSION_UNCERTAIN":
                fields.update(status="FAILED", completed_at=self.clock())
            else:
                fields.update(status="AMBIGUOUS", resume_status=None)
        elif exc.code in {"RETRY_LATER", "RESULT_PENDING", "WORKER_ERROR", "NETWORK_ERROR"} or (
                exc.status is not None and 500 <= exc.status < 600):
            self._defer(job, fields, stage, _delay(exc.retry_after, 5),
                        count_failure=exc.code != "RESULT_PENDING")
        else:
            fields.update(status="FAILED", completed_at=self.clock())
        return self._finish(job, **fields)

    def _defer(self, job, fields, resume_status, delay, *, count_failure=True):
        fields.update(status=resume_status, next_poll_at=self.clock() + max(1.0, delay))
        # RESULT_PENDING represents a successful HTTP response with Retry-After;
        # it is ordinary deferred progress, not a failed request.
        failures = job.get("consecutive_transient_failures", 0) + 1 if count_failure else 0
        fields["consecutive_transient_failures"] = failures
        if count_failure and failures >= self.max_transient_failures:
            fields.update(status="PAUSED", resume_status=resume_status)
            fields["error"].update(retry_limit_reached=True,
                consecutive_failures=failures, max_transient_failures=self.max_transient_failures)
