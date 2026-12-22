"""Join the local Results ledger to verified regular trials without mutating trials."""
from __future__ import annotations

import json
from collections import defaultdict

from sqlalchemy import select

from app.db import models as M
from .identity import candidate_fingerprint, configuration_fingerprint, stable_json, trial_fingerprint


def _object(raw):
    try:
        data = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


_SETTINGS = {
    "instrumentType": "instrument", "region": "region", "delay": "delay", "universe": "universe",
    "neutralization": "neutralization", "decay": "decay", "truncation": "truncation",
    "pasteurization": "pasteurization", "unitHandling": "unit_handling", "nanHandling": "nan_handling",
    "maxTrade": "max_trade", "visualization": "visualization",
}


def _matches(row, trial, result, cfg):
    # Historic v2 trials predate alpha_owner. Require a unique local owner and an
    # exact ID, expression, market, settings and recomputed fingerprint match.
    if (not row.alpha_owner or result.get("alpha_owner", row.alpha_owner) != row.alpha_owner
            or result.get("alpha_id") != row.alpha_id or result.get("expr") != row.expression
            or cfg.get("simulation_version") != "ace-sim-v2"):
        return False
    settings = _object(row.configuration_json)
    if (settings.get("language") != "FASTEXPR" or settings.get("maxPosition", "OFF") != "OFF"
            or settings.get("simulationMode", "FULL") != "FULL"
            or settings.get("testPeriod", "P0Y0M0D") != row.test_period):
        return False
    for name in ("region", "universe", "delay", "neutralization", "test_period"):
        if not (getattr(row, name) == result.get(name) == cfg.get(name)):
            return False
    for wire, key in _SETTINGS.items():
        if settings.get(wire) is None or settings[wire] != cfg.get(key):
            return False
    try:
        return (configuration_fingerprint(cfg) == trial.configuration_fingerprint
                and candidate_fingerprint(row.expression) == trial.candidate_fingerprint
                and trial_fingerprint(row.expression, cfg) == trial.fingerprint)
    except Exception:
        # The local parser may no longer accept a historic expression.
        return False


def verified_trials(db, rows):
    by_id = defaultdict(list)
    for row in rows:
        if row.alpha_id and row.alpha_owner:
            by_id[row.alpha_id].append(row)
    ids = list(by_id)
    matches = {}
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        owners = defaultdict(set)
        for aid, owner in db.execute(select(M.SimResult.alpha_id, M.SimResult.alpha_owner)
                                     .where(M.SimResult.alpha_id.in_(chunk))):
            owners[aid].add(owner)
        query = select(M.Trial, M.Configuration.payload_json).join(
            M.Configuration, M.Configuration.fingerprint == M.Trial.configuration_fingerprint
        ).where(M.Trial.alpha_id.in_(chunk), M.Trial.status == "done", M.Trial.source == "brain")
        for trial, raw in db.execute(query):
            if len(owners[trial.alpha_id]) != 1:
                continue
            result, cfg = _object(trial.result_json), _object(raw)
            for row in by_id[trial.alpha_id]:
                if _matches(row, trial, result, cfg):
                    matches[row.id] = None if row.id in matches else (trial, result)
    return {key: match for key, match in matches.items() if match}


def recover_periods(evidence, match):
    if not match:
        return
    trial, result = match
    fields = []
    for name in ("train", "test"):
        if not evidence.get(name) and isinstance(result.get(name), dict) and result[name]:
            evidence[name] = result[name]
            fields.append(name)
    if fields:
        evidence["recovered_from_trial"] = {"fields": fields, "trial_id": trial.id, "fingerprint": trial.fingerprint}


def project_results(db, rows, out):
    """Overlay lost fields on read. No implicit repairs on GET."""
    pending = [(row, item["evidence"]) for row, item in zip(rows, out, strict=True)
               if "submission_tests" in item["evidence"] and
               ("test" not in item["evidence"] or "train" not in item["evidence"])]
    matches = verified_trials(db, [row for row, _ in pending])
    for row, evidence in pending:
        recover_periods(evidence, matches.get(row.id))


def correlation_value(row, evidence):
    return {"alpha_id": row.alpha_id, "self_corr": row.self_corr, "prod_corr": row.prod_corr,
            "powerpool_corr": row.powerpool_corr, "tests_failed": row.tests_failed, "passed": row.passed_gate,
            "latest_attempt": evidence.get("latest_attempt"), "measured_at": evidence.get("measured_at", {})}


def correlation_status(row):
    return "available" if row.self_corr is not None and row.prod_corr is not None else "partial"


def project_correlations(db, trials, stored):
    """Supply historic correlation observations from verified Results when absent in Evidence."""
    linked = {trial.fingerprint: trial.alpha_id for trial in trials if trial.status == "done"}
    # A fresh run can replace a Trial in place with another alpha ID.
    stored = [e for e in stored if e.kind != "correlation" or not e.trial_fingerprint
              or not (aid := _object(e.value_json).get("alpha_id")) or linked.get(e.trial_fingerprint) == aid]
    existing = {e.context_fingerprint for e in stored if e.kind == "correlation" and e.status in ("available", "partial")}
    wanted = {t.fingerprint: t.alpha_id for t in trials if t.status == "done" and t.alpha_id
              and t.configuration_fingerprint not in existing}
    if not wanted:
        return stored
    sims = list(db.scalars(select(M.SimResult).where(M.SimResult.alpha_id.in_(list(wanted.values())),
        M.SimResult.self_corr.is_not(None) | M.SimResult.prod_corr.is_not(None))
        .order_by(M.SimResult.created_at.desc(), M.SimResult.id.desc())))
    matches = verified_trials(db, sims)
    found = []
    for row in sims:
        if row.id not in matches:
            continue
        trial, _ = matches[row.id]
        if trial.fingerprint not in wanted or trial.configuration_fingerprint in existing:
            continue
        existing.add(trial.configuration_fingerprint)
        found.append(M.Evidence(kind="correlation", trial_fingerprint=trial.fingerprint,
            context_fingerprint=trial.configuration_fingerprint, status=correlation_status(row),
            value_json=stable_json(correlation_value(row, _object(row.evidence_json))),
            assumptions_json='{"source":"verified_sim_result"}', updated_at=None))
    projected = {e.context_fingerprint for e in found}
    return found + [e for e in stored if e.kind != "correlation" or e.context_fingerprint not in projected]
