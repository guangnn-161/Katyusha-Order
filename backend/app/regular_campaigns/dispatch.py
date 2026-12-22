
"""Durable simulation groups and exact campaign manifests."""
from uuid import uuid4

from sqlalchemy import select

from app.db.models import OpsDurableJob
from app.ops_center import jobs
from app.ops_center.service import JobTransaction
from . import dossier, groups, ledger
from .approvals import manifest_of
from .identity import digest, trial_key
from .models import Dispatch, GroupWork, Member
from .pipeline import Pipeline


class WaitingForEvidence(Exception):
    pass


def plan_group(db, campaign, stage, outgoing, now, *, basis=None, warnings=(), arm=None, order=None, branch=None):
    trials = [item["trial"] for item in outgoing]
    key = basis or digest([stage, trials])
    existing = db.scalar(select(GroupWork).filter_by(campaign_id=campaign.id, basis=key))
    if existing:
        return existing
    manifest = {
        "payload": outgoing, "trials": trials, "stage": stage,
        "budget_key": campaign.id + ":" + key, "source_send_cap": 1,
        "scope": campaign.region, "warnings": sorted(warnings),
    }
    if arm is not None:
        manifest.update(arm=arm, dispatch_order=order)
    if branch is not None:
        manifest.update(search_source=branch, development_expires_at=outgoing[0]["candidate"]["expires_at"])
    dispatch = groups.register(db, campaign, stage, trials, now, manifest=manifest)
    work = GroupWork(dispatch_id=dispatch.id, campaign_id=campaign.id, basis=key, stage=stage)
    db.add(work)
    db.flush()
    return work


def view(db, campaign, dispatch, work, job):
    manifest = manifest_of(job)
    members = {row.trial: row.state for row in db.scalars(select(Member).filter_by(dispatch_id=dispatch.id))}
    approved = jobs.project_job(job)["approval"]
    return dict(id=job.id, status=job.status, revision=job.revision, stage=work.stage,
                manifest=[{"trial": item["trial"], "candidate": jobs._public(item["candidate"])}
                          for item in manifest["payload"]], digest=digest(manifest), warnings=manifest["warnings"],
                arm=manifest.get("arm", "SINGLE"),
                alpha_id=manifest.get("alpha_id"),
                sends=job.sends_used, source_charged=sum(
                    int(entry["attempts"][-1]["charged"]) for entry in work.source_attempts.values()
                ), reason=jobs._public(work.blocking or job.stop_reason),
                wait_until=work.wait_until, approval=approved,
                updated_at=jobs._iso(job.updated_at), state_changed_at=jobs._iso(job.state_changed_at),
                members=[{"trial": trial, "state": members[trial]} for trial in manifest["trials"]])


def list_views(db, campaign):
    rows = db.execute(select(Dispatch, GroupWork, OpsDurableJob).join(
        GroupWork, GroupWork.dispatch_id == Dispatch.id,
    ).join(OpsDurableJob, OpsDurableJob.id == Dispatch.job_id).where(
        Dispatch.campaign_id == campaign.id,
    ).order_by(OpsDurableJob.created_at, Dispatch.id))
    return [view(db, campaign, *row) for row in rows]


def settle(db, campaign, work, job, now, *, owner_token=None):
    members = list(db.scalars(select(Member).filter_by(dispatch_id=work.dispatch_id)))
    if any(row.state == "HELD" for row in members):
        return
    scope = jobs.Scope(campaign.owner, campaign.region, campaign.owner, "WORKER")
    center = JobTransaction(db, now)
    checkpoint = {"child_dispositions": {row.trial: row.state for row in members}}
    if job.status in {"RECEIPT_KNOWN", "POLLING"}:
        center.record_settlement(scope, job.id, job.revision, jobs.Settlement(job.id, "COMPLETED", checkpoint),
                                 checkpoint=checkpoint, owner_token=owner_token)
    if job.status == "EVIDENCE_PENDING":
        center.complete_job(scope, job.id, job.revision, jobs.Settlement(job.id, "EVIDENCE_COMPLETE", checkpoint),
                            checkpoint=checkpoint)


class DurablePipeline(Pipeline):
    """Revisit deterministic local decisions. Consult saved outcomes at every I/O boundary."""

    def develop(self, db, campaign, profile, pool, development):
        from . import search

        return search.execute(db, campaign, profile, pool, self, development)

    def simulate(self, db, campaign, candidates, step, *, phase="TRAIN", branch=None):
        result = {}
        limits = campaign.preview["limits"]
        for position in range(0, len(candidates), 8 if step == "robustness" else 10):
            batch = candidates[position:position + (8 if step == "robustness" else 10)]
            key = digest([step, [row["candidate_id"] for row in batch]])
            work = db.scalar(select(GroupWork).filter_by(campaign_id=campaign.id, basis=key))
            if work is None:
                if campaign.stop_mode == "AFTER_ROUND" and campaign.preview.get("allocation") and step != "search":
                    continue
                outgoing = []
                for row in batch:
                    settings = row["settings"]
                    if step == "robustness":
                        settings = {**settings, "verification_period": row["plan"]["holdout_period"]}
                    trial = trial_key(campaign.owner, row["expression"], settings, exact=step == "rescue")
                    candidate = dossier.find(db, campaign, row["candidate_id"])
                    if trial != candidate.trial:
                        raise ValueError("That proposal is bound to another trial.")
                    if ledger.hold(db, campaign.id, campaign.owner, "SINGLE", trial, step,
                                   total_cap=campaign.preview["budget"], step_cap=limits[step]):
                        wire = {key: row[key] for key in ("candidate_id", "expression", "settings")}
                        if row.get("parent"):
                            wire["parent"] = row["parent"]
                        if step == "search":
                            wire.update({key: row[key] for key in ("operation", "generation", "parents", "expires_at")})
                            if "allocation_round" in row:
                                wire.update(allocation_round=row["allocation_round"], family=row["family"])
                        if step == "robustness":
                            wire["plan"] = {key: row["plan"][key] for key in ("fingerprint", "holdout_period")}
                            wire["variant"] = {key: row["variant"][key] for key in ("variant_id", "kind")}
                        outgoing.append(dict(trial=trial, candidate=wire))
                    else:
                        self.event(db, campaign, step, "BUDGET_SKIPPED", candidate=row["candidate_id"], phase=phase)
                if not outgoing:
                    continue
                warnings = {code for row in batch for code in row["warnings"]} if branch else self.warning_ids
                work = plan_group(db, campaign, step, outgoing, self.clock(), basis=key, warnings=warnings, branch=branch)
                raise WaitingForEvidence
            dispatch = db.get(Dispatch, work.dispatch_id)
            job = db.get(OpsDurableJob, dispatch.job_id)
            if job.status not in jobs.TERMINAL:
                raise WaitingForEvidence
            for item in manifest_of(job)["payload"]:
                row, trial = item["candidate"], item["trial"]
                proof = work.outcomes.get(trial)
                if proof and proof["received"]:
                    result[row["candidate_id"]] = proof["evidence"]
                    candidate = dossier.find(db, campaign, row["candidate_id"])
                    dossier.observe(db, candidate, "RECEIPT_ACCEPTED", now=self.clock(), phase=phase,
                                    source="synthetic_fixture", job=job.id, receipt_ref=digest(proof["receipt_id"]))
                    self.event(db, campaign, step, "RECEIVED", candidate=row["candidate_id"],
                               job=job.id, parent=row.get("parent", ""), phase=phase)
        return result

    def native_result(self, db, campaign, row, evidence, lock):
        alpha_id = evidence.get("alpha_id")
        if not isinstance(alpha_id, str) or not jobs.IDENTIFIER.fullmatch(alpha_id):
            return {"verdict": "UNKNOWN", "alpha_id": None, "checks": []}
        key = digest(["brain_check", alpha_id, lock])
        work = db.scalar(select(GroupWork).filter_by(campaign_id=campaign.id, basis=key))
        if work is None:
            if campaign.stop_mode == "AFTER_ROUND" and campaign.preview.get("allocation"):
                return {"verdict": "UNKNOWN", "alpha_id": None, "checks": []}
            scope = jobs.Scope(campaign.owner, campaign.region, campaign.owner, "SERVICE")
            center = JobTransaction(db, self.clock())
            group_id = str(uuid4())
            manifest = {"alpha_id": alpha_id, "lock": lock, "trials": [], "warnings": [],
                        "payload": [{"trial": alpha_id, "candidate": {key: row[key] for key in ("expression", "settings")}}]}
            job = center._create(
                db, scope, center.now, source_branch="STAGED_SIMULATION", source_ref=group_id,
                source_attempt_key=group_id, action="CAMPAIGN_NATIVE_CHECK", target_ref=campaign.id,
                plan_revision=campaign.revision, plan_hash=campaign.preview["digest"],
                manifest=manifest, operation_kind="BRAIN", send_cap=0,
            )
            db.flush()
            db.add(Dispatch(id=group_id, job_id=job.id, campaign_id=campaign.id, lease_owner=group_id,
                            lease_until=int(self.clock().timestamp()) + 120))
            db.flush()
            db.add(GroupWork(dispatch_id=group_id, campaign_id=campaign.id, basis=key, stage="brain_check"))
            center.admit_campaign_check(scope, job.id, job.revision, alpha_id)
            raise WaitingForEvidence
        if not work.outcomes:
            raise WaitingForEvidence
        return work.outcomes[alpha_id]

    def guarded(self, db, campaign, profile, pool, rows, *, phase="TRAIN"):
        verdict = super().guarded(db, campaign, profile, pool, rows, phase=phase)
        self.warning_ids = {warning["code"] for item in verdict.values() for warning in item.get("warnings", ())}
        return verdict
