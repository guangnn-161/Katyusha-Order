"""Plan bounded Train-only rounds; the campaign worker owns every receipt."""
from collections import Counter
from datetime import datetime, timedelta
from random import Random

from sqlalchemy import func, select

from app.quality_guards.ast_dedup import extract_datafields, parse_fastexpr

from . import dossier, ledger
from .adapters import combo, evolution, heuristics, memetic, probes
from .arms import phase_evidence
from .evidence import quality_pass
from .identity import digest, trial_key
from .models import CampaignRun, Candidate, Claim, Event, Observation, SearchRound

KINDS = ("MEMETIC_LEGACY", "MEMETIC_NEWORDER", "EVOLUTION", "VNS", "PATH", "COMBO")
ORIGINS = {"MEMETIC_LEGACY": {"GEN1", "FIELDS"}, "MEMETIC_NEWORDER": {"GEN1", "FIELDS"},
           "EVOLUTION": {"PILOT", "GEN1"}, "VNS": {"PILOT", "GEN1"}, "PATH": {"PILOT", "GEN1"}, "COMBO": {"PILOT"}}
SOURCE = dict.fromkeys(KINDS[:2], "MEMETIC") | {
    "EVOLUTION": "EVOLUTION", "VNS": "HEURISTICS", "PATH": "HEURISTICS", "COMBO": "RESCUE_TUNER",
}


def duplicate_reason(trial, ancestors, claimed):
    if trial in ancestors:
        return "ANCESTOR_TRIAL"
    return "DUPLICATE_TRIAL" if trial in claimed else None


def deadline(db, campaign):
    start = db.scalar(select(Event.time).filter_by(campaign_id=campaign.id, source_key="start"))
    return datetime.fromisoformat(start) + timedelta(minutes=campaign.draft["direction_plan"].get("minutes", 60))


def bind_gen1_drafts(db, owner, profile, pool, plan):
    from .errors import CampaignError

    attached = {}
    for index, cfg in enumerate(plan["directions"]):
        if not cfg.get("gen1_draft"):
            continue
        target = "EVOLUTION" if cfg["kind"] == "EVOLUTION" else "HEURISTICS"
        source = probes.load(db, owner, cfg["gen1_draft"], target,
                             campaign_id=cfg["source_campaign"], region=profile["region"])
        if (source["catalog_ref"] != profile["version"] or source["profile"] != probes.matching_profile(profile)
                or source["schedule"]["train"] != profile["periods"]["train"]):
            raise CampaignError("GEN1_SCOPE_MISMATCH", "The saved Gen1 draft has a different profile or Train window.")
        frozen = db.get(CampaignRun, cfg["source_campaign"])
        metrics = {raw["term_id"]: raw.get("train_metrics", {}) for raw in frozen.pool.get("memetic_gen1", [])} if frozen else {}
        attached[str(index)] = [{
            **term, "account_id": owner, "phase": "probe", "generation": 1,
            "term_id": "handoff-" + digest([cfg["gen1_draft"], term["term_id"]])[:28],
            "pnl_points": term["pnl"], "pnl_source": "saved_pnl", "pnl_source_ref": cfg["gen1_draft"],
            "train_metrics": metrics.get(term["term_id"], {}),
        } for term in source["terms"]]
    return {**pool, "direction_gen1": attached} if attached else pool


def compatibility(profile, pool, plan):
    if not plan or not plan["directions"]:
        return []
    output = []
    for index, cfg in enumerate(plan["directions"]):
        kind = cfg["kind"]
        why = []
        if cfg["origin"] == "GEN1":
            target = "EVOLUTION" if kind == "EVOLUTION" else "HEURISTICS"
            verified, _ = memetic.verified(pool.get("direction_gen1", {}).get(str(index), pool.get("memetic_gen1", [])),
                                           profile, target)
            if not verified:
                why.append("GEN1_REQUIRED")
            elif not kind.startswith("MEMETIC") and not any(quality_pass(row["metrics"], profile["thresholds"]) for row in verified):
                why.append("GEN1_TRAIN_QUALITY_REQUIRED")
            elif kind.startswith("MEMETIC") and cfg.get("mixed"):
                if len({row["dataset"] for row in verified}) < 2:
                    why.append("MIXED_POOL_REQUIRED")
                common = set.intersection(*(set(row["pnl_dates"]) for row in verified))
                if len(common) < memetic.MIXED_DAYS:
                    why.append("INSUFFICIENT_COMMON_TRAIN")
        if cfg["origin"] == "FIELDS":
            catalog = profile.get("proposal_catalog", {}).get("fields", {})
            if not any(info.get("permitted") is True and (info.get("coverage") or 0) > 0 for info in catalog.values()):
                why.append("NO_VERIFIED_PROBE_FIELDS")
        if kind == "COMBO" and not pool.get("os_pool"):
            why.append("OS_POOL_MISSING")
        output.append({"direction": index, "kind": kind, "reasons": why,
                       "sim_cap": cfg["sim_cap"], "local_cap": cfg["local_cap"], "generations": cfg["generations"]})
    return output


def runtime_state(db, campaign):
    rows = list(db.scalars(select(SearchRound).filter_by(campaign_id=campaign.id)
                          .order_by(SearchRound.direction, SearchRound.generation)))
    claims = {item.trial: item.state for item in db.scalars(select(Claim).filter_by(campaign_id=campaign.id, arm="SINGLE"))}
    rounds = {}
    for row in rows:
        rounds.setdefault(row.direction, []).append(row)
    result = []
    for index, cfg in enumerate(campaign.draft.get("direction_plan", {}).get("directions", [])):
        saved = rounds.get(index, [])
        children = [{**{key: record[key] for key in ("candidate_id", "expression", "generation", "operation",
                                                     "parents", "trial")}, "state": claims.get(record["trial"], "PLANNED")}
                    for row in saved for record in row.snapshot["proposals"]]
        issues = [reason for row in saved for reason in row.snapshot["issues"]]
        rejected = [record for row in saved for record in row.snapshot["rejected"]]
        tally = Counter(item["state"] for item in children)
        result.append({"direction": index, "kind": cfg["kind"], "origin": cfg["origin"],
                       "generations": sum(row.generation > 0 and bool(row.snapshot["proposals"]) for row in saved),
                       "evaluations": sum(row.snapshot["evaluations"] for row in saved), "received": tally["RECEIVED"],
                       "held": tally["HELD"], "released": tally["RELEASED"], "children": children,
                       "rejected": rejected, "issues": list(dict.fromkeys(issues))})
    return result


def _train(row, evidence, profile, transport, *, enforce_quality=True):
    raw = phase_evidence(evidence, "train", profile["periods"]["train"], sources=transport.sources)
    if raw is None or len(raw["pnl_points"]) < 2 or (
        enforce_quality and not quality_pass(raw["metrics"], profile["thresholds"])
    ):
        return None
    known = set(profile.get("probe_fields", {}))
    fields = sorted(extract_datafields(parse_fastexpr(row["expression"], known_fields=known)) & known)
    return {"ref": row["candidate_id"], "expression": row["expression"], "settings": row["settings"], "train": raw,
            "root": row.get("root", row["candidate_id"]), "roots": row.get("roots", [row["candidate_id"]]),
            "fields": fields, "dataset": profile["probe_fields"][fields[0]]["dataset"] if fields else None}


def _parent(db, campaign, ref, gen1):
    return gen1.get(ref) or dossier.find(db, campaign, ref)


def _ancestors(db, parents):
    pending, seen, trials = list(parents), set(), set()
    while pending:
        row = pending.pop()
        if row.id in seen:
            continue
        seen.add(row.id)
        trials.add(row.trial)
        if row.parent_id:
            if parent := db.get(Candidate, row.parent_id):
                pending.append(parent)
        for obs in db.scalars(select(Observation).filter_by(candidate_id=row.id, phase="TRAIN")):
            if obs.payload["event"] == "DEVELOPED":
                pending.extend(item for entry in obs.payload["parents"]
                               if (item := db.get(Candidate, entry["candidate_id"])) is not None)
    return trials


def _seal(db, campaign, pipeline, profile, pool, index, generation, cfg, offered, cost, reasons, rng,
          gen1, child_cap, lines, expires_at, *, allocation_round=None, initial_rejected=()):
    eligible, rejected, candidates = [], list(initial_rejected), {}
    claimed = {item.trial: item.state for item in db.scalars(select(Claim).filter_by(campaign_id=campaign.id))}
    for proposal in offered:
        parents = [_parent(db, campaign, entry["ref"], gen1) for entry in proposal["parents"]]
        parent_ids = [item.id for item in parents]
        trial = trial_key(campaign.owner, proposal["expression"], proposal["settings"])
        primary = parents[0] if parents else None
        ancestor = _ancestors(db, parents)
        root_ids = sorted({
            connected.id for root in parents for connected in _root_ancestry(db, root)
        })
        reason = duplicate_reason(trial, ancestor, claimed) or (
            "DUPLICATE_PROPOSAL" if trial in candidates else None)
        if reason is None and any(lines[root] >= cfg["per_line"] for root in root_ids):
            reason = "LINEAGE_CAP"
        if reason is None and len(eligible) >= child_cap:
            reason = "DIRECTION_SIM_CAP"
        if reason:
            rejected.append({"expression": proposal["expression"], "operation": proposal["operation"],
                             "parents": parent_ids, "reason": reason})
            continue
        key = digest([index, generation, trial])
        row = {"candidate_id": "search-" + key[:24], "expression": proposal["expression"],
               "settings": proposal["settings"], "operation": proposal["operation"], "generation": generation,
               "trial": trial, "roots": root_ids, "parents": parent_ids,
               "expires_at": expires_at.isoformat()}
        if allocation_round is not None:
            row.update(allocation_round=allocation_round, family=proposal["family"])
        if primary:
            row["parent"] = primary.id
        subject = dossier.ensure(db, campaign, row, pipeline.clock(),
                                 role="PROBE" if generation == 0 else "PRIMARY", source=cfg["kind"])
        changes = {**proposal.get("changes", {}), "settings_before": primary.settings if primary else None,
                   "settings_after": subject.settings}
        dossier.observe(db, subject, "DEVELOPED", now=pipeline.clock(), direction=cfg["kind"], generation=generation,
                        operation=row["operation"], changes=changes, forecast=proposal.get("forecast"),
                        parents=[{"candidate_id": candidate.id, "role": entry["role"], "expression": candidate.expression,
                                  "settings": candidate.settings, "sign": entry.get("sign")}
                                 for candidate, entry in zip(parents, proposal["parents"], strict=True)])
        verdict = pipeline.guarded(db, campaign, profile, pool, [row])[row["candidate_id"]]
        if verdict["status"] not in {"PASS", "WARN"}:
            rejected.append({"expression": proposal["expression"], "operation": proposal["operation"],
                             "parents": parent_ids, "reason": verdict["status"]})
            continue
        row["warnings"] = sorted(pipeline.warning_ids)
        row["candidate_id"] = subject.id
        row["forecast"] = proposal.get("forecast")
        if "cycle_row" in proposal:
            c = proposal["cycle_row"]
            row["combo"] = {key: c[key] for key in ("kind", "companion_id", "target_root", "id", "scope")}
            row["combo"]["pnl"] = proposal["comparator_curve"]
        candidates[trial] = row
        lines.update(root_ids)
        eligible.append(row)
    saved = SearchRound(campaign_id=campaign.id, direction=index, generation=generation,
                        snapshot={"rng": rng.getstate(), "evaluations": cost, "proposals": eligible,
                                  "rejected": rejected, "issues": list(dict.fromkeys(reasons)),
                                  **({"allocation_round": allocation_round} if allocation_round is not None else {})})
    db.add(saved)
    db.flush()
    return saved


def _root_ancestry(db, row):
    pending, seen = [row], set()
    while pending:
        candidate = pending.pop()
        if candidate.id in seen:
            continue
        seen.add(candidate.id)
        parents = {candidate.parent_id} if candidate.parent_id else set()
        for observation in db.scalars(select(Observation).filter_by(candidate_id=candidate.id, phase="TRAIN")):
            if observation.payload["event"] == "DEVELOPED":
                parents.update(item["candidate_id"] for item in observation.payload["parents"])
        if not parents:
            yield candidate
        else:
            pending.extend(parent for ref in parents if (parent := db.get(Candidate, ref)) is not None)


def _probe_candidates(cfg, profile, cap):
    from .adapters.catalog import Catalog
    if not profile.get("proposal_catalog"):
        return [], 0, ["NO_VERIFIED_PROBE_FIELDS"]
    catalog = Catalog(profile)
    rows, seen = [], 0
    for field in catalog.selected([]):
        if seen >= cap:
            break
        seen += 1
        metadata = profile.get("probe_fields", {}).get(field)
        if (catalog.field_issue(field) or not metadata or metadata.get("verified") is not True
                or "rank" not in catalog.registry):
            continue
        value = field if metadata["type"] == "MATRIX" else f"vec_avg({field})" if "vec_avg" in catalog.registry else None
        if value:
            rows.append({"expression": f"rank({value})", "settings": profile["settings"],
                         "operation": "GEN1_PROBE", "parents": [], "changes": {"field": field}})
    return rows, seen, [] if rows else ["NO_VERIFIED_PROBE_FIELDS"]


def _record_probes(profile, rows, outcomes, transport):
    result = []
    for row in rows:
        train = _train(row, outcomes.get(row["candidate_id"]), profile, transport, enforce_quality=False)
        if train is None or len(train["fields"]) != 1:
            continue
        field = train["fields"][0]
        raw = train["train"]
        term = profile["probe_fields"][field]
        result.append({"account_id": profile["owner"], "phase": "probe", "generation": 1, "term_id": row["candidate_id"],
                       "dataset": term["dataset"], "field": field, "field_type": term["type"], "expression": row["expression"],
                       "profile": probes.matching_profile(profile), "pnl_source": "saved_pnl",
                       "pnl_source_ref": row["candidate_id"], "pnl_points": raw["pnl_points"], "train_metrics": raw["metrics"],
                       "provenance": {"source": "memetic", "generation": 1, "label": "CLEAN", "verified": True,
                                      "source_run_id": row["candidate_id"], "source_ref": row["candidate_id"],
                                      "evidence_window": {"start": raw["period"][0], "end": raw["period"][-1]}}})
    return result


def _propose(cfg, profile, pool, parents, raws, rng, cap, now, safety, selected, generation):
    kind = cfg["kind"]
    if kind.startswith("MEMETIC"):
        candidates, cost, reasons = memetic.propose(cfg, profile, raws, rng, cap)
        if generation > 1 and parents:
            for entry in candidates:
                entry["parents"].insert(0, {"ref": parents[0]["ref"], "role": "LEADING"})
        return candidates, cost, reasons
    if kind == "EVOLUTION":
        return evolution.propose(cfg, profile, parents, rng, cap)
    if kind == "COMBO":
        if len(parents) < 2:
            return [], 0, ["TWO_TRAIN_PARENTS_REQUIRED"]
        child, reasons = combo.propose(profile, *parents[:2], pool.get("os_pool"), now, pool=pool,
                                       safety=safety, selected=selected)
        return [child] if child else [], 1, reasons
    terms, _ = memetic.verified(raws, profile)
    return heuristics.propose(cfg, profile, parents, rng, cap, terms=terms)


def execute(db, campaign, profile, pool, pipeline, development):
    plan = campaign.draft.get("direction_plan")
    if not plan or not plan["directions"]:
        return []
    expires_at = deadline(db, campaign)
    initial = [item for row, evidence in development if (item := _train(row, evidence, profile, pipeline.transport))]
    original = pool.get("memetic_gen1", [])
    accepted_terms, _ = memetic.verified(original, profile)
    for terms in pool.get("direction_gen1", {}).values():
        verified, _ = memetic.verified(terms, profile)
        accepted_terms.extend(verified)
    gen1 = {}
    for term in accepted_terms:
        local = "gen1-" + digest([term["term_id"], term["expression"]])[:24]
        gen1[term["term_id"]] = dossier.ensure(db, campaign, {
            "candidate_id": local, "expression": term["expression"], "settings": profile["settings"],
        }, pipeline.clock(), role="PROBE", source="memetic_gen1")
    if plan.get("allocation"):
        from . import allocated_search

        return allocated_search.execute(db, campaign, profile, pool, pipeline, plan, initial, original, gen1, expires_at)
    all_new, selected_combos, total_evaluations = [], [], 0
    for index, cfg in enumerate(plan["directions"]):
        parents, raws, lines = initial, list(pool.get("direction_gen1", {}).get(str(index), original)), Counter()
        if cfg["origin"] == "GEN1" and not cfg["kind"].startswith("MEMETIC"):
            parents, _ = evolution.gen1(profile, raws, "EVOLUTION" if cfg["kind"] == "EVOLUTION" else "HEURISTICS")
        rng, used, spent = Random(cfg["seed"]), 0, 0
        for generation in range(0 if cfg["origin"] == "FIELDS" else 1, cfg["generations"] + 1):
            saved = db.get(SearchRound, (campaign.id, index, generation))
            if not saved:
                cap = min(cfg["local_cap"] - used, plan["local_cap"] - total_evaluations)
                children_left = cfg["sim_cap"] - spent
                rounds_left = cfg["generations"] - generation + 1
                shared_used = db.scalar(select(func.count()).select_from(Claim).where(
                    Claim.campaign_id == campaign.id, Claim.arm == "SINGLE", Claim.step == "search",
                    Claim.state.in_(ledger.ACTIVE),
                ))
                shared_left = plan["sim_cap"] - shared_used
                child_cap = min(shared_left, (children_left + rounds_left - 1) // rounds_left)
                cap = (cap + rounds_left - 1) // rounds_left
                if not cap or child_cap <= 0 or pipeline.clock() >= expires_at:
                    if pipeline.clock() >= expires_at:
                        reason = "DEADLINE"
                    elif shared_left <= 0:
                        reason = "SHARED_SIM_CAP"
                    else:
                        reason = "BUDGET_EXHAUSTED"
                    offered, cost, reasons = [], 0, [reason]
                elif generation == 0:
                    offered, cost, reasons = _probe_candidates(cfg, profile, min(cap, child_cap))
                else:
                    offered, cost, reasons = _propose(cfg, profile, pool, parents, raws, rng, cap, pipeline.clock(),
                                                     pipeline.transport.safety(profile), selected_combos, generation)
                saved = _seal(db, campaign, pipeline, profile, pool, index, generation, cfg, offered, cost,
                              reasons, rng, gen1, child_cap, Counter(lines), expires_at)
            snap = saved.snapshot
            rng.setstate((snap["rng"][0], tuple(snap["rng"][1]), snap["rng"][2]))
            used += snap["evaluations"]
            total_evaluations += snap["evaluations"]
            rows = snap["proposals"]
            if not rows:
                break
            outcomes = pipeline.simulate(db, campaign, rows, "search", branch=SOURCE[cfg["kind"]])
            next_parents = []
            for row in rows:
                claim = db.get(Claim, (campaign.id, "SINGLE", row["trial"]))
                if claim:
                    spent += 1
                    lines.update(row["roots"])
                evidence = outcomes.get(row["candidate_id"])
                if candidate := _train(row, evidence, profile, pipeline.transport, enforce_quality=generation != 0):
                    subject = dossier.find(db, campaign, row["candidate_id"])
                    dossier.observe_measurement(db, campaign, subject, candidate["train"],
                        phase="TRAIN", sources=pipeline.transport.sources, now=pipeline.clock())
                    if generation:
                        all_new.append((row, evidence))
                        next_parents.append(candidate)
                        if row.get("combo"):
                            selected_combos.append(row["combo"])
            if generation == 0:
                raws = _record_probes(profile, rows, outcomes, pipeline.transport)
                for raw in raws:
                    gen1[raw["term_id"]] = dossier.find(db, campaign, raw["term_id"])
            elif next_parents:
                parents = sorted(next_parents, key=lambda item: (-item["train"]["metrics"]["fitness"], item["ref"]))
            else:
                break
    return all_new
