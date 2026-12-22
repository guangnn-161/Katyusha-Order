"""Execute frozen allocation rounds through the existing campaign-owned groups."""
from collections import Counter
from dataclasses import dataclass, field
from random import Random

from sqlalchemy import func, select

from app.quality_guards.ast_dedup import FastExprSyntaxError

from . import allocation, directions, dossier, events, ledger, recovery, search
from .adapters import evolution
from .dispatch import WaitingForEvidence
from .identity import trial_key
from .models import AllocationRound, Claim, Event, SearchRound


@dataclass
class Lane:
    config: dict
    parents: list
    raws: list
    rng: Random
    generation: int
    evaluations: int = 0
    spent: int = 0
    exhausted: bool = False
    lines: Counter = field(default_factory=Counter)


def _lanes(plan, pool, initial, profile, original):
    result = []
    for index, cfg in enumerate(plan["directions"]):
        raws = list(pool.get("direction_gen1", {}).get(str(index), original))
        parents = initial
        if cfg["origin"] == "GEN1" and not cfg["kind"].startswith("MEMETIC"):
            parents, _ = evolution.gen1(profile, raws, "EVOLUTION" if cfg["kind"] == "EVOLUTION" else "HEURISTICS")
        result.append(Lane(cfg, parents, raws, Random(cfg["seed"]), 0 if cfg["origin"] == "FIELDS" else 1))
    return result


def _reports(lanes, samples, families, closed, plan, compatibility):
    reports = []
    local_left = max(0, plan["local_cap"] - sum(lane.evaluations for lane in lanes))
    for index, lane in enumerate(lanes):
        cfg = lane.config
        own = [row for row in samples if row["direction"] == index]
        known = [row for row in own if row["eligible"]]
        keys = sorted({row["family"] for row in own})
        usable = [families[key]["signal"] for key in keys if key not in closed]
        signal = next((color for color in ("GREEN", "YELLOW", "RED") if color in usable), "YELLOW" if not keys else "DEAD")
        reasons = list(compatibility.get(index, ()))
        if cfg["origin"] == "PILOT" and len(lane.parents) < (2 if cfg["kind"] == "COMBO" else 1):
            reasons.append("TRAIN_PARENTS_REQUIRED")
        if cfg["origin"] == "FIELDS" and lane.generation and not lane.raws:
            reasons.append("GEN1_REQUIRED")
        if keys and all(key in closed for key in keys):
            reasons.append("FAMILIES_CLOSED")
        if lane.exhausted or lane.generation > cfg["generations"]:
            reasons.append("NO_MORE_CANDIDATES")
        capacity = min(cfg["sim_cap"] - lane.spent, cfg["local_cap"] - lane.evaluations, local_left)
        if capacity <= 0:
            reasons.append("DIRECTION_CAP")
        reserve = cfg.get("reserve", False)
        low_sample = len(known) < plan["allocation"]["minimum_samples"]
        if signal == "RED":
            reasons.append("RADAR_SWITCH_TO_APPROVED_RESERVE")
        eligible = not reasons
        reports.append({"direction": index, "kind": cfg["kind"], "generation": lane.generation,
                        "hypothesis": cfg.get("hypothesis", "default"), "families": keys,
                        "sample_count": sum(row["sharpe"] is not None for row in own),
                        "passed": sum(row["quality"] and row["diverse"] for row in known), "total": len(known),
                        "capacity": max(0, capacity), "signal": signal, "reserve": reserve,
                        "explore": signal == "YELLOW" and (reserve or low_sample),
                        "eligible": eligible, "reasons": reasons, "weight": cfg.get("weight", 1)})
    return reports


def _saved_round(db, campaign, pipeline, profile, pool, lanes, number, snapshot, index, quota, gen1,
                 selected, expires_at, plan):
    lane = lanes[index]
    cfg, generation = lane.config, lane.generation
    saved = db.get(SearchRound, (campaign.id, index, generation))
    if saved is not None:
        return saved
    if recovery.throttled(db, campaign, pipeline.clock()):
        raise WaitingForEvidence
    remaining_generations = cfg["generations"] - generation + 1
    local_share = (cfg["local_cap"] - lane.evaluations + remaining_generations - 1) // remaining_generations
    cap = max(0, min(local_share, plan["local_cap"] - sum(row.evaluations for row in lanes)))
    if expires_at <= pipeline.clock():
        offered, cost, reasons = [], 0, ["DEADLINE"]
    elif not cap:
        offered, cost, reasons = [], 0, ["LOCAL_BUDGET_EXHAUSTED"]
    elif generation == 0:
        offered, cost, reasons = search._probe_candidates(cfg, profile, min(cap, quota))
    else:
        offered, cost, reasons = search._propose(cfg, profile, pool, lane.parents, lane.raws, lane.rng, cap,
                                                 pipeline.clock(), pipeline.transport.safety(profile), selected, generation)
    known = snapshot["families"]
    closed = {key for key, status in known.items() if status["corr_veto"] or status["signal"] in {"RED", "DEAD"}}
    closed.update(snapshot["closed_families"])
    rejected, ready = [], []
    for row in offered:
        try:
            family = directions.family_key(profile, cfg.get("hypothesis", "default"), row["expression"])
        except FastExprSyntaxError:
            reason = "INVALID_EXPRESSION_FOR_RADAR"
        else:
            reason = "FAMILY_CLOSED" if family in closed else None
        if reason:
            rejected.append({"expression": row["expression"], "operation": row["operation"], "parents": [],
                             "reason": reason})
        else:
            ready.append({**row, "family": family})
    return search._seal(db, campaign, pipeline, profile, pool, index, generation, cfg, ready, cost,
                        reasons, lane.rng, gen1, quota, Counter(lane.lines), expires_at,
                        allocation_round=number, initial_rejected=rejected)


def _collect(db, campaign, pipeline, profile, lane, saved, comparators, policy, samples, gen1, selected, developed):
    step = saved.snapshot
    lane.rng.setstate((step["rng"][0], tuple(step["rng"][1]), step["rng"][2]))
    lane.evaluations += step["evaluations"]
    lane.generation += 1
    rows = step["proposals"]
    if not rows:
        lane.exhausted = True
        return Counter()
    outcomes = pipeline.simulate(db, campaign, rows, "search", branch=search.SOURCE[lane.config["kind"]])
    trained, states, probe_outcomes = [], Counter(), {}
    for row in rows:
        claim = db.get(Claim, (campaign.id, "SINGLE", row["trial"]))
        if claim and claim.step == "search":
            states[claim.state] += 1
        if not claim or claim.state != "RECEIVED" or not claim.proof or claim.step != "search":
            continue
        lane.spent += 1
        lane.lines.update(row["roots"])
        evidence = outcomes.get(row["candidate_id"])
        subject = dossier.find(db, campaign, row["candidate_id"])
        outcome = directions.measure_sample(profile, pipeline.transport.sources, row, evidence, comparators, policy)
        train = None if outcome["reason"] == "TECHNICAL" else search._train(
            row, evidence, profile, pipeline.transport, enforce_quality=False)
        if train:
            dossier.observe_measurement(db, campaign, subject, train["train"], phase="TRAIN",
                                        sources=pipeline.transport.sources, now=pipeline.clock())
        if not saved.generation:
            if train:
                probe_outcomes[row["candidate_id"]] = evidence
            continue
        cursor = events.record(db, campaign.id, f"allocation:sample:{row['trial']}", pipeline.clock(),
                               candidate=row["candidate_id"], step="allocation", status="TRAIN_SAMPLE",
                               reason=outcome["reason"], phase="TRAIN", round=step["allocation_round"], family=row["family"])
        samples.append({**outcome, "candidate": row["candidate_id"], "trial": row["trial"], "family": row["family"],
                        "expression": row["expression"], "direction": saved.direction, "event": cursor,
                        "round": step["allocation_round"]})
        if outcome["eligible"] and outcome["quality"] and outcome["diverse"] and train:
            trained.append(train)
            developed.append((row, evidence))
            if row.get("combo"):
                selected.append(row["combo"])
    if saved.generation == 0:
        lane.raws = _record_probe_terms(db, campaign, profile, rows, probe_outcomes, pipeline, gen1)
    elif trained:
        lane.parents = sorted(trained, key=lambda item: (-item["train"]["metrics"]["fitness"], item["ref"]))
    return states


def _record_probe_terms(db, campaign, profile, rows, outcomes, pipeline, gen1):
    terms = search._record_probes(profile, rows, outcomes, pipeline.transport)
    for row in terms:
        gen1[row["term_id"]] = dossier.find(db, campaign, row["term_id"])
    return terms


def execute(db, campaign, profile, pool, pipeline, plan, initial, original, gen1, expires_at):
    policy = plan["allocation"]
    lanes = _lanes(plan, pool, initial, profile, original)
    comparators = [{**row, "trial": trial_key(campaign.owner, row["expression"], row["settings"])} for row in initial]
    samples, developed, selected, closed = [], [], [], set()
    cursor = 0
    for number in range(1, policy["rounds"] + 1):
        saved = db.get(AllocationRound, (campaign.id, "SINGLE", number))
        if saved:
            snapshot = saved.snapshot
        else:
            if campaign.stop_mode == "AFTER_ROUND" or expires_at <= pipeline.clock():
                break
            if recovery.throttled(db, campaign, pipeline.clock()):
                raise WaitingForEvidence
            budget = ledger.search_capacity(db, campaign, policy["round_cap"])
            if not budget["available"]:
                break
            watermark = db.scalar(select(func.max(Event.cursor)).filter_by(campaign_id=campaign.id)) or 0
            eligible = allocation.eligible_samples(samples, watermark)
            radar = directions.radar_families(eligible, sharpe_threshold=profile["thresholds"]["sharpe"],
                                               seed=lanes[0].config["seed"])
            closed.update(key for key, state in radar.items() if state["corr_veto"] or state["signal"] == "DEAD")
            compatibility = {row["direction"]: row["reasons"] for row in campaign.preview["directions"]}
            reports = _reports(lanes, eligible, radar, closed, plan, compatibility)
            snapshot = allocation.freeze(db, campaign, number, watermark, policy, reports, eligible,
                                         budget["available"], cursor, pipeline.clock(), budget=budget, families=radar,
                                         closed=closed)
        closed.update(snapshot["closed_families"])
        cursor = snapshot["exploration_cursor"]
        if snapshot["unallocated"] == snapshot["available"]:
            break
        settlement = Counter()
        for grant in snapshot["grants"]:
            quota = grant["explore"] + grant["exploit"]
            if not quota:
                continue
            index = grant["direction"]
            round_row = _saved_round(db, campaign, pipeline, profile, pool, lanes, number, snapshot, index, quota,
                                     gen1, selected, expires_at, plan)
            settlement.update(_collect(db, campaign, pipeline, profile, lanes[index], round_row, comparators,
                                       policy, samples, gen1, selected, developed))
        events.record(db, campaign.id, f"allocation:close:{number}", pipeline.clock(), step="allocation",
                      status="SETTLED", round=number, phase="TRAIN", received=settlement["RECEIVED"],
                      held=settlement["HELD"], released=settlement["RELEASED"])
    return developed
