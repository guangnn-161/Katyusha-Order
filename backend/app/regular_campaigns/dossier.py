"""Account-scoped alpha observations, including proposals awaiting an Alpha ID."""
from collections import defaultdict
from math import isfinite
import re
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select

from app.core.redaction import redact_text
from app.ops_center.jobs import _public
from . import handoffs, locks
from .errors import CampaignError
from .evidence import measurement
from .identity import digest, trial_key
from .models import Campaign, CampaignAlpha, Candidate, Event, Handoff, Observation

ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
PHASES = {"TRAIN": "train", "VALIDATION": "validation", "FINAL": "final_is"}
METRICS = {"fitness", "sharpe", "turnover", "returns", "drawdown", "self_corr", "prod_corr"}
MARKET = ("region", "universe", "delay", "neutralization", "instrumentType")


def find(db, campaign, ref, *, arm="SINGLE"):
    row = db.scalar(select(Candidate).where(
        Candidate.campaign_id == campaign.id, Candidate.arm == arm,
        (Candidate.id == ref) | (Candidate.local_ref == ref),
    ))
    if row is None:
        raise CampaignError("DOSSIER_NOT_FOUND", "Alpha dossier unavailable.", status=404)
    return row


def observe(db, row, event, *, now, phase="TRAIN", key=None, **evidence):
    payload = {"event": event, **evidence}
    key = key or digest([event, phase, evidence])
    old = db.scalar(select(Observation).filter_by(candidate_id=row.id, source_key=key))
    if old:
        if old.payload != payload or old.phase != phase:
            raise CampaignError("EVIDENCE_CONFLICT", "A saved observation changed.")
        return old
    item = Observation(candidate_id=row.id, source_key=key, phase=phase, payload=payload, created_at=now.isoformat())
    db.add(item)
    db.flush()
    return item


def proposal_id(campaign_id, arm, local_ref):
    return str(uuid5(NAMESPACE_URL, f"ace:029:{campaign_id}:{arm}:{local_ref}"))


def ensure(db, campaign, proposal, now, *, role, source, arm="SINGLE"):
    local = proposal["candidate_id"]
    identifier = proposal_id(campaign.id, arm, local)
    parent = find(db, campaign, proposal["parent"], arm=arm) if proposal.get("parent") else None
    settings, expression = proposal["settings"], proposal["expression"]
    if settings.get("region") != campaign.region or not expression.strip():
        raise CampaignError("CANDIDATE_SCOPE", "Proposal does not match the campaign profile.")
    trial_settings = settings
    if role == "ROBUSTNESS":
        trial_settings = {**settings, "verification_period": proposal["plan"]["holdout_period"]}
    key = trial_key(campaign.owner, expression, trial_settings, exact=role == "REPAIR")
    row = db.get(Candidate, identifier)
    parent_id = parent.id if parent else None
    if row is None:
        row = Candidate(id=identifier, campaign_id=campaign.id, arm=arm, local_ref=local,
                        parent_id=parent_id, expression=expression, settings=settings, trial=key,
                        role=role, created_at=now.isoformat())
        db.add(row)
        db.flush()
    elif (row.trial, row.expression, row.parent_id, row.role) != (key, expression, parent_id, role):
        raise CampaignError("DOSSIER_IDENTITY_CHANGED", "A proposal was reused for a different trial.")
    observe(db, row, "PROPOSED", phase="LOCKED" if role == "ROBUSTNESS" else "TRAIN",
            now=now, source=redact_text(source))
    if origins := proposal.get("proposal_origins"):
        observe(db, row, "PROPOSAL_ORIGINS", now=now, origins=origins)
    return row


def final_unlocked(db, campaign, arm):
    if campaign.draft.get("mode") == "AB":
        return locks.visible(db, campaign.id, arm)
    if arm != "SINGLE":
        return False
    return db.scalar(select(Event.cursor).filter_by(campaign_id=campaign.id).where(
        Event.payload["step"].as_string() == "shortlist",
        Event.payload["status"].as_string() == "LOCKED",
        Event.payload["phase"].as_string() == "LOCKED",
    ).limit(1)) is not None


def _dates(campaign, phase):
    return (campaign.preview or {}).get("schedule", {}).get(PHASES[phase].replace("final_is", "final"), [])


def daily_points(raw, days):
    points = {}
    for entry in raw if isinstance(raw, (list, tuple)) else ():
        if isinstance(entry, dict):
            day, value = entry.get("date"), entry.get("pnl", entry.get("value"))
        elif isinstance(entry, (list, tuple)) and len(entry) == 2:
            day, value = entry
        else:
            return None
        if (not isinstance(day, str) or day not in days or day in points
                or type(value) not in (float, int) or not isfinite(value)):
            return None
        points[day] = value
    return [[day, points[day]] for day in sorted(points)]


def observe_measurement(db, campaign, row, raw, *, phase, sources, now):
    if phase not in PHASES:
        return False
    if phase == "FINAL" and not final_unlocked(db, campaign, row.arm):
        return False
    days = _dates(campaign, phase)
    numbers, reason = measurement(raw, phase=phase, days=days, sources=sources)
    if (reason or raw.get("aggregate") or raw.get("final_exposed") and phase != "FINAL"):
        return False
    points = daily_points(raw.get("pnl_points", []), set(raw["dates"]))
    if points is None:
        return False
    provenance = {"source": "synthetic_fixture" if raw["source"] == "FIXTURE" else raw["source"].lower(),
                  "start": raw["period"][0], "end": raw["period"][-1], "observed_days": len(raw["dates"])}
    observe(db, row, "MEASURED", now=now, phase=phase,
            source=provenance["source"], coverage=provenance,
            metrics={key: value for key, value in numbers.items() if key in METRICS}, pnl_points=points)
    return True


def bind(db, campaign, row, proof, now):
    alpha = proof.get("alpha_id")
    if (proof.get("verified") is not True or proof.get("account") != campaign.owner
            or proof.get("trial") != row.trial or not isinstance(alpha, str) or not ID.fullmatch(alpha)):
        raise CampaignError("ALPHA_PROOF_REQUIRED", "Alpha ID lacks scoped trial evidence.")
    if proof.get("synthetic") is True:
        observe(db, row, "FIXTURE_ALPHA", now=now, phase="FINAL", source="synthetic_fixture", fixture_id=alpha)
        return
    binding = db.get(CampaignAlpha, (campaign.owner, alpha))
    if binding is None:
        binding = CampaignAlpha(owner=campaign.owner, alpha_id=alpha, trial=row.trial, conflict=False)
        db.add(binding)
    if row.binding_conflict or binding.conflict or binding.trial != row.trial or row.alpha_id not in (None, alpha):
        binding.conflict = row.binding_conflict = True
        if row.alpha_id:
            existing = db.get(CampaignAlpha, (campaign.owner, row.alpha_id))
            if existing:
                existing.conflict = True
        observe(db, row, "ALPHA_ID_CONFLICT", now=now, source="reconcile")
    else:
        row.alpha_id = alpha
        observe(db, row, "ALPHA_ID_VERIFIED", now=now, source="brain")
    db.flush()


def alpha_id(db, campaign, row):
    bound = db.get(CampaignAlpha, (campaign.owner, row.alpha_id)) if row.alpha_id else None
    return row.alpha_id if bound and not (bound.conflict or row.binding_conflict) and bound.trial == row.trial else None


def _conflict(db, campaign, row):
    bound = db.get(CampaignAlpha, (campaign.owner, row.alpha_id)) if row.alpha_id else None
    return row.binding_conflict or bool(bound and bound.conflict)


def _read(db, campaign, row):
    from app.heuristics.dossier import campaign_performance, normalize_checks
    allow_final = final_unlocked(db, campaign, row.arm)
    series, timeline, sources, checks = {}, [], set(), []
    correlations = {}
    for item in db.scalars(select(Observation).filter_by(candidate_id=row.id).order_by(Observation.id)):
        if item.phase == "FINAL" and not allow_final:
            continue
        p = item.payload
        if "source" in p:
            sources.add(p["source"])
        if p["event"] == "MEASURED":
            series[PHASES[item.phase]] = (p, set(_dates(campaign, item.phase)))
        if p["event"] in {"NATIVE_CHECK", "CORRELATION_CHECK"}:
            observed = normalize_checks(p["checks"], source=p["source"], updated_at=item.created_at, include_missing=False)
            if p["event"] == "NATIVE_CHECK":
                checks = observed
            for check in observed:
                if check["name"] in {"SELF_CORRELATION", "PROD_CORRELATION"} and check["value"] is not None and check["status"] in {"PASS", "WARNING", "FAIL"}:
                    correlations[check["name"]] = check
        timeline.append({"event": p["event"], "arm": row.arm, "observed_at": item.created_at,
                         "source": p.get("source"), "metrics": p.get("metrics"), "checks": p.get("checks"),
                         "reason": _public(p.get("reason")), "job": p.get("job"), "fixture_id": p.get("fixture_id"),
                         "receipt_ref": p.get("receipt_ref"), "origins": p.get("origins"),
                         **(_public({key: p[key] for key in ("direction", "generation", "operation", "parents", "changes", "forecast")})
                            if p["event"] == "DEVELOPED" else {})})
    for item in db.scalars(select(Event).filter_by(campaign_id=campaign.id).where(
            Event.payload["candidate"].as_string().in_((row.id, row.local_ref))).order_by(Event.cursor)):
        p = item.payload
        if p.get("arm", "SINGLE") != row.arm or (p.get("phase") == "FINAL" and not allow_final):
            continue
        timeline.append({"event": p["step"] + " · " + p["status"], "arm": row.arm,
                         "observed_at": item.time, "reason": _public(p.get("reason")), "job": p.get("job")})
    checks = [row for row in checks if row["name"] not in correlations] + list(correlations.values())
    return {label: campaign_performance(*data) for label, data in series.items()}, timeline, sorted(sources), checks


def view(db, campaign, row, *, compare_to=None):
    from app.heuristics.dossier import compare_campaign_performance

    performance, timeline, sources, checks = _read(db, campaign, row)
    aid = alpha_id(db, campaign, row)
    parent = find(db, campaign, row.parent_id, arm=row.arm) if row.parent_id else None
    profile = _public(row.settings)
    previous = _public(parent.settings) if parent else {}
    diff = [] if not parent else [{"setting": key, "before": previous.get(key), "after": profile.get(key)}
                                 for key in sorted(profile.keys() | previous.keys())
                                 if previous.get(key) != profile.get(key)]
    if parent and parent.expression != row.expression:
        diff.insert(0, {"setting": "Expression", "before": parent.expression, "after": row.expression})
    links = [handoffs.public(h) for h in db.scalars(select(Handoff).filter_by(candidate_id=row.id).order_by(
        Handoff.created_at, Handoff.receiver, Handoff.id
    ))]
    development = [{key: item[key] for key in ("direction", "generation", "operation", "parents", "changes", "forecast")}
                   for item in timeline if item["event"] == "DEVELOPED"]
    parent_refs = list(dict.fromkeys([*([parent.id] if parent else []),
                                    *(p["candidate_id"] for step in development for p in step["parents"])]))
    panel = {
        "dossier_key": row.id, "campaign_id": campaign.id, "region": campaign.region, "arm": row.arm,
        "overview": {"alpha_id": aid, "brain_url": "https://platform.worldquantbrain.com/alpha/" + aid if aid else None,
                     "kind": "REGULAR", "expression": _public(row.expression), "profile": profile, "sources": sources,
                     "simulation_phase": "RECONCILE_REQUIRED" if _conflict(db, campaign, row) else row.role,
                     "updated_at": max([row.created_at, *(item["observed_at"] for item in timeline)])},
        "pnl_performance": performance, "checks": checks, "observations": timeline,
        "lineage": {"parent_refs": parent_refs, "diffs": diff, **({"development": development} if development else {})},
        "handoffs": links,
    }
    if compare_to is None:
        compare_to = parent
    if compare_to is not None:
        if (compare_to.campaign_id, compare_to.arm) != (campaign.id, row.arm):
            raise CampaignError("DOSSIER_NOT_FOUND", "Comparison dossier unavailable.", status=404)
        linked = row.parent_id == compare_to.id or compare_to.parent_id == row.id
        matches = (linked or row.settings == compare_to.settings) and all(
            row.settings.get(k) == compare_to.settings.get(k) for k in MARKET
        )
        baseline, _, _, _ = _read(db, campaign, compare_to)
        panel["comparison"] = compare_campaign_performance(
            performance, baseline, compare_to.id, profiles_match=matches,
        )
    return panel


def in_library(db, owner):
    from app.analytics.alpha_library import observation

    rows = db.execute(select(Campaign, Candidate).join(Candidate, Candidate.campaign_id == Campaign.id)
                      .where(Campaign.owner == owner, Candidate.role != "ROBUSTNESS"))
    for campaign, row in rows:
        if row.arm != "SINGLE" and (campaign.state not in {"COMPLETED", "STOPPED"} or not final_unlocked(db, campaign, row.arm)):
            continue
        aid = alpha_id(db, campaign, row)
        performance, _, _, checks = _read(db, campaign, row)
        conflict = _conflict(db, campaign, row)
        phase = "validation" if "validation" in performance else "train"
        metrics = {name: metric["value"] for name, metric in performance.get(phase, {}).get("metrics", {}).items()}
        yield observation(aid, "campaign", "REGULAR", settings=row.settings, expression=row.expression,
                          metrics=metrics, at=row.created_at, status="unverified" if conflict else "done",
                          checks=None if conflict else checks,
                          run_id=campaign.id, phase=phase, reference=row.id, dossier_key="campaign:" + row.id)


def by_reference(db, account, ref, *, campaign_id=None):
    query = select(Campaign, Candidate).join(Candidate, Candidate.campaign_id == Campaign.id).where(
        Campaign.owner == account, Candidate.id == ref,
    )
    if campaign_id is not None:
        query = query.where(Campaign.id == campaign_id)
    row = db.execute(query).first()
    if row is None or (campaign_id is None and row.Candidate.arm != "SINGLE" and (
        row.Campaign.state not in {"COMPLETED", "STOPPED"} or not final_unlocked(db, row.Campaign, row.Candidate.arm)
    )):
        raise CampaignError("DOSSIER_NOT_FOUND", "Alpha dossier unavailable.", status=404)
    return row
