"""Read a published Train-only prior and run optional post-lock Spec 027 diagnostics."""
import json
from datetime import timezone
from math import isfinite

from sqlalchemy import select

from app.db.models import OpsPlaybookSnapshot
from app.ops_center import overfit

from ..errors import CampaignError
from ..models import CampaignRun, ComparisonLock


def train_priors(profile, pool, items, references):
    permitted = set(pool["expressions"])
    sources = {ref["id"]: ref for ref in references if isinstance(ref, dict) and isinstance(ref.get("id"), str)}
    train = profile["periods"]["train"]
    result = {}
    for item in items:
        if (item.get("region") != profile["region"] or item.get("verdict") != "PASS"
                or item.get("expression") not in permitted or type(item.get("sharpe")) not in (float, int)
                or not isfinite(item["sharpe"]) or item["sharpe"] < 0.5):
            continue
        source = sources.get(item.get("source_id"), {})
        if (source.get("verified") is not True or source.get("phase") != "TRAIN" or source.get("dates") != train
                or source.get("catalog_version") != profile["version"] or source.get("region") != profile["region"]
                or source.get("settings") != profile["settings"] or source.get("contains_final") is not False
                or source.get("expression") != item["expression"] or source.get("sharpe") != item["sharpe"]
                or any(source.get(key) for key in ("final_exposed", "aggregate", "includes_final", "conflict"))):
            continue
        result[item["expression"]] = {"source": "saved_train", "score": item["sharpe"], "dates": train}
    return result


def bind_playbook(db, profile, pool, version, now):
    if version is None:
        return pool
    snapshot = db.scalar(select(OpsPlaybookSnapshot).filter_by(
        account_id=profile["owner"], region="@ACCOUNT", kind="PLAYBOOK", status="COMPLETE", version=version))
    if (not snapshot or snapshot.as_of > now.astimezone(timezone.utc).replace(tzinfo=None)
            or snapshot.created_at > now.astimezone(timezone.utc).replace(tzinfo=None)):
        raise CampaignError("PLAYBOOK_UNAVAILABLE", "The approved Playbook version is unavailable.", status=404)
    basis = json.loads(snapshot.input_json)
    saved = json.loads(snapshot.results_json)
    priors = train_priors(profile, pool, saved.get("items", []), basis.get("source_refs", []))
    proof = {"version": version, "matches": len(priors), "source": "PUBLISHED_PLAYBOOK_027",
             "reason": None if priors else "NO_VERIFIED_MATCHING_TRAIN_EVIDENCE"}
    comparison = pool.get("comparison", {})
    return {**pool, "playbook": proof, "playbook_priorities": priors, "comparison": {**comparison,
            "train_priorities": {**comparison.get("train_priorities", {}), **priors}}}


def _subjects(db, campaign, candidates, unlocked):
    if campaign.draft.get("mode") == "AB":
        frozen = db.get(ComparisonLock, campaign.id)
        if not frozen:
            return None, []
        shortlists = frozen.bundle["shortlists"]
        return frozen.digest, [row for row in candidates if unlocked.get(row.arm) and row.local_ref in shortlists.get(row.arm, ())]
    result = campaign.result or {}
    by_id = {row["dossier_id"] for row in result.get("shortlist", []) if row.get("dossier_id")}
    return result.get("locked"), [row for row in candidates if unlocked.get(row.arm) and row.id in by_id]


def _trusted_basis(run, campaign, candidate, dates, lock):
    if not run or not dates:
        return {}
    saved = (run.pool.get("overfit_evidence") or {}).get(candidate.trial, {})
    if not isinstance(saved, dict) or (saved.get("owner"), saved.get("region"), saved.get("phase"),
        saved.get("dates"), saved.get("catalog_version"), saved.get("verified"), saved.get("lock")) != (
        campaign.owner, campaign.region, "FINAL", dates, run.profile.get("version"), True, lock):
        return {}
    return saved


def evaluate(db, campaign, candidates, unlocked):
    if not campaign.draft.get("overfit"):
        return {"status": "DISABLED", "reason": "OVERFIT_NOT_REQUESTED", "subjects": []}
    lock, subjects = _subjects(db, campaign, candidates, unlocked)
    if not lock or not any(unlocked.values()):
        return {"status": "WAITING", "reason": "SHORTLIST_NOT_LOCKED", "subjects": []}
    if not subjects:
        return {"status": "INCOMPLETE", "reason": "NO_LOCKED_CANDIDATE_EVIDENCE", "lock": lock, "subjects": []}
    run = db.get(CampaignRun, campaign.id)
    dates = (campaign.preview or {}).get("schedule", {}).get("final", [])
    output = []
    for candidate in subjects:
        saved = _trusted_basis(run, campaign, candidate, dates, lock)
        grid = bool(saved) and saved.get("calendar_verified") is True
        returns = saved.get("returns")
        verified_returns = grid and saved.get("returns_verified") is True and isinstance(returns, list) and len(returns) == len(dates)
        results = {
            "dsr": overfit.deflated_sharpe_ratio(returns if verified_returns else None, saved.get("trials"),
                trials_complete=saved.get("trials_complete") is True, basis=saved.get("basis")),
            "pbo": overfit.cscv_pbo(saved.get("configurations"), dates, blocks=8, seed=42,
                                     grid_verified=grid and saved.get("cohort_verified") is True),
            "kfold": overfit.purged_kfold(saved.get("observations") or [] if grid else []),
            "regime": overfit.benchmark_regimes(dates, saved.get("closes"), saved.get("pnl"),
                preceding_session=saved.get("preceding_session"), calendar_verified=grid,
                benchmark_verified=saved.get("benchmark_verified") is True,
                pnl_verified=saved.get("pnl_verified") is True),
        }
        checks = [{"name": name, "reason": result.get("reason"),
                   "verdict": result.get("verdict", "INCOMPLETE" if result.get("reason") else "COMPLETE"),
                   "value": result.get("value"), "coverage": result.get("coverage"),
                   "source": "LOCAL_VERIFIED_027_INPUT" if saved else None} for name, result in results.items()]
        output.append({"candidate_id": candidate.id, "arm": candidate.arm, "checks": checks})
    complete = all(not check["reason"] and check["verdict"] != "INCOMPLETE" for row in output for check in row["checks"])
    return {"status": "COMPLETE" if complete else "INCOMPLETE", "reason": None if complete else "INSUFFICIENT_027_EVIDENCE",
            "lock": lock, "subjects": output, "phase": "FINAL", "period": [dates[0], dates[-1]] if dates else None,
            "method_version": overfit.METHOD_VERSION}
