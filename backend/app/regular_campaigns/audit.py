"""Assemble a scoped, read-only campaign audit from physical source records."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from sqlalchemy import select

from app.core.redaction import redact_text
from app.db.models import OpsCenterAuditEvent, OpsDurableJob
from app.ops_center import distiller, history, jobs as ops_jobs

from . import dossier, observer, reports
from .adapters import knowledge
from .evidence import quality_pass
from .identity import digest
from .models import AuditSnapshot, Campaign, CampaignRun, Candidate, Claim, Dispatch, Event, Member, Observation

FILTERS = {"arm", "lab", "round", "family", "status", "node"}
METRICS = ("sharpe", "fitness", "returns", "turnover")
SETTINGS = (*dossier.MARKET, "decay", "truncation", "pasteurization", "unitHandling", "nanHandling",
            "maxTrade", "language", "testPeriod")


def _settings(raw):
    return {key: redact_text(value) if isinstance(value, str) else value
            for key in SETTINGS if type(value := raw.get(key)) in (str, int, float, bool)}


def _expression(value):
    return value if value and redact_text(value) == value else None


def _links(campaign_id, region, *, candidate=None, job=None):
    from urllib.parse import urlencode

    query = {"region": region}
    if campaign_id:
        return "/ops-center/campaigns?" + urlencode({**query, "campaign": campaign_id,
            **({"candidate": candidate} if candidate else {"job": job} if job else {})})
    return "/ops-center/jobs?" + urlencode({**query, "job": job}) if job else None


def _version(db, campaign, version=None):
    query = select(AuditSnapshot).filter_by(campaign_id=campaign.id)
    if version is not None:
        query = query.filter_by(version=version)
    return db.scalar(query.order_by(AuditSnapshot.version.desc()).limit(1))


def archives(db, campaign):
    return [{"version": row.version, "previous_version": row.version - 1 or None, "created_at": row.created_at,
             "watermark": row.payload["watermark"]} for row in db.scalars(
        select(AuditSnapshot).filter_by(campaign_id=campaign.id).order_by(AuditSnapshot.version.desc()))]


def configuration(campaign):
    draft, preview = campaign.draft, campaign.preview or {}
    return {"mode": draft.get("mode"), "profile_ref": redact_text(draft.get("profile_ref")),
            "pool_ref": redact_text(draft.get("pool_ref")), "settings": _settings(preview.get("settings", {})),
            "budget": preview.get("budget", draft.get("budget")), "limits": preview.get("limits"),
            "direction_policy": preview.get("allocation"), "directions": [
                {key: row[key] for key in ("kind", "origin", "seed", "seed_count", "generations", "sim_cap",
                                           "local_cap", "per_line", "weight", "reserve") if key in row}
                for row in (draft.get("direction_plan") or {}).get("directions", [])],
            "schedule": {
                key: {"from": days[0], "to": days[-1], "sessions": len(days)}
                for key, days in preview.get("schedule", {}).items() if days},
            "playbook": preview.get("playbook"), "overfit": draft.get("overfit", False)}


def _repair_report(campaign, candidates, observations):
    subjects = {row.id: row for row in candidates}
    thresholds = (campaign.preview or {}).get("quality_thresholds", {})
    pairs = []
    for child in (row for row in candidates if row.role == "REPAIR"):
        parent = subjects.get(child.parent_id)
        before = observations.get(parent.id) if parent and parent.arm == child.arm else None
        after = observations.get(child.id)
        changes = {key: {"before": _settings(parent.settings).get(key), "after": _settings(child.settings).get(key)}
                   for key in SETTINGS if parent and parent.settings.get(key) != child.settings.get(key)}
        row = {"id": child.id, "candidate_id": child.id, "parent_id": parent.id if parent else None, "arm": child.arm,
               "phase": "TRAIN", "changes": changes, "before": None, "after": None, "status": "UNKNOWN",
               "source": "CAMPAIGN_TRAIN", "delta": None, "reason": "MISSING_PAIRED_TRAIN"}
        if before and after:
            b, a = before.payload, after.payload
            bc, ac = b.get("coverage", {}), a.get("coverage", {})
            row.update(before={"observation": before.id, "metrics": b["metrics"], "coverage": bc},
                       after={"observation": after.id, "metrics": a["metrics"], "coverage": ac})
            if bc != ac or not b.get("pnl_points") or (
                    [point[0] for point in b["pnl_points"]] != [point[0] for point in a.get("pnl_points", [])]
                    or len(a["pnl_points"]) != ac.get("observed_days")):
                row["reason"] = "NONCOMPARABLE_TRAIN"
            elif any(type(thresholds.get(key)) not in (int, float) or b["metrics"].get(key) is None
                     or a["metrics"].get(key) is None for key in ("fitness", "sharpe")):
                row["reason"] = "MISSING_QUALITY_METRIC"
            else:
                row.update(status="PASS" if quality_pass(a["metrics"], thresholds) else "FAIL",
                           reason=None, delta={key: a["metrics"][key] - b["metrics"][key] for key in METRICS
                                               if a["metrics"].get(key) is not None and b["metrics"].get(key) is not None})
        pairs.append(row)
    counts = Counter(row["status"] for row in pairs)
    denominator = counts["PASS"] + counts["FAIL"]
    averages = {}
    for key in METRICS:
        values = [pair["delta"][key] for pair in pairs if pair["delta"] and key in pair["delta"]]
        averages[key] = {"value": sum(values) / len(values) if values else None, "denominator": len(values)}
    return {"pairs": pairs, "denominator": denominator, "success": counts["PASS"], "failed": counts["FAIL"],
            "unknown": counts["UNKNOWN"], "average_delta": averages}


def _source_costs(runs, now):
    by_ref = defaultdict(list)
    for campaign_id, run in runs.items():
        if not run:
            continue
        for index, row in enumerate(run.pool.get("proposal_pool", {}).get("external_costs", [])):
            ref = row.get("record_ref")
            key = ("verified", ref) if isinstance(ref, str) and ref else ("missing", f"{campaign_id}:{index}")
            by_ref[key].append((campaign_id, row))
    charges = []
    for (provenance, ref), sightings in sorted(by_ref.items()):
        first = sightings[0][1]
        owners = sorted({campaign_id for campaign_id, _ in sightings})
        consistent = provenance == "verified" and all(row == first for _, row in sightings)
        unit = redact_text(first.get("unit")) or None
        amount = None
        try:
            val = Decimal(first["charged"])
            if consistent and val.is_finite() and 0 <= val <= Decimal("1000000000000") and unit:
                amount = format(val, "f")
        except (KeyError, TypeError, InvalidOperation):
            pass
        owner = owners[0] if len(owners) == 1 and consistent else None
        charges.append({"id": "generation-" + digest(ref)[:24], "kind": "COST", "campaign_id": owner,
                        "campaign_refs": owners, "source": "SAVED_GENERATION_RECORD",
                        "source_ref": ref if provenance == "verified" and redact_text(ref) == ref else None,
                        "amount": amount, "unit": unit if amount is not None else None,
                        "tokens": int(Decimal(amount)) if unit == "tokens" and amount is not None
                        and Decimal(amount) == Decimal(amount).to_integral_value() else None,
                        "status": "ATTRIBUTED" if owner and amount is not None else "UNATTRIBUTED",
                        "reason": "SOURCE_ID_MISSING" if provenance == "missing" else (
                            None if owner and amount is not None else "SHARED_OR_INCOMPLETE_SOURCE"),
                        "updated_at": now.isoformat()})
    return charges


def _cost(db, campaign, now):
    all_campaigns = list(db.scalars(select(Campaign).filter_by(owner=campaign.owner, region=campaign.region)
                                     .order_by(Campaign.id)))
    campaign_ids = {row.id for row in all_campaigns}
    owned_jobs = dict(db.execute(select(Dispatch.job_id, Dispatch.campaign_id).where(
        Dispatch.campaign_id.in_(campaign_ids))).all())
    jobs = {row.id: row for row in db.scalars(select(OpsDurableJob).filter_by(
        account_id=campaign.owner, region=campaign.region))}
    members = db.execute(select(Member, Dispatch).join(Dispatch, Member.dispatch_id == Dispatch.id).where(
        Member.owner == campaign.owner, Dispatch.campaign_id.in_(campaign_ids)))
    claims = defaultdict(list)
    for row in db.scalars(select(Claim).where(Claim.campaign_id.in_(campaign_ids))):
        claims[row.campaign_id, row.trial].append(row)
    children, gaps, held, scope_branches = defaultdict(list), [], Counter(), Counter()
    for member, group in members:
        if group.job_id not in jobs:
            continue
        if member.state == "HELD":
            held[group.campaign_id] += 1
        if member.state != "RECEIVED":
            continue
        if not member.receipt:
            gaps.append({"id": "missing-" + digest([group.id, member.trial])[:24], "reason": "CHILD_RECEIPT_MISSING",
                         "campaign_id": group.campaign_id, "job_id": group.job_id})
            continue
        children[digest(member.receipt)].append((member, group))
    proof_query = (select(Observation).join(Candidate, Candidate.id == Observation.candidate_id)
                   .where(Candidate.campaign_id.in_(campaign_ids),
                          Observation.payload["event"].as_string() == "RECEIPT_ACCEPTED").order_by(Observation.id))
    received_at = {}
    for record in db.scalars(proof_query):
        evidence = record.payload
        received_at.setdefault((evidence.get("job"), evidence.get("receipt_ref")), record.created_at)
    receipts = []
    for key, rows in sorted(children.items()):
        targets = sorted({group.campaign_id for _, group in rows})
        member, group = min(rows, key=lambda item: (jobs[item[1].job_id].created_at, item[1].job_id))
        consistent = len({row.trial for row, _ in rows}) == 1
        attributed = consistent and len({item.job_id for _, item in rows}) == 1
        job = jobs[group.job_id]
        branch = job.source_branch.lower() if attributed else None
        if attributed:
            scope_branches[branch] += 1
        reason = ("CONFLICTING_RECEIPT_TRIAL" if not consistent else "RECEIPT_OWNER_UNVERIFIED"
                  if not attributed else None)
        row = {"id": "child-" + key[:32], "kind": "RECEIPT", "source": "CAMPAIGN_CHILD_RECEIPT",
               "campaign_id": group.campaign_id if attributed else None, "campaign_refs": targets,
               "job_id": group.job_id, "branch": branch, "status": "RECEIVED" if consistent else "UNATTRIBUTED",
               "reason": reason, "updated_at": job.state_changed_at.isoformat(),
               "cost_reason": "SIMULATOR_MONEY_UNVERIFIED", "amount": None, "unit": None, "tokens": None,
               "accepted_at": received_at.get((job.id, key)) if attributed else None,
               "arms": sorted({claim.arm for row, attempt in rows for claim in claims[attempt.campaign_id, row.trial]
                               if claim.state == "RECEIVED" and claim.proof == row.receipt}),
               "link": _links(group.campaign_id, campaign.region, job=group.job_id)}
        receipts.append(row)
        if reason:
            gaps.append({"id": row["id"], "reason": reason})
    independent = [job for job in jobs.values() if job.id not in owned_jobs and job.action == "SIMULATE"
                   and (job.receipt_hash or job.post_intent_at)]
    for job in independent:
        receipts.append({"id": "group-" + job.id, "kind": "RECEIPT", "campaign_id": None,
                         "job_id": job.id, "source": "INDEPENDENT_027_GROUP", "branch": job.source_branch.lower(),
                         "status": "GROUP_RECEIVED" if job.receipt_hash else job.status,
                         "reason": "INDEPENDENT_CHILD_COUNT_UNVERIFIED", "updated_at": job.state_changed_at.isoformat(),
                         "link": _links(None, campaign.region, job=job.id)})
        gaps.append({"id": "group-" + job.id, "reason": "INDEPENDENT_CHILD_COUNT_UNVERIFIED"})
    runs = {key: db.get(CampaignRun, key) for key in campaign_ids}
    costs = _source_costs(runs, now)
    totals = defaultdict(Fraction)
    for row in costs:
        if row["amount"] is not None:
            totals[row["unit"]] += Fraction(Decimal(row["amount"]))
        if row["status"] == "UNATTRIBUTED" or row["tokens"] is None:
            gaps.append({"id": row["id"], "reason": row["reason"] or "TOKEN_EVIDENCE_MISSING"})
    # Simulator receipts verify quota consumption. Monetary and token evidence has its own coverage.
    gaps.append({"id": "coverage", "reason": "MONETARY_AND_TOKEN_COVERAGE_UNVERIFIED"})
    observed = [r for r in receipts if r["source"] == "CAMPAIGN_CHILD_RECEIPT" and r["status"] == "RECEIVED"]
    scoped = [r for r in observed if campaign.id in r["campaign_refs"]]
    # 027 retains its own attribution and denominator semantics. Incomplete regional coverage stays null.
    attempts = [{"source": row["source"], "id": row["id"], "branch": row["branch"], "accepted": True,
                 "status": "RECEIVED", "verified": True, "accepted_at": row["accepted_at"]}
                for row in observed if row["branch"] in distiller.BRANCHES]
    reporting_start = min(now.replace(tzinfo=None), *(job.created_at for job in jobs.values())) if jobs else now.replace(tzinfo=None)
    roi = distiller.cost_roi(attempts, (), (), period_from=reporting_start.isoformat() + "Z",
                             period_to=now + timedelta(seconds=1))
    active_claims = Counter(claim.arm for (cid, _), rows in claims.items() if cid == campaign.id for claim in rows
                            if claim.state == "RECEIVED" and claim.proof)
    ab_report = reports.latest(db, campaign.id) if campaign.draft.get("mode") == "AB" else None
    summary = {"scope": {"region": campaign.region, "campaigns": len(campaign_ids), "received": len(observed),
                         "held": sum(held.values()), "branches": dict(scope_branches),
                         "independent_groups_with_receipt": len(
                             {job.receipt_hash for job in independent if job.receipt_hash}
                             - {jobs[job_id].receipt_hash for job_id in owned_jobs if job_id in jobs}),
                         "independent_child_counts_unknown": len(independent)},
               "campaign": {"received": len(scoped), "held": held[campaign.id], "claim_counts": dict(active_claims),
                            "shared_without_owner": sum(row["campaign_id"] is None for row in scoped),
                            "ab_credits": {arm: {key: result.get(key) for key in ("fresh_credit", "pass_credit")}
                                           for arm, result in ab_report.payload["arms"].items()} if ab_report else None},
               "known_costs": [{"unit": unit, "amount": distiller._money(amount)} for unit, amount in sorted(totals.items())],
               "tokens": None, "money": None,
               "observed_tokens": sum(row["tokens"] for row in costs if row["tokens"] is not None) if any(
                   row["tokens"] is not None for row in costs) else None,
               "missing_count": len(gaps), "missing": gaps, "roi_027": roi}
    return summary, receipts + costs


def _ops_history(db, campaign, job_ids):
    model = OpsCenterAuditEvent
    rows = db.scalars(select(model).filter_by(account_id=campaign.owner, region=campaign.region)
                      .where((model.job_id.in_(job_ids)) | (model.event_type == "CORRECTION")).order_by(model.ingest_seq))
    known, linked, output = set(), [], []
    for row in rows:
        if row.job_id not in job_ids and not (row.corrected_event_id and row.corrected_event_id in known):
            continue
        known.add(row.id)
        linked.append(row)
    if not linked:
        return output
    for row, view in zip(linked, history._views(db, campaign.owner, campaign.region, linked), strict=True):
        output.append({"id": "ops-" + row.id, "kind": "OPS_EVENT", "source": "OPS_CENTER_027",
                       "node": "audit", "status": row.status, "reason": view["reason"], "ops_cursor": row.ingest_seq,
                       "job_id": view["job_id"], "updated_at": view["occurred_at"], "event_cursor": None,
                       "previous_id": "ops-" + row.corrected_event_id if row.corrected_event_id else None,
                       "details": view["evidence"].get("correction") if row.corrected_event_id else None})
    return output


def build(db, campaign, now):
    saved_events = list(db.scalars(select(Event).filter_by(campaign_id=campaign.id).order_by(Event.cursor)))
    subjects = observer._candidate_data(db, campaign)
    candidates = sorted(subjects.values(), key=lambda row: row.id)
    by_id = {row.id: row for row in candidates}
    unlocked = {arm: dossier.final_unlocked(db, campaign, arm) for arm in ("SINGLE", "A", "B")}
    approved = [event for event in saved_events if event.payload.get("phase") != "FINAL"
                or unlocked[event.payload.get("arm", "SINGLE")]]
    events_view = []
    for event in approved:
        value = event.payload
        arm, reference = value.get("arm", "SINGLE"), value.get("candidate")
        subject = subjects.get((arm, reference)) or by_id.get(reference)
        events_view.append({"id": "event-" + str(event.cursor), "kind": "EVENT", "source": "CAMPAIGN_EVENT",
                            "event_cursor": event.cursor, "updated_at": event.time, "arm": arm,
                            "node": value["step"], "status": value["status"], "reason": ops_jobs._public(value.get("reason")),
                            "round": value.get("round", 1), "family": value.get("family"),
                            "candidate_id": subject.id if subject else None, "job_id": value.get("job") or None,
                            "expression": _expression(subject.expression) if subject else None,
                            "lab": next((lab for step, _, lab in observer.STEPS if step == value["step"]), "OPS"),
                            "phase": value.get("phase"), "previous_id": "event-" + str(value["corrects"])
                            if value.get("corrects") else None})
    measured = {row.candidate_id: row for row in db.scalars(select(Observation)
        .where(Observation.candidate_id.in_(by_id), Observation.phase == "TRAIN",
               Observation.payload["event"].as_string() == "MEASURED").order_by(Observation.id))}
    receipts_report, billing_rows = _cost(db, campaign, now)
    repair = _repair_report(campaign, candidates, measured)
    observer_rows = [{**row, "kind": "OBSERVER", "source": "SYSTEM_OBSERVER",
                      "expression": _expression(row.get("expression"))}
                     for row in observer._rows(db, campaign, approved, subjects, now)]
    own_jobs = [j for j in db.scalars(select(Dispatch.job_id).filter_by(campaign_id=campaign.id))]
    history_rows = events_view + _ops_history(db, campaign, own_jobs)
    repairs = [{**row, "kind": "REPAIR", "node": "rescue", "lab": "RESCUE_TUNER"} for row in repair["pairs"]]
    by_kind = {"observer": observer_rows, "history": history_rows, "report": observer_rows + history_rows + billing_rows + repairs}
    for items in by_kind.values():
        for row in items:
            row.setdefault("campaign_id", campaign.id)
            row.setdefault("region", campaign.region)
            row.setdefault("link", _links(campaign.id, campaign.region, candidate=row.get("candidate_id"), job=row.get("job_id")))
        items.sort(key=lambda row: (row.get("updated_at", ""), row["kind"], row["id"]), reverse=True)
    report = {"configuration": configuration(campaign), "cost": receipts_report, "repairs": repair,
              "overfit": knowledge.evaluate(db, campaign, candidates, unlocked),
              "playbook": (campaign.preview or {}).get("playbook"),
              "shortlist_lock": (campaign.result or {}).get("locked") if any(unlocked.values()) else None}
    return {"campaign_id": campaign.id, "region": campaign.region, "revision": campaign.revision,
            "watermark": saved_events[-1].cursor if saved_events else 0, "as_of": now.isoformat(),
            "ops_watermark": max((row.get("ops_cursor", 0) for row in history_rows), default=0),
            "rows": by_kind, "report": report}
