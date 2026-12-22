
"""Compute physical, per-arm and attributed results from the durable receipt ledger."""
from collections import defaultdict
from datetime import datetime
from fractions import Fraction

from sqlalchemy import select

from app.db.models import OpsCenterAuditEvent, OpsDurableJob
from app.heuristics.is_protocol import compute_overlap_correlation, compute_slice_metrics
from app.ops_center import jobs
from .identity import digest
from .models import Candidate, Claim, ComparisonArm, ComparisonLock, ComparisonReport, Dispatch, Event, Member

ARMS = ("A", "B")


def weights(roster, passing):
    result = {arm: dict(fresh_credit=Fraction(), pass_credit=Fraction()) for arm in ARMS}
    passing = {arm: set(passing.get(arm, ())) for arm in ARMS}
    for trial, claims in roster.items():
        owners = [arm for arm, (state, proof) in claims.items() if arm in result and state == "RECEIVED" and proof]
        if not owners:
            continue
        weight = Fraction(1, len(owners))
        for arm in owners:
            result[arm]["fresh_credit"] += weight
            if trial in passing[arm]:
                result[arm]["pass_credit"] += weight
    return {arm: {key: float(value) for key, value in credits.items()} for arm, credits in result.items()}


def _wait_union(intervals):
    end = None
    merged = 0
    for start, stop in sorted(intervals):
        if end is None or start >= end:
            merged += (stop - start).total_seconds()
            end = stop
        elif stop > end:
            merged += (stop - end).total_seconds()
            end = stop
    return round(merged, 3)


def _timing(db, campaign, now):
    audit = db.execute(select(OpsCenterAuditEvent, OpsDurableJob).join(
        OpsDurableJob, OpsDurableJob.id == OpsCenterAuditEvent.job_id,
    ).join(Dispatch, Dispatch.job_id == OpsDurableJob.id).where(
        Dispatch.campaign_id == campaign.id, OpsCenterAuditEvent.event_type == "JOB_TRANSITION",
    ).order_by(OpsCenterAuditEvent.ingest_seq))
    by_job, waits = {}, defaultdict(list)
    for event, job in audit:
        prior = by_job.get(job.id)
        if prior:
            name, start = prior
            if name:
                waits[name].append((start, event.occurred_at))
        reason = {"QUEUED": "approval", "POSTING": "receipt", "RECEIPT_KNOWN": "read_approval",
                  "POLLING": "corr" if job.action == "CAMPAIGN_NATIVE_CHECK" else "receipt",
                  "RECONCILE_REQUIRED": "reconcile"}.get(event.status)
        if event.reason in {"AUTH_REQUIRED", "RATE_LIMITED", "QUOTA_EXHAUSTED"}:
            reason = "auth" if event.reason == "AUTH_REQUIRED" else "quota"
        by_job[job.id] = (reason, event.occurred_at)
    for reason, start in by_job.values():
        if reason:
            waits[reason].append((start, jobs._utc(now)))
    return {"by_reason_seconds": {key: _wait_union(values) for key, values in waits.items()},
            "union_seconds": _wait_union([item for values in waits.values() for item in values])}


def _funnel(db, campaign, arm, trial_counts, shortlist):
    rows = list(db.scalars(select(Event).filter_by(campaign_id=campaign.id).where(
        Event.payload["arm"].as_string() == arm,
    ).order_by(Event.cursor)))
    stages = defaultdict(dict)
    main_refs = {row.id for row in db.scalars(select(Candidate).filter_by(campaign_id=campaign.id, arm=arm))
                 if row.role != "ROBUSTNESS"}
    for event in rows:
        entry = event.payload
        if entry.get("candidate") in main_refs:
            stages[entry["step"]][entry["candidate"]] = entry["status"]

    def gate(step, accepted, expected, *, denied=()):
        values = list(stages[step].values())
        passed = sum(value in accepted for value in values)
        failed = sum(value in denied for value in values)
        assessed = passed + failed
        return {"passed": passed, "failed": failed, "missing": max(0, expected - assessed),
                "assessed": assessed, "not_applicable": max(0, len(values) - expected)}

    proposed = len(stages["proposed"])
    return {
        "proposed": {"passed": proposed, "failed": 0, "missing": 0, "assessed": proposed, "not_applicable": 0},
        "guard": gate("guard", {"PASS", "WARN"}, proposed, denied={"REJECT", "QUARANTINED"}),
        "received": {"passed": trial_counts["received"], "failed": trial_counts["released"],
                     "missing": trial_counts["held"], "assessed": trial_counts["received"] + trial_counts["released"],
                     "not_applicable": trial_counts["reused"]},
        "fitness": gate("fitness", {"PASS"}, len(stages["fitness"]), denied={"FAIL"}),
        "correlation": gate("corr_gate", {"PASS"}, len(shortlist), denied={"FAIL"}),
        "native": gate("brain_check", {"PASS"}, len(shortlist), denied={"FAIL"}),
    }


def _final(outcomes, days):
    portfolios = {}
    for arm in ARMS:
        series = [{point[0]: point[1] for point in item.get("final_points", [])} for item in outcomes[arm]]
        if not series or any(not values for values in series):
            portfolios[arm] = []
            continue
        shared = set.intersection(*[set(values) for values in series])
        portfolios[arm] = [[day, sum(values[day] for values in series) / len(series)] for day in days if day in shared]
    corr, overlap, reason = compute_overlap_correlation(portfolios["A"], portfolios["B"], set(days))
    return {"basis": "EQUAL_WEIGHT_LOCKED_SHORTLIST_COMMON_DAYS", "correlation": corr, "overlap": overlap,
            "reason": reason, "arms": {arm: compute_slice_metrics(portfolios[arm], days, source="synthetic_fixture")
                                        for arm in ARMS}}


def build(db, campaign, now, *, outcomes=None):
    roster = defaultdict(dict)
    steps = {arm: defaultdict(lambda: defaultdict(int)) for arm in ARMS}
    for claim in db.scalars(select(Claim).filter_by(campaign_id=campaign.id)):
        if claim.arm in ARMS:
            roster[claim.trial][claim.arm] = (claim.state, claim.proof)
            steps[claim.arm][claim.step][claim.state.lower()] += 1
    lock = db.get(ComparisonLock, campaign.id)
    outcomes = outcomes or {arm: [] for arm in ARMS}
    passing = {arm: {row["trial"] for row in outcomes[arm] if row["native"] == "PASS" and row["alpha_id"]} for arm in ARMS}
    credited = weights(roster, passing)
    received = [claims for claims in roster.values() if any(s == "RECEIVED" for s, _ in claims.values())]
    members = db.execute(select(Member, OpsDurableJob).join(Dispatch, Dispatch.id == Member.dispatch_id)
                         .join(OpsDurableJob, OpsDurableJob.id == Dispatch.job_id).where(
                             Dispatch.campaign_id == campaign.id, OpsDurableJob.post_intent_at.is_not(None))).all()
    known = [row.trial for row, _ in members if row.state == "RECEIVED"]
    duplicate = len(known) - len(set(known))
    pending_sends = sum(row.state == "HELD" for row, _ in members)
    arms = {}
    for arm in ARMS:
        states = [items[arm][0] for items in roster.values() if arm in items]
        counts = {state.lower(): states.count(state) for state in ("RECEIVED", "HELD", "RELEASED", "REUSED")}
        credits = credited[arm]
        shortlist = lock.bundle["shortlists"][arm] if lock else []
        arms[arm] = {**counts, **credits, "shortlist": len(shortlist),
                     "absolute_pass": len(passing[arm]), "native_pending": len(shortlist) - sum(
                         item["native"] in {"PASS", "FAIL"} for item in outcomes[arm]),
                     "pass_per_40": 40 * credits["pass_credit"] / credits["fresh_credit"] if credits["fresh_credit"] else None,
                     "steps": {stage: dict(values) for stage, values in steps[arm].items()},
                     "funnel": _funnel(db, campaign, arm, counts, shortlist),
                     "outcomes": [{key: row[key] for key in ("candidate_id", "dossier_id", "expression",
                                                             "alpha_id", "native", "robustness", "staging")}
                                  for row in outcomes[arm]]}
    exploratory = bool(lock and lock.bundle["exploratory"]) or any(
        row.snapshot["warnings"] for row in db.scalars(select(ComparisonArm).filter_by(campaign_id=campaign.id)))
    reasons = []
    if not lock:
        reasons.append("SHORTLIST_NOT_LOCKED")
    if db.scalar(select(Event.cursor).filter_by(campaign_id=campaign.id).where(
        Event.payload["step"].as_string() == "safety", Event.payload["status"].as_string() == "DESIGN_CHANGED"
    ).limit(1)) is not None:
        reasons.append("SIMULATION_AVAILABILITY_CHANGED")
    if exploratory:
        reasons.append("UNVERIFIED_OR_EXPOSED_PROVENANCE")
    if any(row["received"] < 40 for row in arms.values()):
        reasons.append("UNDER_40")
    if any(row["held"] or row["native_pending"] for row in arms.values()):
        reasons.append("UNRESOLVED")
    if not any(passing.values()):
        reasons.append("ZERO_PASS")
    if duplicate:
        reasons.append("DUPLICATE_SENDS")
    eligible = not reasons
    created = [row.created_at for row in db.scalars(select(ComparisonArm).filter_by(campaign_id=campaign.id))]
    timing = _timing(db, campaign, now)
    if created and lock:
        timing["seconds_to_lock"] = round((datetime.fromisoformat(lock.created_at) -
                                          datetime.fromisoformat(min(created))).total_seconds(), 3)
        timing["seconds_to_report"] = round((now - datetime.fromisoformat(min(created))).total_seconds(), 3)
    ids = {row["alpha_id"] for arm in ARMS for row in outcomes[arm] if row["native"] == "PASS" and row["alpha_id"]}
    return {"campaign_id": campaign.id, "source": "SYNTHETIC_FIXTURE", "label": (
        "EXPLORATORY" if exploratory else "MATCHED_PILOT" if eligible else "DESCRIPTIVE"),
        "comparison_available": eligible, "reasons": reasons, "joint_lock": lock.digest if lock else None,
        "physical_received": len(received), "shared_received": sum(
            sum(s == "RECEIVED" for s, _ in claims.values()) > 1 for claims in received),
        "physical_held": sum(any(s == "HELD" for s, _ in claims.values()) for claims in roster.values()),
        "absolute_pass_unique": len(ids), "posted_alphas": len(members),
        "duplicate_posts": duplicate, "uncertain_posts": pending_sends,
        "duplicate_rate": duplicate / len(members) if members else None,
        "arms": arms, "timing": timing,
        "delta": arms["B"]["pass_per_40"] - arms["A"]["pass_per_40"] if eligible else None,
        "final": _final(outcomes, campaign.preview["schedule"]["final"]) if eligible else None}


def latest(db, campaign_id):
    return db.scalar(select(ComparisonReport).filter_by(campaign_id=campaign_id).order_by(
        ComparisonReport.version.desc()).limit(1))


def publish(db, campaign, now, outcomes):
    payload = build(db, campaign, now, outcomes=outcomes)
    key = digest({name: value for name, value in payload.items() if name != "timing"})
    previous = latest(db, campaign.id)
    if previous and previous.digest == key:
        return previous.payload
    version = previous.version + 1 if previous else 1
    public = {**payload, "version": version}
    db.add(ComparisonReport(campaign_id=campaign.id, version=version, payload=public, digest=key, created_at=now.isoformat()))
    db.flush()
    return public
