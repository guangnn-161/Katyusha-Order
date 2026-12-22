"""Validate stored Memetic Gen1 observations before either research Lab can load them."""
from math import isfinite

from sqlalchemy import select

from app.heuristics import catalog_guard as guard
from app.heuristics.service import normalize_campaign_probe
from app.memetic.drafts import campaign_probe_payload
from app.quality_guards.ast_dedup import extract_datafields, parse_fastexpr, walk
from .. import dossier, handoffs
from ..errors import CampaignError
from ..identity import digest
from ..models import Campaign, Handoff

TARGETS = ("EVOLUTION", "HEURISTICS")


def matching_profile(profile):
    settings = profile["settings"]
    return {**{key: settings[key] for key in ("region", "universe", "delay", "neutralization")},
            "instrument": settings["instrumentType"], "settings": settings}


def minimum_days(profile, target):
    return max(2, profile.get("probe_min_train_days", {}).get(target, 20))


def validate_terms(rows, profile, target):
    if target not in TARGETS:
        raise ValueError("Unknown probe recipient")
    settings = profile["settings"]
    portable = matching_profile(profile)
    train = sorted(set(profile["periods"]["train"]))
    minimum = minimum_days(profile, target)
    typed = profile.get("probe_fields", {})
    terms, issues, identities, fields = [], [], set(), set()
    for raw in rows:
        ref = raw.get("term_id")
        reason = None
        proof = raw.get("provenance") or {}
        fp = raw.get("profile") or {}
        field = raw.get("field")
        known = typed.get(field) or {}
        bounds = proof.get("evidence_window") or {}
        start, end = bounds.get("start"), bounds.get("end")
        pnl = dossier.daily_points(raw.get("pnl_points"), set(train))
        if raw.get("account_id") != profile["owner"]:
            reason = "SCOPE_MISMATCH"
        elif raw.get("phase") != "probe" or type(raw.get("generation")) is not int or raw["generation"] != 1 or (
                raw.get("mutation") or raw.get("dropped_term") or raw.get("parents")):
            reason = "GEN1_REQUIRED"
        elif raw.get("final_exposed") or proof.get("label") == "FINAL_EXPOSED":
            reason = "FINAL_EXPOSED"
        elif guard.normalize_profile(fp) != guard.normalize_profile(portable):
            reason = "PROFILE_MISMATCH"
        elif (known.get("verified") is not True or known.get("dataset") != raw.get("dataset") or
              known.get("type") not in {"MATRIX", "VECTOR"} or known["type"] != raw.get("field_type")):
            reason = "FIELD_UNVERIFIED"
        elif (proof.get("source") != "memetic" or proof.get("generation") != 1 or proof.get("label") != "CLEAN"
              or proof.get("verified") is not True or not ref or not proof.get("source_run_id")
              or not proof.get("source_ref") or not raw.get("pnl_source_ref")
              or raw.get("pnl_source") not in {"brain", "saved_pnl"}):
            reason = "PROVENANCE_UNVERIFIED"
        elif not (isinstance(start, str) and isinstance(end, str) and train and train[0] <= start <= end <= train[-1]):
            reason = "OUTSIDE_TRAIN"
        elif pnl is None or len(pnl) < minimum or any(not start <= day <= end for day, _ in pnl):
            reason = "INSUFFICIENT_TRAIN_PNL"
        elif ref in identities or field in fields:
            reason = "DUPLICATE_PROBE_FIELD"
        elif len(terms) == 4:
            reason = "MAX_FOUR_PROBE_FIELDS"
        if reason is None:
            try:
                expression = raw["expression"]
                parsed = parse_fastexpr(expression, known_fields=set(typed))
                if (not expression.strip() or len(expression) > 30000 or "\n" in expression or "\r" in expression
                        or extract_datafields(parsed) != {field} or parsed.coverage_gaps
                        or any(node.signature_error for node in walk(parsed.root))):
                    raise ValueError("unverified field use")
                catalog = guard.default_catalog_snapshot(portable, fields={
                    name: {**entry, "field_type": entry["type"]} for name, entry in typed.items()
                })
                checked = guard.validate_regular_proposal(expression, portable, portable, catalog, allowed_fields={field})
                if not checked.valid:
                    raise ValueError("incompatible operator")
            except (KeyError, TypeError, ValueError):
                reason = "EXPRESSION_FIELD_MISMATCH"
        if reason is None:
            term = normalize_campaign_probe(raw, profile["owner"], portable, pnl, minimum)
            if term is not None:
                terms.append(term)
                identities.add(ref)
                fields.add(field)
                continue
            reason = "PROVENANCE_UNVERIFIED"
        issues.append({"term_id": str(ref or ""), "reason": reason})
    if terms and len(set.intersection(*(set(row["pnl_dates"]) for row in terms))) < minimum:
        issues.append({"term_id": "", "reason": "INSUFFICIENT_COMMON_TRAIN"})
        terms = []
    if target == "EVOLUTION" and (settings.get("pasteurization") != "ON" or settings.get("maxTrade", "OFF") != "OFF"
                                  or settings.get("testPeriod") not in {"P0Y", "P0Y0M0D"}):
        issues.append({"term_id": "", "reason": "EVOLUTION_PROFILE_UNSUPPORTED"})
        terms = []
    return terms, issues


def prepare(db, campaign, profile, pool, now):
    raws = pool.get("memetic_gen1", [])
    if not raws:
        return []
    rejections = []
    for target in TARGETS:
        terms, issues = validate_terms(raws, profile, target)
        anchor = None
        for term in terms:
            proposal = {"candidate_id": "gen1-" + digest([term["term_id"], term["expression"]])[:24],
                        "expression": term["expression"], "settings": profile["settings"]}
            row = dossier.ensure(db, campaign, proposal, now, role="PROBE", source="memetic_gen1")
            if anchor is None:
                anchor = row
            days = term["pnl_dates"]
            raw = dict(source="FIXTURE" if profile.get("synthetic") else "SAVED_PNL", phase="TRAIN",
                       dates=days, period=[days[0], days[-1]], metrics={}, pnl_points=term["pnl"])
            dossier.observe_measurement(db, campaign, row, raw, phase="TRAIN",
                                        sources={"FIXTURE", "SAVED_PNL"}, now=now)
        proposal_version = digest([campaign.preview["source_version"], terms, issues, target])
        for issue in issues:
            rejections.append({**issue, "target": target})
            from ..events import record
            record(db, campaign.id, "probe:rejected:" + digest([proposal_version, issue]), now,
                   step="probe_handoff", status="REJECTED", reason=issue["reason"], source=target, phase="TRAIN")
        if anchor is None:
            # Keep reasons in campaign history even when a source batch has no proven term.
            continue
        payload = campaign_probe_payload(terms, portable=matching_profile(profile), catalog_ref=profile["version"],
                                         schedule=profile["periods"], synthetic=bool(profile.get("synthetic")))
        payload["minimum_train_days"] = minimum_days(profile, target)
        remaining = campaign.preview["budget"]
        decision = dict(rule="029_GEN1_TRAIN_V1", alternatives=issues, remaining=remaining)
        handoffs.resolve(db, anchor, sender="MEMETIC", receiver=target, purpose="GEN1",
                         version=proposal_version, state="ACCEPTED", reason="GEN1_TRAIN_VERIFIED",
                         now=now, context=decision, draft=payload)
    return rejections


def load(db, owner, draft_id, target, *, campaign_id=None, region=None):
    stmt = (select(Campaign, Handoff).join(Handoff, Handoff.campaign_id == Campaign.id)
            .where(Campaign.owner == owner, Handoff.work_id == draft_id, Handoff.receiver == target,
                   Handoff.purpose == "GEN1", Handoff.state == "ACCEPTED", Handoff.arm == "SINGLE"))
    if campaign_id:
        stmt = stmt.where(Campaign.id == campaign_id)
    if region:
        stmt = stmt.where(Campaign.region == region)
    found = db.execute(stmt).first()
    if found is None:
        raise CampaignError("PROBE_DRAFT_NOT_FOUND", "Gen1 draft is unavailable.", status=404)
    campaign, handoff = found
    return {"id": handoff.work_id, "campaign_id": campaign.id, "region": campaign.region,
            "target": handoff.receiver, "version": handoff.version, "candidate_id": handoff.candidate_id, **handoff.decision["draft"]}


def list_for_campaign(db, campaign):
    stmt = select(Handoff).filter_by(campaign_id=campaign.id, purpose="GEN1", state="ACCEPTED").order_by(Handoff.receiver)
    return [{**handoffs.public(row), "candidate_id": row.candidate_id,
             "terms": len(row.decision["draft"]["terms"])} for row in db.scalars(stmt)]
