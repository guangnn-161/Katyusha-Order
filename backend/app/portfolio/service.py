from __future__ import annotations

from collections import defaultdict
import hashlib
import json
import math
import random
import time
import uuid
from typing import Any

from sqlalchemy import desc, select

from app.analytics import service as analytics
from app.db import models as M
from app.db.base import SessionLocal
from app.experiment_core.dna import build_alpha_dna, euclidean_distance
from app.experiment_core.identity import stable_json
from app.experiment_core.planner import EVIDENCE_LADDER


def _loads(text: str, default):
    try:
        return json.loads(text or "")
    except Exception:
        return default


def _finite(v):
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except Exception:
        return None


def _latest_records(alpha_ids: list[str]) -> tuple[list[dict], list[str]]:
    ids = list(dict.fromkeys(str(x).strip() for x in alpha_ids if str(x).strip()))
    rows: list[dict] = []
    missing: list[str] = []
    with SessionLocal() as db:
        field_to_dataset = {x.field_id: x.dataset_id for x in db.query(M.FieldConcept).all()}
        evidence_by_candidate: dict[str, list[M.Evidence]] = defaultdict(list)
        for e in db.query(M.Evidence).all():
            evidence_by_candidate[e.subject_fingerprint].append(e)
        for aid in ids:
            sim = db.scalars(select(M.SimResult).where(M.SimResult.alpha_id == aid)
                             .order_by(desc(M.SimResult.created_at)).limit(1)).first()
            trial = db.scalars(select(M.Trial).where(M.Trial.alpha_id == aid, M.Trial.status == "done")
                               .order_by(desc(M.Trial.updated_at)).limit(1)).first()
            if sim is None:
                missing.append(aid)
                continue
            expression = str(sim.expression or "")
            try:
                dna, vector = build_alpha_dna(expression)
            except Exception:
                dna, vector = ({"family_fingerprint": "", "fields": [], "operators": []}, [])
            candidate_fp = trial.candidate_fingerprint if trial else ""
            ev = evidence_by_candidate.get(candidate_fp, []) if candidate_fp else []
            available = {x.kind for x in ev if x.status == "available"}
            unavailable = {x.kind for x in ev if x.status == "unavailable"}
            robustness_expected = set(EVIDENCE_LADDER)
            robustness_available = len(available & robustness_expected)
            robustness_unavailable = len(unavailable & robustness_expected)
            robustness_debt = len(robustness_expected - available - unavailable)
            robustness_applicable = max(0, len(robustness_expected - unavailable))
            regime_profile = {}
            for e in ev:
                if e.kind == "market_regime_analysis" and e.status == "available":
                    val=_loads(e.value_json,{})
                    for label, cell in (val.get("by_regime") or {}).items():
                        metric=_finite((cell or {}).get("pnl_implied_sharpe"))
                        if metric is None: metric=_finite((cell or {}).get("daily_mean_pnl"))
                        if metric is not None and int((cell or {}).get("observations") or 0)>=5: regime_profile[str(label)]=metric
                    break
            datasets = sorted({field_to_dataset.get(f, "") for f in (dna.get("fields") or []) if field_to_dataset.get(f, "")})
            rows.append({
                "alpha_id": aid,
                "sim_result_id": sim.id,
                "created_at": sim.created_at,
                "expression": expression,
                "region": sim.region,
                "delay": sim.delay,
                "universe": sim.universe,
                "neutralization": sim.neutralization,
                "sharpe": _finite(sim.sharpe),
                "fitness": _finite(sim.fitness),
                "turnover": _finite(sim.turnover),
                "returns": _finite(sim.returns),
                "margin": _finite(sim.margin),
                "drawdown": _finite(sim.drawdown),
                "self_corr": _finite(sim.self_corr),
                "prod_corr": _finite(sim.prod_corr),
                "powerpool_corr": _finite(sim.powerpool_corr),
                "passed_gate": bool(sim.passed_gate),
                "trial_fingerprint": trial.fingerprint if trial else "",
                "configuration_fingerprint": trial.configuration_fingerprint if trial else "",
                "candidate_fingerprint": candidate_fp,
                "provenance_complete": bool(trial and trial.configuration_fingerprint and trial.candidate_fingerprint),
                "datasets": datasets,
                "robustness_evidence_available": robustness_available,
                "robustness_evidence_unavailable": robustness_unavailable,
                "robustness_evidence_debt": robustness_debt,
                "robustness_evidence_fraction": robustness_available / robustness_applicable if robustness_applicable else None,
                "market_regime_profile": regime_profile,
                "dna": dna,
                "dna_vector": vector,
            })
    return rows, missing


def _pool_novelty(rows: list[dict]) -> dict[str, float]:
    out: dict[str, float] = {}
    for i, row in enumerate(rows):
        v = row.get("dna_vector") or []
        ds = [euclidean_distance(v, other.get("dna_vector") or []) for j, other in enumerate(rows) if j != i]
        out[row["alpha_id"]] = (sum(ds) / len(ds)) if ds else 0.0
    return out


def _dominates(a: dict, b: dict, dims: list[tuple[str, str]]) -> bool:
    better = False
    for name, direction in dims:
        av = a.get(name); bv = b.get(name)
        if av is None or bv is None:
            return False
        if direction == "max":
            if av < bv: return False
            better = better or av > bv
        else:
            if av > bv: return False
            better = better or av < bv
    return better


def _fronts(items: list[dict], dims: list[tuple[str, str]]) -> list[list[int]]:
    n = len(items)
    dominates = [set() for _ in range(n)]
    dominated_by = [0] * n
    first: list[int] = []
    for i in range(n):
        for j in range(n):
            if i == j: continue
            if _dominates(items[i], items[j], dims): dominates[i].add(j)
            elif _dominates(items[j], items[i], dims): dominated_by[i] += 1
        if dominated_by[i] == 0: first.append(i)
    fronts: list[list[int]] = []
    cur = first
    while cur:
        fronts.append(cur)
        nxt: list[int] = []
        for i in cur:
            for j in dominates[i]:
                dominated_by[j] -= 1
                if dominated_by[j] == 0: nxt.append(j)
        cur = nxt
    return fronts


def pareto(alpha_ids: list[str]) -> dict:
    rows, missing = _latest_records(alpha_ids)
    novelty = _pool_novelty(rows)
    for row in rows: row["structural_novelty"] = novelty.get(row["alpha_id"], 0.0)
    candidates = [
        ("fitness", "max"), ("sharpe", "max"), ("returns", "max"),
        ("turnover", "min"), ("drawdown", "min"), ("prod_corr", "min"),
        ("structural_novelty", "max"),
    ]
    dims = [(name, direction) for name, direction in candidates if rows and all(r.get(name) is not None for r in rows)]
    # Do not manufacture a frontier from one sparse metric.
    fronts = _fronts(rows, dims) if len(dims) >= 2 else []
    rank = {}
    for k, front in enumerate(fronts):
        for i in front: rank[i] = k
    clean=[]
    for i,r in enumerate(rows):
        clean.append({k:v for k,v in r.items() if k not in {"dna_vector"}} | {"pareto_rank":rank.get(i)})
    return {
        "alpha_ids": [r["alpha_id"] for r in rows], "missing": missing,
        "dimensions": [{"name":n,"direction":d} for n,d in dims],
        "frontier": [rows[i]["alpha_id"] for i in (fronts[0] if fronts else [])],
        "fronts": [[rows[i]["alpha_id"] for i in f] for f in fronts],
        "rows": clean,
        "note": "Pareto ranks use only dimensions measured for every included alpha. Missing evidence is never imputed. Structural novelty is descriptive structure, not predictive performance.",
    }


def _corr_map(corr: dict) -> dict[tuple[str,str], float]:
    ids = corr.get("alpha_ids") or []
    matrix = corr.get("matrix") or []
    out={}
    for i,a in enumerate(ids):
        for j,b in enumerate(ids):
            if i == j: continue
            try: v = matrix[i][j]
            except Exception: v = None
            if v is not None: out[(a,b)] = float(v)
    return out


def _weights(n: int, rng: random.Random) -> list[float]:
    xs=[max(1e-9,rng.expovariate(1.0)) for _ in range(n)]
    s=sum(xs) or 1.0
    return [x/s for x in xs]


def _genome_hash(members: list[str], weights: list[float]) -> str:
    payload={"members":sorted(zip(members,[round(float(x),8) for x in weights]))}
    return hashlib.sha256(stable_json(payload).encode()).hexdigest()


def _objectives(genome: dict, row_by: dict[str,dict], corr_map: dict[tuple[str,str],float]) -> dict:
    members=genome["members"]; weights=genome["weights"]
    vals=[row_by[a] for a in members]
    def wmean(name):
        pairs=[(weights[i], vals[i].get(name)) for i in range(len(vals)) if vals[i].get(name) is not None]
        den=sum(w for w,_ in pairs)
        return sum(w*float(v) for w,v in pairs)/den if den else None
    pair_corr=[]; weighted_corr=0.0; pair_weight=0.0
    dna_dist=[]
    for i,a in enumerate(members):
        for j in range(i+1,len(members)):
            b=members[j]
            c=corr_map.get((a,b))
            if c is not None:
                pair_corr.append(abs(c)); pw=weights[i]*weights[j]; weighted_corr += pw*abs(c); pair_weight += pw
            dna_dist.append(euclidean_distance(vals[i].get("dna_vector") or [], vals[j].get("dna_vector") or []))
    dataset_sets = [set(v.get("datasets") or []) for v in vals]
    union_datasets = set().union(*dataset_sets) if dataset_sets else set()
    dataset_pair_dist = []
    for i in range(len(dataset_sets)):
        for j in range(i + 1, len(dataset_sets)):
            a, b = dataset_sets[i], dataset_sets[j]
            if not a and not b:
                continue
            dataset_pair_dist.append(1.0 - (len(a & b) / max(1, len(a | b))))
    robustness_vals = [v.get("robustness_evidence_fraction") for v in vals]
    regime_pairs=[]
    for i in range(len(vals)):
        for j in range(i+1,len(vals)):
            a=vals[i].get("market_regime_profile") or {}; b=vals[j].get("market_regime_profile") or {}
            common=sorted(set(a)&set(b))
            if len(common)<3:continue
            av=[float(a[k]) for k in common];bv=[float(b[k]) for k in common]
            dot=sum(x*y for x,y in zip(av,bv));na=math.sqrt(sum(x*x for x in av));nb=math.sqrt(sum(y*y for y in bv))
            if not na or not nb:continue
            cosine=max(-1.0,min(1.0,dot/(na*nb)));regime_pairs.append((1.0-cosine)/2.0)
    return {
        "weighted_fitness": wmean("fitness"), "weighted_sharpe": wmean("sharpe"),
        "weighted_turnover": wmean("turnover"),
        "weighted_abs_correlation": weighted_corr/pair_weight if pair_weight else None,
        "mean_abs_correlation": sum(pair_corr)/len(pair_corr) if pair_corr else None,
        "structural_diversity": sum(dna_dist)/len(dna_dist) if dna_dist else 0.0,
        "dataset_diversity": (sum(dataset_pair_dist)/len(dataset_pair_dist)) if dataset_pair_dist else (1.0 if len(union_datasets)>1 else 0.0),
        "market_regime_complementarity": (sum(regime_pairs)/len(regime_pairs)) if regime_pairs else None,
        "unique_datasets": len(union_datasets),
        "robustness_evidence_fraction": (sum(float(x) * weights[i] for i, x in enumerate(robustness_vals) if x is not None) /
                                         sum(weights[i] for i, x in enumerate(robustness_vals) if x is not None)) if any(x is not None for x in robustness_vals) else None,
        "robustness_evidence_debt": sum(int(v.get("robustness_evidence_debt") or 0) for v in vals),
        "gate_pass_fraction": sum(weights[i] for i,v in enumerate(vals) if v.get("passed_gate")),
        "provenance_complete": all(v.get("provenance_complete") for v in vals),
        "members": len(members),
    }


def _genome_dims(genomes: list[dict]) -> list[tuple[str,str]]:
    desired=[("weighted_fitness","max"),("weighted_sharpe","max"),("weighted_abs_correlation","min"),
             ("structural_diversity","max"),("dataset_diversity","max"),("market_regime_complementarity","max"),("robustness_evidence_fraction","max"),
             ("gate_pass_fraction","max")]
    return [(n,d) for n,d in desired if genomes and all(g["objectives"].get(n) is not None for g in genomes)]


def _crowding(front: list[int], genomes: list[dict], dims: list[tuple[str,str]]) -> dict[int,float]:
    if not front: return {}
    dist={i:0.0 for i in front}
    if len(front)<=2: return {i:1e9 for i in front}
    for name,_direction in dims:
        ordered=sorted(front,key=lambda i:genomes[i]["objectives"].get(name,0.0))
        lo=genomes[ordered[0]]["objectives"].get(name); hi=genomes[ordered[-1]]["objectives"].get(name)
        if lo is None or hi is None or hi==lo: continue
        dist[ordered[0]]=dist[ordered[-1]]=1e9
        for k in range(1,len(ordered)-1):
            prev=genomes[ordered[k-1]]["objectives"][name]; nxt=genomes[ordered[k+1]]["objectives"][name]
            if dist[ordered[k]]<1e8: dist[ordered[k]] += abs(float(nxt)-float(prev))/abs(float(hi)-float(lo))
    return dist


def _rank_genomes(genomes: list[dict]) -> list[dict]:
    feasible=[i for i,g in enumerate(genomes) if g.get("feasible",True)]
    infeasible=[i for i,g in enumerate(genomes) if not g.get("feasible",True)]
    dims=_genome_dims([genomes[i] for i in feasible]) if feasible else _genome_dims(genomes)
    local_proxy=[genomes[i]["objectives"] for i in feasible]
    local_fronts=_fronts(local_proxy,dims) if feasible and len(dims)>=2 else ([list(range(len(feasible)))] if feasible else [])
    fronts=[[feasible[j] for j in front] for front in local_fronts]
    if infeasible: fronts.append(infeasible)
    ranked=[]
    for rank,front in enumerate(fronts):
        crowd=_crowding(front,genomes,dims)
        for i in front:
            genomes[i]["pareto_rank"]=rank;genomes[i]["crowding_distance"]=crowd.get(i,0.0);ranked.append(genomes[i])
    ranked.sort(key=lambda g:(g.get("pareto_rank",999),-min(g.get("crowding_distance",0.0),1e9)))
    return ranked


def evolve_sets(rows: list[dict], corr: dict, *, max_members: int=5, population: int=40, generations: int=12, seed: int=17,
                min_robustness_evidence: float=0.0, min_unique_datasets: int=0) -> dict:
    min_robustness_evidence=max(0.0,min(1.0,float(min_robustness_evidence)))
    min_unique_datasets=max(0,int(min_unique_datasets))
    eligible=[r for r in rows if r.get("provenance_complete") and
              (min_robustness_evidence <= 0 or (r.get("robustness_evidence_fraction") is not None and
               float(r.get("robustness_evidence_fraction") or 0.0)>=min_robustness_evidence))]
    if len(eligible)<2: raise RuntimeError("Portfolio Evolution requires at least two alphas with normalized trial/configuration provenance.")
    row_by={r["alpha_id"]:r for r in eligible}; ids=list(row_by); corr_map=_corr_map(corr)
    max_members=max(2,min(int(max_members),min(10,len(ids)))); population=max(8,min(int(population),200)); generations=max(1,min(int(generations),100))
    rng=random.Random(int(seed))
    pop=[]
    seen=set()
    archive={}
    def make(members,weights,parent="",operation="seed",generation=0):
        pairs=sorted(zip(members,weights),key=lambda x:x[0]);members=[a for a,_ in pairs];weights=[float(w) for _,w in pairs];s=sum(weights) or 1.0;weights=[w/s for w in weights]
        h=_genome_hash(members,weights)
        g={"genome_hash":h,"members":members,"weights":weights,"parent_genome_hash":parent,"operation":operation,"generation":int(generation)}
        g["objectives"]=_objectives(g,row_by,corr_map)
        g["constraints"]={"min_robustness_evidence":min_robustness_evidence,"min_unique_datasets":min_unique_datasets,
                          "robustness_ok":min_robustness_evidence<=0 or (g["objectives"].get("robustness_evidence_fraction") is not None and float(g["objectives"].get("robustness_evidence_fraction") or 0.0)>=min_robustness_evidence),
                          "dataset_ok":min_unique_datasets<=0 or int(g["objectives"].get("unique_datasets") or 0)>=min_unique_datasets}
        g["feasible"]=bool(g["constraints"]["robustness_ok"] and g["constraints"]["dataset_ok"])
        archive[h]=g;return g
    # deterministic coverage seeds + random weighted sets
    for size in range(2,max_members+1):
        if len(pop)>=population:break
        members=ids[:size];g=make(members,[1/size]*size,generation=0)
        if g["genome_hash"] not in seen: seen.add(g["genome_hash"]);pop.append(g)
    while len(pop)<population:
        size=rng.randint(2,max_members); members=rng.sample(ids,size);g=make(members,_weights(size,rng),generation=0)
        if g["genome_hash"] not in seen: seen.add(g["genome_hash"]);pop.append(g)
    history=[]
    for generation in range(generations):
        ranked=_rank_genomes(pop)
        survivors=ranked[:max(4,population//2)]
        history.append({"generation":generation,"front0":sum(1 for g in ranked if g.get("pareto_rank")==0),"population":len(ranked)})
        nxt=[dict(g) for g in survivors]
        attempts=0
        while len(nxt)<population and attempts<population*50:
            attempts+=1; parent=rng.choice(survivors);members=list(parent["members"]);weights=list(parent["weights"]);op="weight_mutation"
            roll=rng.random()
            if roll<.34 and len(members)<max_members:
                choices=[x for x in ids if x not in members]
                if choices: members.append(rng.choice(choices));weights.append(max(.02,rng.random()));op="add_member"
            elif roll<.68 and len(members)>2:
                k=rng.randrange(len(members));members.pop(k);weights.pop(k);op="remove_member"
            else:
                k=rng.randrange(len(weights));weights[k]*=rng.uniform(.5,1.5);op="weight_mutation"
            g=make(members,weights,parent["genome_hash"],op,generation+1)
            if g["genome_hash"] not in seen:seen.add(g["genome_hash"]);nxt.append(g)
        while len(nxt)<population:
            members=rng.sample(ids,rng.randint(2,max_members));g=make(members,_weights(len(members),rng),operation="reseed",generation=generation+1)
            if g["genome_hash"] not in {x["genome_hash"] for x in nxt}: nxt.append(g)
        pop=nxt
    ranked=_rank_genomes(pop)
    return {"dimensions":[{"name":n,"direction":d} for n,d in _genome_dims([g for g in ranked if g.get("feasible",True)] or ranked)],"frontier":[g for g in ranked if g.get("pareto_rank")==0 and g.get("feasible",True)],
            "population":ranked[:min(100,len(ranked))],"archive":list(archive.values()),"history":history,
            "note":"Objectives are a measured selection vector, not a synthetic portfolio Sharpe. Correlation uses aligned BRAIN alpha PnL; dataset diversity is catalog-grounded; robustness is evidence-completeness; market-regime complementarity is included only when independently benchmarked regime evidence exists for the members."}


def _persist_run(kind: str, *, alpha_ids: list[str], corr: dict, result: dict, settings: dict) -> str:
    public_id=f"port_{uuid.uuid4().hex[:16]}";now=time.time()
    with SessionLocal() as db:
        db.add(M.PortfolioRun(public_id=public_id,kind=kind,status="done",settings_json=stable_json(settings),
                              source_alpha_ids_json=stable_json(alpha_ids),correlation_json=stable_json(corr),
                              result_json=stable_json(result),created_at=now,updated_at=now))
        db.commit()
        run=db.query(M.PortfolioRun).filter_by(public_id=public_id).one()
        for g in result.get("archive", result.get("population",[])):
            db.add(M.PortfolioGenome(run_id=run.id,generation=int(g.get("generation",max(0,len(result.get("history",[]))-1))),genome_hash=g["genome_hash"],
                                     parent_genome_hash=g.get("parent_genome_hash", ""),operation=g.get("operation", ""),
                                     members_json=stable_json(g["members"]),weights_json=stable_json(g["weights"]),
                                     objectives_json=stable_json(g.get("objectives",{})),pareto_rank=int(g.get("pareto_rank",999)),
                                     survived=bool(g.get("pareto_rank")==0),created_at=now))
        db.commit()
    return public_id


def _select_frontier_champion(front: list[dict]) -> dict | None:
    if not front: return None
    def key(g):
        o=g["objectives"]
        return (o.get("weighted_abs_correlation") if o.get("weighted_abs_correlation") is not None else 999,
                -(o.get("robustness_evidence_fraction") if o.get("robustness_evidence_fraction") is not None else -999),
                -(o.get("dataset_diversity") if o.get("dataset_diversity") is not None else -999),
                -(o.get("market_regime_complementarity") if o.get("market_regime_complementarity") is not None else -999),
                -(o.get("weighted_fitness") if o.get("weighted_fitness") is not None else -999),
                -(o.get("weighted_sharpe") if o.get("weighted_sharpe") is not None else -999),
                g["genome_hash"])
    return min(front,key=key)


def backtest(alpha_ids: list[str], weights: list[float], *, years: int=4, progress=None) -> dict:
    rows, missing = _latest_records(alpha_ids)
    if missing:
        raise RuntimeError("Missing stored simulation evidence for: " + ", ".join(missing))
    if any(not r.get("provenance_complete") for r in rows):
        bad=[r["alpha_id"] for r in rows if not r.get("provenance_complete")]
        raise RuntimeError("Portfolio backtest requires normalized trial/configuration provenance: "+", ".join(bad))
    out=analytics.portfolio_backtest([r["alpha_id"] for r in rows],weights,years=years,progress=progress)
    out["provenance"]=[{"alpha_id":r["alpha_id"],"trial_fingerprint":r["trial_fingerprint"],
                       "configuration_fingerprint":r["configuration_fingerprint"],"candidate_fingerprint":r["candidate_fingerprint"]} for r in rows]
    return out


def build(alpha_ids: list[str], *, threshold: float=.7, years: int=4, max_members: int=5, progress=None,
          min_robustness_evidence: float=0.0, min_unique_datasets: int=0) -> dict:
    rows, missing=_latest_records(alpha_ids)
    provenance_missing=[r["alpha_id"] for r in rows if not r.get("provenance_complete")]
    eligible=[r for r in rows if r.get("provenance_complete")]
    if len(eligible)<2:
        raise RuntimeError("Automatic portfolio building requires at least two alphas with reproducible normalized trial/configuration references.")
    ids=[r["alpha_id"] for r in eligible]
    corr=analytics.correlation(ids,threshold,years,progress=progress)
    evo=evolve_sets(eligible,corr,max_members=max_members,population=min(48,max(16,len(ids)*4)),generations=8,seed=17,
                    min_robustness_evidence=min_robustness_evidence,min_unique_datasets=min_unique_datasets)
    front=evo.get("frontier") or []
    selected=_select_frontier_champion(front)
    measured_backtest=None
    if selected:
        if progress: progress(message="Combined portfolio PnL backtest",done=0,total=1)
        measured_backtest=analytics.portfolio_backtest(selected["members"],selected["weights"],years=years,progress=progress)
    result={"selected":selected,"combined_pnl_backtest":measured_backtest,"frontier":front,"dimensions":evo["dimensions"],"eligible":ids,"missing":missing,
            "excluded_missing_provenance":provenance_missing,"correlation_days":corr.get("days"),"threshold":threshold,
            "constraints":{"min_robustness_evidence":min_robustness_evidence,"min_unique_datasets":min_unique_datasets},
            "note":"Selected deterministically from the feasible Pareto frontier using measured correlation, robustness evidence completeness, dataset diversity, independent market-regime complementarity when available, Fitness and Sharpe. combined_pnl_backtest is measured from aligned weighted BRAIN PnL, not averaged individual Sharpe."}
    settings={"threshold":threshold,"years":years,"max_members":max_members,"min_robustness_evidence":min_robustness_evidence,"min_unique_datasets":min_unique_datasets}
    result["run_id"]=_persist_run("builder",alpha_ids=ids,corr=corr,result={**result,"archive":evo.get("archive",[]),"population":evo.get("population",[]),"history":evo.get("history",[])},settings=settings)
    return result


def evolve(alpha_ids: list[str], *, threshold: float=.7, years: int=4, max_members: int=5, population: int=40, generations: int=12, seed: int=17, progress=None,
           min_robustness_evidence: float=0.0, min_unique_datasets: int=0) -> dict:
    rows,missing=_latest_records(alpha_ids);eligible=[r for r in rows if r.get("provenance_complete")]
    ids=[r["alpha_id"] for r in eligible]
    if len(ids)<2: raise RuntimeError("Portfolio Evolution requires at least two alphas with normalized trial/configuration provenance.")
    corr=analytics.correlation(ids,threshold,years,progress=progress)
    result=evolve_sets(eligible,corr,max_members=max_members,population=population,generations=generations,seed=seed,
                       min_robustness_evidence=min_robustness_evidence,min_unique_datasets=min_unique_datasets)
    selected=_select_frontier_champion(result.get("frontier") or [])
    result["selected"]=selected
    result["combined_pnl_backtest"]=analytics.portfolio_backtest(selected["members"],selected["weights"],years=years,progress=progress) if selected else None
    result.update({"eligible":ids,"missing":missing,"excluded_missing_provenance":[r["alpha_id"] for r in rows if not r.get("provenance_complete")],
                   "correlation_days":corr.get("days"),"constraints":{"min_robustness_evidence":min_robustness_evidence,"min_unique_datasets":min_unique_datasets}})
    settings={"threshold":threshold,"years":years,"max_members":max_members,"population":population,"generations":generations,"seed":seed,
              "min_robustness_evidence":min_robustness_evidence,"min_unique_datasets":min_unique_datasets}
    result["run_id"]=_persist_run("evolution",alpha_ids=ids,corr=corr,result=result,settings=settings)
    return result


def meta_expression(expressions: list[str], mode: str="rank_blend") -> str:
    exprs=[str(x).strip() for x in expressions if str(x).strip()]
    if len(exprs)<2: raise ValueError("Meta-alpha requires at least two source expressions.")
    if mode=="rank_spread":
        if len(exprs)!=2: raise ValueError("rank_spread requires exactly two source alphas.")
        return f"subtract(rank({exprs[0]}), rank({exprs[1]}))"
    acc=f"add(rank({exprs[0]}), rank({exprs[1]}))"
    for expr in exprs[2:]: acc=f"add({acc}, rank({expr}))"
    return f"divide({acc}, {len(exprs)})"


def create_meta_alpha(alpha_ids: list[str], mode: str="rank_blend") -> dict:
    rows,missing=_latest_records(alpha_ids)
    if missing: raise RuntimeError(f"Missing stored simulation evidence for: {', '.join(missing)}")
    if any(not r.get("provenance_complete") for r in rows):
        bad=[r["alpha_id"] for r in rows if not r.get("provenance_complete")]
        raise RuntimeError("Meta-alpha source dependencies require normalized trial/configuration provenance: "+", ".join(bad))
    expression=meta_expression([r["expression"] for r in rows],mode)
    dna,_=build_alpha_dna(expression)  # parse/type-structure sanity; actual BRAIN validation still happens before simulation
    public_id=f"meta_{uuid.uuid4().hex[:16]}";now=time.time()
    deps=[{"alpha_id":r["alpha_id"],"trial_fingerprint":r["trial_fingerprint"],"configuration_fingerprint":r["configuration_fingerprint"],
           "candidate_fingerprint":r["candidate_fingerprint"],"expression":r["expression"]} for r in rows]
    with SessionLocal() as db:
        db.add(M.MetaAlphaProposal(public_id=public_id,mode=mode,status="proposal",expression=expression,
                                   source_alpha_ids_json=stable_json([r["alpha_id"] for r in rows]),dependencies_json=stable_json(deps),
                                   type_contract_json=stable_json({"output":"SCALAR","dna_family":dna.get("family_fingerprint"),"validation":"structural_parse_only"}),
                                   created_at=now,updated_at=now));db.commit()
    return {"id":public_id,"mode":mode,"status":"proposal","expression":expression,"dependencies":deps,
            "type_contract":{"output":"SCALAR","dna_family":dna.get("family_fingerprint"),"validation":"structural_parse_only"},
            "note":"This is an explicit expression proposal. It has not been simulated or claimed to improve performance; source dependencies are immutable and auditable."}


def list_runs(limit: int=50) -> list[dict]:
    with SessionLocal() as db:
        rows=db.scalars(select(M.PortfolioRun).order_by(desc(M.PortfolioRun.created_at)).limit(max(1,min(500,int(limit))))).all()
    return [{"id":r.public_id,"kind":r.kind,"status":r.status,"created_at":r.created_at,"settings":_loads(r.settings_json,{}),
             "source_alpha_ids":_loads(r.source_alpha_ids_json,[]),"result":_loads(r.result_json,{})} for r in rows]
