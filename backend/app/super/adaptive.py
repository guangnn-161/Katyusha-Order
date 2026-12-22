"""Transactional evidence for Katyusha's native SuperAlpha optimizer."""

from contextlib import contextmanager
import json
import math
import secrets
import time
from sqlalchemy import text
from app.db import base, models as M
from app.experiment_core import repository as er
from app.experiment_core.identity import stable_json, sha256_text, canonical_expression

KIND = er.SUPER_KIND
DIMENSIONS = dict(
    selection="selections",
    combo="combos",
    universe="universes",
    neutralization="neutralizations",
    decay="decays",
    truncation="truncations",
)


def space(p):
    return {key: p[field] for key, field in DIMENSIONS.items()}


def domain_key(key, value):
    return canonical_expression(value) if key in ("selection", "combo") else value


def deduplicate(p):
    for key, field in DIMENSIONS.items():
        seen = {}
        for value in p[field]:
            seen.setdefault(domain_key(key, value), value)
        p[field] = list(seen.values())


def size(p):
    return math.prod(map(len, space(p).values()))


def settings(p, params):
    return dict(
        instrumentType=p["instrument"],
        region=p["region"],
        delay=p["delay"],
        universe=params["universe"],
        neutralization=params["neutralization"],
        decay=params["decay"],
        truncation=params["truncation"],
        testPeriod=p["test_period"],
        selectionLimit=p["selection_limit"],
        selectionHandling=p["selection_handling"],
        pasteurization="ON",
        unitHandling="VERIFY",
        nanHandling="OFF",
        maxTrade="OFF",
        visualization=False,
        language="FASTEXPR",
        check_submission=p["check_submission"],
    )


def build_super_benchmark_seed(study_payload):
    """Build an offline Heuristics seed from a validated adaptive preview protocol.

    The caller supplies the catalog snapshot, IS windows and component cohort.
    """
    params = {key: values[0] for key, values in space(study_payload).items()}
    factor = "selection" if len(study_payload["selections"]) > 1 or len(study_payload["combos"]) == 1 else "combo"
    fixed = "combo" if factor == "selection" else "selection"
    values = study_payload[DIMENSIONS[factor]]
    cap = min(study_payload["budget"], len(values))
    seed = study_payload["random_seed"]
    config = settings(study_payload, params)
    config.pop("check_submission")
    return {
        "study_type": "super_ab",
        "execution": "offline",
        "profile": {
            "instrument": config["instrumentType"], "region": config["region"], "delay": config["delay"],
            "universe": config["universe"], "neutralization": config["neutralization"], "settings": config,
        },
        "arms": [
            {"arm_id": "grid", "mode": "super_grid", "seed": seed},
            {"arm_id": "adaptive", "mode": "super_adaptive", "seed": seed},
        ],
        "baseline_arm_id": "grid",
        "comparison_factor": factor,
        "selection_rule": "validation_sharpe",
        "local_eval_cap": 2 * cap,
        "shortlist_cap": cap,
        "super_control": {
            "factor": factor, "fixed_expression": params[fixed],
            "candidate_values": list(values), "trial_cap": cap,
        },
    }


def trial_dossier_key(item):
    """Return a dossier reference for a saved alpha or an unresolved trial."""
    return item.get("alpha_id") or item.get("fingerprint")


@contextmanager
def write():
    with base.SessionLocal.begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        yield db


def runs(db, owner):
    if not owner:
        raise PermissionError
    return db.query(M.SearchRun).filter_by(owner=owner, kind=KIND)


def preview(owner, p, duplicates):
    """Intersect the stored evidence with the domain without expanding its product."""
    candidates = {k: {domain_key(k, item) for item in v} for k, v in space(p).items()}
    hits, pending = set(), set()
    with base.SessionLocal() as db:
        for trial in (
            er.super_trials(db, owner)
            .filter(M.SearchTrial.source == "brain")
            .yield_per(100)
        ):
            data = json.loads(trial.data_json)
            params = data.get("params", {})
            if any(
                k not in params or domain_key(k, params[k]) not in choices
                for k, choices in candidates.items()
            ):
                continue
            if data["settings"] != settings(p, params):
                continue
            if trial.status in er.SUPER_PENDING:
                pending.add(trial.fingerprint)
            elif er.super_evidence(trial, owner):
                hits.add(trial.fingerprint)
        total = size(p)
        hits.difference_update(pending)
        p["new_cap"] = min(p["budget"], total - len(hits) - len(pending))
        token = secrets.token_hex(16)
        digest = sha256_text(stable_json([owner, KIND, token, p]))
        run = M.SearchRun(
            owner=owner,
            kind=KIND,
            preview_id=token,
            digest=digest,
            protocol_json=stable_json(p),
            seed=p["random_seed"],
            budget=p["budget"],
        )
        db.add(run)
        db.commit()
    return dict(
        preview_id=token,
        digest=digest,
        protocol=p,
        combinations=total,
        duplicates=duplicates,
        reusable=len(hits),
        pending=len(pending),
        new_cap=p["new_cap"],
    )


def approved(db, owner, token, digest):
    run = runs(db, owner).filter_by(preview_id=token).first()
    if not run or run.digest != digest:
        raise ValueError("Unknown or changed preview")
    p = json.loads(run.protocol_json)
    if sha256_text(stable_json([owner, KIND, token, p])) != digest:
        raise ValueError("Changed protocol")
    return run, p


def reserve(owner, rid, jid, params, method, observations, ordinal):
    """Commit the lease before leaving SQLite to perform a single POST."""
    with write() as db:
        run = runs(db, owner).filter_by(run_id=rid, job_id=jid).one()
        if run.command or run.status != "running":
            return None, "cancelled"
        used = db.query(M.SearchTrial).filter_by(owner=owner, run_id=rid).count()
        if used >= run.budget or ordinal != used + 1:
            raise RuntimeError("Budget or proposal order mismatch")
        p = json.loads(run.protocol_json)
        cfg = settings(p, params)
        fp = er.super_identity(owner, params["selection"], params["combo"], cfg)
        source, cached = er.super_lease(db, owner, fp)
        if source == "pending":
            return None, "pending"
        if source == "brain" and used >= p["new_cap"]:
            fresh = (
                db.query(M.SearchTrial)
                .filter_by(owner=owner, run_id=rid, source="brain")
                .count()
            )
            if fresh >= p["new_cap"]:
                return None, "estimate_changed"
        data = dict(
            params=params,
            selection=params["selection"],
            combo=params["combo"],
            settings=cfg,
            grammar=er.SUPER_GRAMMAR,
            method=method,
            observations=observations,
            created_at=time.time(),
        )
        if cached:
            proof = er.super_evidence(cached, owner)
            data.update(
                {
                    k: proof[k]
                    for k in (
                        "alpha_id",
                        "fitness",
                        "turnover",
                        "sharpe",
                        "tests_failed",
                        "self_corr",
                        "prod_corr",
                        "powerpool_corr",
                    )
                }
            )
            data["evidence_id"] = cached.id
        trial = M.SearchTrial(
            owner=owner,
            run_id=rid,
            ordinal=ordinal,
            fingerprint=fp,
            generation=ordinal,
            phase=KIND,
            group_id=ordinal,
            status="done" if cached else "sending",
            source=source,
            data_json=stable_json(data),
        )
        db.add(trial)
        db.flush()
        return trial, source


def update(trial, status, receipt="", **metrics):
    with write() as db:
        row = (
            er.super_trials(db, trial.owner).filter(M.SearchTrial.id == trial.id).one()
        )
        if row.status not in er.SUPER_PENDING or (
            receipt and row.receipt and receipt != row.receipt
        ):
            raise ValueError("Trial already settled")
        row.status = status
        row.receipt = receipt or row.receipt
        row.data_json = stable_json(
            dict(json.loads(row.data_json), **metrics, updated_at=time.time())
        )
        trial.status, trial.receipt, trial.data_json = (
            row.status,
            row.receipt,
            row.data_json,
        )


def finish(owner, rid, jid, reason):
    with write() as db:
        run = runs(db, owner).filter_by(run_id=rid, job_id=jid).one()
        if run.command and reason not in ("unknown", "pending"):
            reason = "cancelled"
        run.status = {
            "cancelled": "cancelled",
            "session": "cancelled",
            "unknown": "blocked",
            "pending": "blocked",
            "error": "error",
            "busy": "blocked",
            "rejected": "error",
            "estimate_changed": "blocked",
        }.get(reason, "done")
        run.updated_at = time.time()
        run.checkpoint_json = stable_json(dict(reason=reason))
        return dict(optimizer_id=rid, reason=reason, status=run.status)
