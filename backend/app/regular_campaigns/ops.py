"""Register an exact source attempt using the campaign's existing transaction."""
from app.ops_center.jobs import Scope, Settlement
from app.ops_center.service import JobTransaction

SOURCE = {"pilot": "STAGED_SIMULATION", "rescue": "RESCUE_TUNER", "robustness": "RESCUE_TUNER"}


def register_group(db, campaign, stage, group_id, manifest, now, *, simulation=False):
    # The service records attempts. Only a verified worker can cross a send boundary.
    scope = Scope(campaign.owner, campaign.region, campaign.owner, "SERVICE")
    center = JobTransaction(db, now)
    branch = manifest.get("search_source") if stage == "search" else SOURCE[stage]
    if stage == "search" and branch not in {"MEMETIC", "EVOLUTION", "HEURISTICS", "RESCUE_TUNER"}:
        raise ValueError("Unverified development source")
    return center._create(
        db, scope, now, source_branch=branch, source_ref=group_id,
        source_attempt_key=group_id, action="SIMULATE" if simulation else "OFFLINE_SIMULATION",
        target_ref=campaign.id, plan_revision=campaign.revision, plan_hash=campaign.preview["digest"],
        manifest=manifest, operation_kind="BRAIN" if simulation else "LOCAL", send_cap=int(simulation),
    )

def finish_local(db, campaign, dispatch, acknowledged, now):
    scope = Scope(campaign.owner, campaign.region, campaign.owner, "SERVICE")
    center = JobTransaction(db, now)
    job = center.get_job(scope, dispatch.job_id)
    lease = center.reserve_job(scope, job["id"], job["revision"])
    reserved = center.get_job(scope, job["id"])
    checkpoint = {"synthetic": True, "child_dispositions": acknowledged}
    settled = center.record_settlement(
        scope, job["id"], reserved["revision"], Settlement(job["id"], "LOCAL_COMPLETED", checkpoint),
        checkpoint=checkpoint, owner_token=lease,
    )
    center.complete_job(scope, job["id"], settled["revision"],
                        Settlement(job["id"], "EVIDENCE_COMPLETE", checkpoint), checkpoint=checkpoint)
