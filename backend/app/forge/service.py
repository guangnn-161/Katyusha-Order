from __future__ import annotations

import math
import random
from collections import Counter, defaultdict

import numpy as np
from app.brain.vendor_path import ensure_vendor_path

ensure_vendor_path()
import validator as V  # noqa: E402

from app.brain import engine
from app.catalog import service as catalog
from app.generation import service as generation
from app.simulation import service as simulation
from app.experiment_core.algorithms import ThompsonBandit
from app.forge import checkpoints
from app.quality_guards import integration as quality
from app.experiment_core.identity import canonical_expression

PREFERRED_NEUTRALIZATIONS = [
    "REVERSION_AND_MOMENTUM", "CROWDING", "INDUSTRY", "SUBINDUSTRY", "SECTOR",
    "SLOW", "FAST", "STATISTICAL", "MARKET",
]


def _context_policy(region: str, delay: int, instrument: str, requested_universe: str = "") -> dict:
    universes = engine.valid_universes(instrument, region, delay)
    if requested_universe and requested_universe in universes:
        universes = [requested_universe] + [x for x in universes if x != requested_universe]
    if not universes and requested_universe:
        universes = [requested_universe]
    # AutoPilot never uses neutralization NONE.  Automatic research should always be evaluated
    # under an actual risk-control transformation; if BRAIN exposes only NONE for a context, the
    # context is rejected instead of silently weakening the research protocol.
    neuts = [str(x) for x in engine.valid_neutralizations(instrument, region, delay)
             if str(x or "").upper() != "NONE"]
    ordered = [x for x in PREFERRED_NEUTRALIZATIONS if x in neuts]
    ordered += sorted(x for x in neuts if x not in ordered)
    return {
        "universes": universes,
        "neutralizations": ordered,
        "primary_universe": universes[0] if universes else requested_universe,
        "primary_neutralization": ordered[0] if ordered else "",
        "excluded_neutralizations": ["NONE"],
    }




def _context_pairs(contexts: dict) -> list[tuple[str, str]]:
    """Return every valid universe/neutralization pair in a diversity-first order.

    The ordering deliberately changes both axes early rather than exhausting every
    neutralization inside one universe first. No pair repeats until the complete
    pair space has been visited.
    """
    universes = [str(x) for x in (contexts.get("universes") or []) if x]
    neutralizations = [str(x) for x in (contexts.get("neutralizations") or []) if x]
    if not universes or not neutralizations:
        return []
    out: list[tuple[str, str]] = []
    seen = set()
    for shift in range(len(neutralizations)):
        for u_index, universe in enumerate(universes):
            pair = (universe, neutralizations[(u_index + shift) % len(neutralizations)])
            if pair not in seen:
                seen.add(pair)
                out.append(pair)
    return out


def _assign_contexts(expressions: list[str], pairs: list[tuple[str, str]],
                     prior: dict[str, tuple[str, str]] | None = None, seed: int = 731) -> list[dict]:
    """Seeded shuffled decks balance coverage without contiguous setting blocks."""
    rng = random.Random(seed)
    deck = []
    out = []
    for expr in expressions:
        choices = [p for p in pairs if not prior or p != prior.get(expr)] or pairs
        if not choices:
            continue
        available = [p for p in deck if p in choices]
        if not available:
            deck = list(pairs)
            rng.shuffle(deck)
            available = [p for p in deck if p in choices]
        pair = available[0]
        deck.remove(pair)
        out.append({"expr": expr, "universe": pair[0], "neutralization": pair[1]})
    return out


def _assignment_map(assignments: list[dict]) -> dict[str, tuple[str, str]]:
    return {str(x.get("expr") or ""): (str(x.get("universe") or ""), str(x.get("neutralization") or ""))
            for x in assignments if x.get("expr")}


def preview(*, dataset_ids: list[str], region: str, delay: int, universe: str, instrument: str = "EQUITY",
            mode: str = "single", field_ids: list[str] | None = None) -> dict:
    fields = catalog.local_fields(dataset_ids, instrument, region, delay, universe, field_ids=field_ids or [])
    contexts = _context_policy(region, delay, instrument, universe)
    return {
        "dataset_ids": dataset_ids,
        "mode": mode,
        "field_count": len(fields),
        "fields_sample": fields[:20],
        "contexts": contexts,
        "ready": bool(fields and contexts.get("primary_universe") and contexts.get("neutralizations")),
    }


def _proposal_pool(fields: list[dict], mode: str, target: int, seed: int, max_operators: int, scope: str = "",
                   boost: set[str] | None = None) -> tuple[list[str], dict[str, str], dict[str, int]]:
    rng = random.Random(seed)
    target = max(12, min(int(target), 2000))
    arms = ["operator_atlas", "typed_grammar", "enumeration", "template", "historical_neighbor", "typed_crossover"]
    priors = checkpoints.priors(arms, scope)
    bandit = ThompsonBandit(arms, priors, seed=seed)
    allocation = {a: 1 for a in arms}
    for _ in range(max(0, target - len(arms))):
        allocation[bandit.choose()] += 1

    pools: dict[str, list[str]] = {
        # The Atlas arm deliberately covers the complete available REGULAR operator catalog and
        # uses the live signatures/keyword metadata. Other arms remain as strong structural priors.
        "operator_atlas": generation._operator_atlas_proposals(
            fields, mode, max_operators, max(target, allocation["operator_atlas"] * 8), seed=seed, boost=boost
        ),
        # Data-aware plan: operators fit each field's values/events/counts and its data family
        # (analyst, fundamental, price-volume, news, options, model); the run seed keeps resume exact.
        "typed_grammar": generation._grammar_proposals(fields, mode, max(target, allocation["typed_grammar"] * 6),
                                                       seed=seed ^ 0x6A7A, max_operators=max_operators, boost=boost),
        "enumeration": generation._enumeration_proposals(fields, mode, max(target, allocation["enumeration"] * 8)),
        "template": generation._template_proposals(fields, mode, max_operators, max(target, allocation["template"] * 5)),
        "historical_neighbor": generation._historical_neighbor_proposals(fields, max(target, allocation["historical_neighbor"] * 5)),
    }
    # Recombine compatible subtrees from independently generated families. All children
    # still pass the same datatype, operator-count and single/multi-field validator.
    from app.experiment_core.typed_ir import typed_crossover
    parents = []
    for expression in dict.fromkeys(e for values in pools.values() for e in values):
        try:
            V.parse(expression)
        except V.ParseError:
            # Keep invalid proposals in their original pool for the rejection ledger,
            # but never use them as parents for typed subtree crossover.
            continue
        parents.append(expression)
    rng.shuffle(parents)
    children = []
    for i in range(min(target * 2, len(parents))):
        if len(parents) < 2:
            break
        try:
            child, reason = typed_crossover(parents[i], rng.choice(parents), fields, rng)
            if child != parents[i]:
                children.append(child)
        except (V.ParseError, ValueError, TypeError, AttributeError):
            continue
    pools["typed_crossover"] = children
    for values in pools.values():
        rng.shuffle(values)
    chosen: list[str] = []
    source: dict[str, str] = {}
    seen = set()
    # Honor learned allocations with an exploration floor and deterministic spillover.
    cursors = {a: 0 for a in arms}
    order = [a for a in arms for _ in range(allocation[a])]
    rng.shuffle(order)
    order = arms + order
    for arm in order:
        if len(chosen) >= target:
            break
        alternatives = [arm] + [a for a in arms if a != arm]
        for candidate_arm in alternatives:
            values = pools[candidate_arm]
            while cursors[candidate_arm] < len(values) and values[cursors[candidate_arm]] in seen:
                cursors[candidate_arm] += 1
            if cursors[candidate_arm] < len(values):
                expr = values[cursors[candidate_arm]]; cursors[candidate_arm] += 1
                seen.add(expr); chosen.append(expr); source[expr] = candidate_arm
                break
    return chosen, source, allocation


def _diverse_candidate_order(expressions: list[str], fields: list[dict], limit: int, seed: int) -> list[str]:
    """Order valid candidates so field/operator reuse happens only after diversity is exhausted.

    Field diversity is a hard first preference: if any remaining candidate uses a field not yet used
    in the current cycle, candidates that repeat an already-used primary field are temporarily
    ignored. Operator signatures receive the same treatment where possible, while individual
    operator usage is balanced with a least-used score. Cycles reset only when no remaining
    candidate can satisfy the unused set.
    """
    rng = random.Random(int(seed or 0) ^ 0xD1A5E)
    field_ids = {str(f.get("id") or "") for f in fields if f.get("id")}
    rows=[]
    for expr in dict.fromkeys(expressions):
        used_fields=generation._fields_in(expr,field_ids)
        ops=generation._operators_in(expr)
        rows.append({"expr":expr,"fields":used_fields,"primary":used_fields[0] if used_fields else "",
                     "ops":ops,"sig":tuple(sorted(ops))})
    selected=[];remaining=list(rows);used_field_cycle=set();used_sig_cycle=set();op_counts=Counter()
    while remaining and len(selected)<max(1,int(limit)):
        fresh_field=[r for r in remaining if r["primary"] and r["primary"] not in used_field_cycle]
        field_pool=fresh_field or remaining
        if not fresh_field: used_field_cycle.clear()
        fresh_sig=[r for r in field_pool if r["sig"] and r["sig"] not in used_sig_cycle]
        pool=fresh_sig or field_pool
        if not fresh_sig: used_sig_cycle.clear()
        rng.shuffle(pool)
        def score(r):
            # Prefer operator sets that have been used least overall. More operators are not
            # inherently better; max_operators remains a ceiling rather than a target.
            op_reuse=sum(op_counts[o] for o in r["ops"])
            return (-op_reuse, len(set(r["ops"])), len(set(r["fields"])))
        pick=max(pool,key=score)
        selected.append(pick["expr"]);remaining.remove(pick)
        if pick["primary"]: used_field_cycle.add(pick["primary"])
        if pick["sig"]: used_sig_cycle.add(pick["sig"])
        for op in pick["ops"]: op_counts[op]+=1
    return selected



def _candidate_samples(expressions: list[str], fields: list[dict], source_of: dict[str, str], scores: dict[str, dict] | None = None, limit: int = 12, context_of: dict[str, tuple[str, str]] | None = None) -> list[dict]:
    """Return lightweight candidate cards for live AutoPilot UI telemetry."""
    field_ids = {str(f.get("id") or "") for f in fields if f.get("id")}
    out=[]
    for expr in expressions[:max(1, int(limit))]:
        ops=generation._operators_in(expr)
        used_fields=generation._fields_in(expr, field_ids)
        row={
            "expression": expr,
            "source": source_of.get(expr, "local"),
            "fields": used_fields[:4],
            "field_count": len(used_fields),
            "operators": ops[:8],
            "operator_count": len(ops),
        }
        if context_of and expr in context_of:
            universe, neutralization = context_of[expr]
            row.update({
                "universe": universe,
                "neutralization": neutralization,
                "context": f"{universe} · {neutralization}",
            })
        if scores and expr in scores:
            score=scores[expr]
            row.update({
                "robust_score": score.get("robust_score"),
                "mean_sharpe": score.get("mean_sharpe"),
                "mean_fitness": score.get("mean_fitness"),
                "pass_rate": score.get("pass_rate"),
            })
        out.append(row)
    return out

def _number(value, default=None):
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (ValueError, TypeError):
        return default


def _row_score(row: dict) -> float:
    sh = _number(row.get("sharpe"), -5.)
    fit = _number(row.get("fitness"), -5.)
    turn = abs(_number(row.get("turnover"), .70))
    dd = abs(_number(row.get("drawdown"), .20))
    correlations = [_number(row.get(k)) for k in ("self_corr", "prod_corr", "powerpool_corr")]
    known = [abs(c) for c in correlations if c is not None]
    # No numeric correlation evidence: explicit uncertainty penalty, never fabricated zero.
    correlation_penalty = .12 * max(known) if known else .06
    complexity = len(generation._operators_in(str(row.get("expr") or "")))
    return .34*sh + .30*fit + .22*bool(row.get("passed")) - .08*turn - .04*dd - correlation_penalty - .01*complexity


def _aggregate(rows: list[dict]) -> list[dict]:
    groups = defaultdict(list)
    for row in rows:
        if row.get("expr"):
            groups[row["expr"]].append(row)
    out = []
    for expr, vals in groups.items():
        # Holdout observations are displayed separately, never fed into selection scores.
        development = [v for v in vals if v.get("stage") != "holdout"]
        distinct = {}
        for i, v in enumerate(development):
            key = (v.get("universe"), v.get("neutralization"), v.get("test_period"))
            distinct[key if any(key) else (i,)] = v
        evidence = list(distinct.values())
        scores = [_row_score(v) for v in evidence]
        def mean_metric(key, observations=evidence):
            numbers = [_number(v.get(key)) for v in observations]
            numbers = [v for v in numbers if v is not None]
            return float(np.mean(numbers)) if numbers else None
        pass_rate = sum(bool(v.get("passed")) for v in evidence) / max(1, len(evidence))
        robust = float(np.mean(scores) - .35*np.std(scores) + .15*min(scores) + .35*pass_rate) if scores else -9.
        sh, fit = mean_metric("sharpe"), mean_metric("fitness")
        negative = sh is not None and fit is not None and sh <= -1 and abs(fit) >= .8
        out.append({"expression": expr, "contexts": len(evidence), "pass_rate": pass_rate,
                    "mean_sharpe": sh, "mean_fitness": fit, "robust_score": robust,
                    "worst_context_score": min(scores) if scores else None, "rows": vals,
                    "complexity": len(generation._operators_in(expr)),
                    "evidence_level": "settings tested" if len(evidence)>1 else "baseline only",
                    "correlation_known": any(_number(v.get("prod_corr")) is not None for v in vals),
                    "inversion_candidate": negative, "suggested_expression": f"-({expr})" if negative else "",
                    "holdout": [v for v in vals if v.get("stage") == "holdout"],
                    "recommendation": "Consider inversion" if negative else "Needs further checks"})
    out.sort(key=lambda x: (-x["robust_score"], x["complexity"], x["expression"]))
    return out


def _promote(ranked, fields, limit, seed):
    eligible = [r for r in ranked if (r.get("mean_sharpe") or 0)>0 and (r.get("mean_fitness") or 0)>0]
    if not eligible or limit <= 0:
        return []
    # Quality slots plus a diversity reserve. No minimum count forces weak families through.
    floor = max(.05, eligible[0]["robust_score"]*.45)
    strong = [r["expression"] for r in eligible if r["robust_score"] >= floor]
    quality = strong[:max(1, math.ceil(limit*.75))]
    remaining = [r["expression"] for r in eligible if r["expression"] not in quality]
    return (quality + _diverse_candidate_order(remaining, fields, max(0,limit-len(quality)), seed))[:limit]


def _frontier(rows):
    for a in rows:
        a["pareto"] = not any(b is not a and b["contexts"] == a["contexts"] and
            b["robust_score"] >= a["robust_score"] and b["complexity"] <= a["complexity"] and
            (b["robust_score"] > a["robust_score"] or b["complexity"] < a["complexity"]) for b in rows)
    return rows


def run(*, dataset_ids: list[str], region: str, delay: int, universe: str, instrument="EQUITY",
        mode="single", field_ids=None, candidate_budget=120, concurrency=3, max_operators=6, seed=731,
        configuration_budget=0, holdout_years=3, verify_finalists=False, ai_review=False,
        run_id="", progress=lambda **_: None, should_cancel=lambda: False):
    request = dict(dataset_ids=dataset_ids,region=region,delay=delay,universe=universe,instrument=instrument,
                   mode=mode,field_ids=field_ids or [],candidate_budget=candidate_budget,concurrency=concurrency,
                   max_operators=max_operators,seed=seed,configuration_budget=configuration_budget,
                   holdout_years=holdout_years,verify_finalists=verify_finalists,ai_review=ai_review)
    run_id = run_id or checkpoints.create(request)
    state = checkpoints.load(run_id)
    if state.get("status") == "done":
        return state["result"]
    state["status"] = "running"
    def save():
        checkpoints.save(run_id, state)
    try:
        if "valid" not in state:
            if mode not in {"single", "multi"}:
                raise ValueError("mode must be single or multi")
            fields = catalog.local_fields(dataset_ids,instrument,region,delay,universe,field_ids=field_ids or [])
            if not fields:
                raise ValueError("Sync the selected fields and exact scope in Data Catalog first.")
            contexts = _context_policy(region,delay,instrument,universe)
            pairs = _context_pairs(contexts)
            if not pairs:
                raise ValueError("No valid universe/neutralization pairs for this scope.")
            cap = int(configuration_budget or candidate_budget*2)
            required=candidate_budget+(1 if holdout_years or verify_finalists else 0)
            if cap < required:
                raise ValueError(f"Configuration budget must cover {candidate_budget} baseline candidates plus at least one finalist validation ({required} minimum).")
            scope = f"{instrument}:{region}:D{delay}:{universe}"
            progress(phase="planning",autopilot_stage="planning",message="Building typed candidates and frozen research protocol",run_id=run_id)
            # Operators with evidence in your results are explored first (proposals are frozen in the
            # checkpoint, so Resume stays exact even as new evidence arrives).
            try:
                from app.insights.learning import boosted_operators
                evidence_ops = boosted_operators(region, delay)
            except Exception:
                evidence_ops = set()
            state["evidence_operators"] = sorted(evidence_ops)
            proposals, sources, allocation = _proposal_pool(fields,mode,candidate_budget*3,seed,max_operators,scope=scope,boost=evidence_ops)
            checked = generation.validate_expressions(proposals,fields,max_operators,multi_field=mode=="multi")
            seen = set()
            for row in checked["results"]:
                if not row.get("ok"):
                    continue
                identity = canonical_expression(row["expr"])
                if identity in seen:
                    row["ok"] = False
                    row.setdefault("issues",[]).append({"code":"DUPLICATE","message":"Same parsed expression already proposed"})
                seen.add(identity)
            valid = _diverse_candidate_order([r["expr"] for r in checked["results"] if r.get("ok")],fields,candidate_budget,seed)
            if not valid:
                raise ValueError("No valid expressions; inspect field types and operator contracts.")
            state.update(fields=fields,contexts=contexts,pairs=pairs,valid=valid,sources=sources,allocation=allocation,
                         ledger=checked["results"],configuration_budget=cap,scope=scope,
                         operator_contracts=generation._regular_operator_catalog(),
                         context_policy="seeded shuffled coverage", baseline=_assign_contexts(valid,pairs,seed=seed))
            save()
        fields, contexts, pairs, valid = state["fields"],state["contexts"],state["pairs"],state["valid"]
        cap = state["configuration_budget"]
        common = dict(region=region,delay=delay,instrument=instrument,decay=4,truncation=.08,
                      pasteurization="ON",unit_handling="VERIFY",nan_handling="OFF",max_trade="OFF",
                      visualization=False,concurrency=max(3,min(int(concurrency),8)),limit_of_multi=10,
                      max_turnover=.70,min_sharpe=1.,min_fitness=.8,max_corr=.90,tag="",winner_tag="",
                      winner_color="GREEN",tag_winners_above=2.,randomize=False,resource_profile="balanced",
                      adaptive_orchestration=True,cache_policy="prefer_cache",experiment_id=run_id)
        if "simulation_settings" not in state:
            state["simulation_settings"] = common
            save()
        common = state["simulation_settings"]
        guards = quality.BranchGuards("autopilot", sessions=checkpoints.SessionLocal)
        preflight = state.setdefault("preflight", {})
        def stage(name, assignments, *, period="P0Y0M0D", evidence=False):
            entry = state["stages"].setdefault(name,{"assignments":assignments,"next":0,"test_period":period})
            period=entry.setdefault("test_period",period)
            configs = entry["assignments"]
            while entry["next"] < len(configs):
                if should_cancel():
                    raise InterruptedError("AutoPilot paused; resume from saved configurations.")
                offset = entry["next"]
                batch = configs[offset:offset+max(3,int(concurrency))*10]
                if not entry.get("pending"):
                    batch = batch[:max(0,cap-state["spent"])]
                    if not batch:
                        break
                    entry["pending_count"] = len(batch)
                    groups = defaultdict(list)
                    for index, config in enumerate(batch, offset):
                        key = config["universe"], config["neutralization"]
                        settings = {**common, "universe": key[0], "neutralization": key[1], "test_period": period}
                        groups[key].append(quality.candidate(f"{run_id}:{name}:{index}", config["expr"], settings))
                    verdicts = {}
                    for candidates in groups.values():
                        verdicts.update(guards.preflight(region, candidates))
                    preflight.update(verdicts)
                    batch = [config for index, config in enumerate(batch, offset)
                             if verdicts.get(f"{run_id}:{name}:{index}", {}).get("status") not in quality.BLOCKED]
                    if not batch:
                        entry["next"] += entry.pop("pending_count")
                        save()
                        continue
                    entry["pending"] = batch
                    state["spent"] += len(batch)
                    save()
                batch = entry["pending"]
                samples = _candidate_samples([x["expr"] for x in batch],fields,state["sources"])
                def telemetry(*, _batch_samples=samples, **details):
                    details.update(autopilot_stage="stage1" if name=="baseline" else "stage2",
                        run_id=run_id,proposal_count=len(state["ledger"]),validated_count=len(valid),
                        survivor_count=len(state.get("promoted",[])),configuration_budget=cap,
                        configurations_reserved=state["spent"],
                        sample_candidates=_batch_samples)
                    progress(**details)
                telemetry(phase=name,message=f"{name.title()} · {offset}/{len(configs)} · budget {state['spent']}/{cap}")
                output = simulation.run_simulation(expressions=[x["expr"] for x in batch],
                    universes=contexts["universes"],neutralizations=contexts["neutralizations"],
                    explicit_configs=batch,test_period=period,check_submission=evidence and verify_finalists,
                    get_pnl=evidence,get_stats=evidence,progress=telemetry,should_cancel=should_cancel,
                    alpha_source="autopilot", **common)
                rows = output.get("results") or []
                if guards.identity and name in {"inversion", "settings"}:
                    parents = {row["expr"]: row["parent"] for row in state["ledger"] if row.get("parent")}
                    baselines = {(row["expr"], row.get("universe"), row.get("neutralization")): row
                                 for row in state["rows"] if row["stage"] == "baseline"}
                    positions = {(cfg["expr"], cfg["universe"], cfg["neutralization"]): i
                                 for i, cfg in enumerate(batch)}
                    for row in rows:
                        expr, u, n = row.get("expr"), row.get("universe"), row.get("neutralization")
                        parent = parents.get(expr, expr)
                        baseline = baselines.get((parent, u, n))
                        if baseline and (expr, u, n) in positions:
                            guards.complete_simulation(
                                quality.attempt_id("autopilot", run_id, name, offset, positions[(expr, u, n)]),
                                baseline.get("alpha_id"), parent, row,
                                {**quality.simulation_settings(common), "universe": u, "neutralization": n,
                                 "test_period": period},
                            )
                for row in rows:
                    item = dict(row,stage=name,test_period=period)
                    key=(item.get("expr"),item.get("universe"),item.get("neutralization"),name)
                    state["rows"]=[r for r in state["rows"] if (r.get("expr"),r.get("universe"),r.get("neutralization"),r.get("stage")) != key]
                    state["rows"].append(item)
                state["reused"] = state.get("reused",0)+int(output.get("reused",0))
                if should_cancel() or output.get("cancelled"):
                    save()
                    raise InterruptedError("AutoPilot paused; completed trials will be reused on resume.")
                entry["next"] += entry.pop("pending_count", len(batch))
                entry.pop("pending",None)
                save()
        stage("baseline",state["baseline"])
        baseline = _aggregate([r for r in state["rows"] if r["stage"]=="baseline"])
        if "inversions" not in state:
            negative=[r for r in baseline if r["inversion_candidate"]]
            negative.sort(key=lambda r:-(abs(r["mean_sharpe"])+abs(r["mean_fitness"])))
            proposed=[r["suggested_expression"] for r in negative[:max(1,candidate_budget//10)]]
            checked=generation.validate_expressions(proposed,fields,max_operators+1,multi_field=mode=="multi") if proposed else {"results":[]}
            accepted=[r["expr"] for r in checked["results"] if r.get("ok")]
            originals={x["expr"]:x for x in state["baseline"]}
            state["inversions"]=[dict(originals[n["expression"]],expr=n["suggested_expression"]) for n in negative if n["suggested_expression"] in accepted]
            state["ledger"].extend(dict(r,source="inversion",parent=next((n["expression"] for n in negative if n["suggested_expression"]==r["expr"]),"")) for r in checked["results"])
            state["sources"].update({e:"inversion" for e in accepted})
            save()
        stage("inversion",state["inversions"])
        if "promoted" not in state:
            ranked=_aggregate(state["rows"])
            limit=min(max(1,candidate_budget//2),max(0,(cap-state["spent"])*2//3))
            state["promoted"]=_promote(ranked,fields,limit,seed)
            state["robustness"]=_assign_contexts(state["promoted"],pairs,prior=_assignment_map(state["baseline"]+state["inversions"]),seed=seed+1) if len(pairs)>1 else []
            save()
        stage("settings",state["robustness"])
        if "finalists" not in state:
            tested=_aggregate(state["rows"])
            eligible=[r for r in tested if r["expression"] in state["promoted"]]
            state["finalists"]=_promote(eligible,fields,min(max(1,candidate_budget//5),cap-state["spent"]),seed)
            save()
        if holdout_years or verify_finalists:
            stage("holdout" if holdout_years else "checks",
                  [x for x in state["baseline"]+state["inversions"] if x["expr"] in state["finalists"]],
                  period=f"P{holdout_years}Y0M0D",evidence=True)
        final=_frontier(_aggregate(state["rows"]))
        for r in final:
            r["source"]=state["sources"].get(r["expression"],"local")
            r["holdout_available"]=any(isinstance(x.get("test"),dict) and any(x["test"].get(k) is not None for k in ("sharpe","fitness")) for x in r["holdout"])
            r["promotion_reason"]="Positive evidence; quality/diversity reserve" if r["expression"] in state["promoted"] else "Not promoted within evidence and budget limits"
        # Rank within evidence tiers; do not compare baseline-only scores to settings-tested scores.
        final.sort(key=lambda r:(-r["contexts"],-r["robust_score"],r["complexity"]))
        if ai_review and "ai" not in state:
            from app.forge.review import review
            state["ai"]=review([r for r in final if r["expression"] in state["finalists"]],run_id,should_cancel)
            save()
        ids={f["id"] for f in fields if f.get("id")}
        result=dict(run_id=run_id,region=region,delay=delay,universe=universe,instrument=instrument,mode=mode,
            holdout_years=holdout_years,test_period_configurations=sum(1 for r in state["rows"] if r.get("stage")=="holdout"),
            test_period_status=("not requested" if not holdout_years else "recorded" if any(r.get("stage")=="holdout" and r.get("test") for r in state["rows"]) else "requested; no returned test metrics — inspect failures or finalist eligibility"),
            dataset_ids=dataset_ids,seed=seed,generated=len(state["ledger"]),validated=len(valid),
            configuration_budget=cap,configurations_reserved=state["spent"],reused=state.get("reused",0),
            stage1_survivors=len(state["promoted"]),results=final,ledger=state["ledger"],sample=valid[:12],
             preflight=list(preflight.values()),
            ai=state.get("ai"),strategy_allocation=state["allocation"],
            diversity={"unique_fields":len({f for e in valid for f in generation._fields_in(e,ids)}),
                "unique_operators":len({o for e in valid for o in generation._operators_in(e)}),
                "context_pairs_used_total":len({(r.get("universe"),r.get("neutralization")) for r in state["rows"]})},
            limitations=["Settings tests are not independent temporal evidence.",
                "BRAIN test-period evidence must be inspected in Results; no OS or submission guarantee.",
                "Configuration budget counts reserved logical evaluations; network retries may make additional requests.",
                "Research selection across many candidates can overfit historical data."])
        state.update(status="done",result=result)
        save()
        progress(phase="complete",autopilot_stage="complete",total=len(final),done=len(final),message="AutoPilot complete; review evidence tiers and candidate ledger")
        return result
    except InterruptedError as exc:
        state.update(status="paused",message=str(exc));save()
        return {"cancelled":True,"run_id":run_id,"message":str(exc)}
    except Exception as exc:
        state.update(status="error",message=str(exc));save()
        raise


def campaign_proposals(fields: dict[str, str], *, use_rank: bool, use_mean: bool, reduce_vectors: bool,
                       seed: int | None = None) -> list[dict]:
    """Generate basic trial expressions without calling preview, run or the simulation client."""
    rows = []
    for field, kind in fields.items():
        if kind == "VECTOR" and not reduce_vectors:
            continue
        value = f"vec_avg({field})" if kind == "VECTOR" else field
        if use_rank:
            rows.append({"expression": f"rank({value})", "operator": "rank", "parameters": {}})
        if use_mean:
            rows.append({"expression": f"ts_mean({value},22)", "operator": "ts_mean", "parameters": {"window": 22}})
    if seed is not None:
        random.Random(seed).shuffle(rows)
    return rows
