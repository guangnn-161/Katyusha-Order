"""Keep each refresh receipt separate from the most recent usable measurements."""
import json
import math
import time
from collections import Counter
from uuid import uuid4

from sqlalchemy import select

from app.db import models as M
from app.experiment_core.identity import stable_json
from app.experiment_core.result_evidence import (
    correlation_status, correlation_value, recover_periods, verified_trials,
)


TERMINAL = {"PASS", "FAIL", "WARNING"}
STATES = ("PASS", "FAIL", "WARNING", "PENDING", "ERROR")
DISTRIBUTIONS = (("self", "self_corr"), ("production", "prod_corr"))


def _numeric(value):
    return type(value) in (int, float) and math.isfinite(value) and -1 <= value <= 1


def _checks(tests):
    result = {}
    for test in tests or ():
        if not isinstance(test, dict):
            continue
        name = str(test.get("name") or test.get("test") or "SUBMISSION_CHECKS").upper()
        state = str(test.get("result") or test.get("status") or "PENDING").upper()
        if state == "WARN":
            state = "WARNING"
        result[name] = {**test, "name": name, "result": state if state in STATES else "PENDING"}
    return result


def _save_correlation(db, row, saved, trial, now):
    identity = dict(subject_fingerprint=trial.candidate_fingerprint, kind="correlation",
                    context_fingerprint=trial.configuration_fingerprint)
    item = db.scalar(select(M.Evidence).filter_by(**identity))
    if item is None:
        item = M.Evidence(**identity, created_at=now)
        db.add(item)
    item.status = correlation_status(row)
    item.trial_fingerprint = trial.fingerprint
    item.updated_at = now
    item.value_json = stable_json(correlation_value(row, saved))


def merge_refresh(db, row, response):
    now = time.time()
    saved = json.loads(row.evidence_json or "{}") if row else {}
    match = verified_trials(db, [row]).get(row.id) if row else None
    recover_periods(saved, match)
    negative = bool(row and (row.inversion_candidate or (row.sharpe is not None and row.sharpe < 0)))
    attempt = {"at": now}
    times = saved.setdefault("measured_at", {})
    for key, attr in DISTRIBUTIONS:
        dist = dict(response.get(key) or {})
        focus = dist.get("min" if negative else "max")
        if dist.get("error") or not _numeric(focus):
            attempt[key] = "ERROR" if dist.get("error") else "PENDING"
            dist["focus"] = None
        else:
            dist["focus"] = focus
            attempt[key] = "MEASURED"
            saved[key] = dist
            times[key] = now
            if row:
                setattr(row, attr, focus)
        response[key] = dist

    checks = _checks(response.get("submission_tests"))
    if not checks:
        checks["SUBMISSION_CHECKS"] = {"name": "SUBMISSION_CHECKS", "result": "PENDING"}
    successful = saved.setdefault("last_success", {})
    for name, test in _checks(saved.get("submission_tests")).items():
        if test["result"] in TERMINAL:
            successful.setdefault(name, test)
    for name, test in checks.items():
        test["updated_at"] = now
        if test["result"] in TERMINAL:
            successful[name] = test
            if row and "POWER" in name and "CORR" in name and _numeric(test.get("value")):
                row.powerpool_corr = test["value"]
                times["powerpool"] = now
    # Missing checks have no fresh verdict, even if a previous attempt returned PASS.
    omitted = [{"name": name, "result": "PENDING", "message": "Absent from latest response"}
               for name in successful if name not in checks and name != "SUBMISSION_CHECKS"]
    response.update(submission_tests=list(checks.values()), negative_direction=negative, latest_attempt=attempt)
    if row:
        saved.update(alpha_id=row.alpha_id, threshold=response.get("threshold"), latest_attempt=attempt,
                     submission_tests=[*checks.values(), *omitted])
        row.evidence_json = stable_json(saved)
        if match and (row.self_corr is not None or row.prod_corr is not None):
            _save_correlation(db, row, saved, match[0], now)
        db.add(M.AuditEvent(event_id=uuid4().hex, event_type="evidence.refresh", created_at=now,
                            candidate_fingerprint=match[0].candidate_fingerprint if match else "",
                            trial_fingerprint=match[0].fingerprint if match else "",
                            payload_json=stable_json({"result_id": row.id, **response})))
    response["omitted_checks"] = [t["name"] for t in omitted]
    return response


def summarize(results):
    counts = Counter(dict.fromkeys(STATES, 0))
    unresolved = []
    failed = 0
    for result in results:
        tests = result["submission_tests"]
        counts.update(t["result"] for t in tests)
        failed += int(any(t["result"] == "FAIL" for t in tests))
        pending = [f'{t["name"]} {t["result"]}' for t in tests if t["result"] not in TERMINAL]
        pending.extend(f"{name} missing" for name in result["omitted_checks"])
        for key, _ in DISTRIBUTIONS:
            state = result["latest_attempt"][key]
            if state != "MEASURED":
                pending.append(f"{key} distribution {state}")
        if pending:
            unresolved.append({"alpha_id": result["alpha_id"], "checks": pending})
    return {"checks": dict(counts), "complete": len(results) - len(unresolved),
            "failed_alphas": failed, "unresolved": unresolved}
