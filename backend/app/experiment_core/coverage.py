from __future__ import annotations

import json
import math
from collections import Counter, defaultdict

from app.db import models as M
from app.db.base import SessionLocal
from .dna import DNA_VERSION, build_alpha_dna
from .diversity import cluster_dna
from .repository import _loads


def _config_payloads(db) -> dict[str, dict]:
    return {row.fingerprint: _loads(row.payload_json, {}) for row in db.query(M.Configuration).all()}


def _dna_maps(db) -> tuple[dict[str, dict], dict[str, list[float]]]:
    payloads: dict[str, dict] = {}
    vectors: dict[str, list[float]] = {}
    for row in db.query(M.CandidateFeature).filter_by(version=DNA_VERSION).all():
        payloads[row.candidate_fingerprint] = _loads(row.payload_json, {})
        vectors[row.candidate_fingerprint] = _loads(row.vector_json, [])
    candidates = {x.fingerprint: x for x in db.query(M.Candidate).all()}
    for fp, candidate in candidates.items():
        if fp in payloads and vectors.get(fp):
            continue
        try:
            payload, vector = build_alpha_dna(candidate.expression, grammar=candidate.grammar)
            payloads[fp] = payload; vectors[fp] = vector
        except Exception:
            pass
    return payloads, vectors


def _trial_matches(cfg: dict, region: str, delay: int | None) -> bool:
    if region and str(cfg.get("region") or "").upper() != region.upper():
        return False
    if delay is not None and cfg.get("delay") is not None and int(cfg.get("delay")) != int(delay):
        return False
    return True


def search_space_coverage(*, region: str = "", delay: int | None = None, limit_cells: int = 100) -> dict:
    """Measured search-space coverage from normalized trials only.

    Coverage is descriptive, not a claim that untested fields/operators are bad.  Dataset mapping is
    grounded in the catalog field-concept table when available.  Candidate proposals without a trial
    are intentionally excluded from measured coverage counts.
    """
    with SessionLocal() as db:
        cfg_map = _config_payloads(db)
        dna_map, _ = _dna_maps(db)
        trials = db.query(M.Trial).all()
        candidates = {x.fingerprint: x for x in db.query(M.Candidate).all()}
        field_concepts = {x.field_id: x for x in db.query(M.FieldConcept).all()}
        field_rows = db.query(M.Field).all()
        avail_rows = db.query(M.FieldAvailability).filter_by(available=True).all()

    eligible = []
    for trial in trials:
        cfg = cfg_map.get(trial.configuration_fingerprint, {})
        if not _trial_matches(cfg, region, delay):
            continue
        eligible.append((trial, cfg))

    region_counts = Counter(); dataset_counts = Counter(); field_counts = Counter(); operator_counts = Counter()
    operator_family_counts = Counter(); family_counts = Counter(); universe_counts = Counter(); neutralization_counts = Counter()
    cell_counts = Counter(); measured_candidates: set[str] = set(); completed = 0
    for trial, cfg in eligible:
        dna = dna_map.get(trial.candidate_fingerprint, {})
        if not dna:
            continue
        measured_candidates.add(trial.candidate_fingerprint)
        completed += int(trial.status == "done")
        reg = str(cfg.get("region") or "unknown")
        uni = str(cfg.get("universe") or "unknown")
        neut = str(cfg.get("neutralization") or "unknown")
        region_counts[reg] += 1; universe_counts[uni] += 1; neutralization_counts[neut] += 1
        family = str(dna.get("family_fingerprint") or "unknown")
        family_counts[family] += 1
        fields = list(dict.fromkeys(dna.get("fields") or []))
        datasets = []
        for field in fields:
            field_counts[field] += 1
            ds = getattr(field_concepts.get(field), "dataset_id", "") or "unknown"
            datasets.append(ds); dataset_counts[ds] += 1
        op_families = list((dna.get("operator_families") or {}).keys()) or ["unknown"]
        for op in set(dna.get("operators") or []): operator_counts[op] += 1
        for opf in op_families: operator_family_counts[opf] += 1
        for ds in (set(datasets) or {"unknown"}):
            for opf in set(op_families):
                cell_counts[(reg, ds, opf, family, uni, neut)] += 1

    available_fields: set[str] = set()
    if region:
        for row in avail_rows:
            if str(row.region).upper() == region.upper() and (delay is None or int(row.delay) == int(delay)):
                available_fields.add(row.field_id)
        if not available_fields:
            for row in field_rows:
                if str(row.region).upper() == region.upper() and (delay is None or int(row.delay) == int(delay)):
                    available_fields.add(row.field_id)
    researched_fields = set(field_counts)
    underexplored = []
    for fid in sorted(available_fields, key=lambda x: (field_counts.get(x, 0), x))[:200]:
        concept = field_concepts.get(fid)
        underexplored.append({"field": fid, "dataset": getattr(concept, "dataset_id", "") or "",
                              "trial_presence": int(field_counts.get(fid, 0))})

    top_cells = []
    for (reg, ds, opf, family, uni, neut), count in cell_counts.most_common(max(1, min(int(limit_cells), 1000))):
        top_cells.append({"region": reg, "dataset": ds, "operator_family": opf,
                          "family_fingerprint": family, "universe": uni, "neutralization": neut,
                          "trials": count})
    family_concentration = (max(family_counts.values()) / sum(family_counts.values())) if family_counts else 0.0
    available_count = len(available_fields)
    field_coverage_rate = (len(researched_fields & available_fields) / available_count) if available_count else None
    return {
        "scope": {"region": region or "all", "delay": delay, "measured_only": True},
        "trial_count": len(eligible), "completed_trials": completed,
        "measured_candidate_count": len(measured_candidates), "unique_families": len(family_counts),
        "family_concentration": family_concentration,
        "dimensions": {
            "regions": dict(region_counts.most_common()), "datasets": dict(dataset_counts.most_common(100)),
            "fields": dict(field_counts.most_common(200)), "operators": dict(operator_counts.most_common(200)),
            "operator_families": dict(operator_family_counts.most_common()),
            "universes": dict(universe_counts.most_common()), "neutralizations": dict(neutralization_counts.most_common()),
        },
        "catalog_field_coverage": {
            "available_fields": available_count, "researched_fields": len(researched_fields & available_fields),
            "coverage_rate": field_coverage_rate,
            "coverage_debt": (1.0 - field_coverage_rate) if field_coverage_rate is not None else None,
            "underexplored_fields": underexplored,
        },
        "top_cells": top_cells,
        "notes": [
            "Coverage counts only normalized measured trials; generated-but-unsimulated proposals are excluded.",
            "A low-coverage cell means underexplored, not low quality.",
        ],
    }


def history_clusters(*, region: str = "", delay: int | None = None, limit: int = 300, k: int = 0) -> dict:
    with SessionLocal() as db:
        cfg_map = _config_payloads(db)
        dna_map, vec_map = _dna_maps(db)
        candidates = {x.fingerprint: x for x in db.query(M.Candidate).all()}
        trials = db.query(M.Trial).order_by(M.Trial.updated_at.desc()).all()
    seen: set[str] = set(); fitness: dict[str, list[float]] = defaultdict(list); eligible_fps: list[str] = []
    for trial in trials:
        cfg = cfg_map.get(trial.configuration_fingerprint, {})
        if not _trial_matches(cfg, region, delay): continue
        fp = trial.candidate_fingerprint
        result = _loads(trial.result_json, {})
        if result.get("fitness") is not None:
            try: fitness[fp].append(float(result["fitness"]))
            except Exception: pass
        if fp not in seen and fp in candidates and fp in dna_map and vec_map.get(fp):
            seen.add(fp); eligible_fps.append(fp)
        if len(eligible_fps) >= max(1, min(int(limit), 1000)): break
    items = []
    for fp in eligible_fps:
        dna = dna_map[fp]; vals = fitness.get(fp, [])
        items.append({"candidate_fingerprint": fp, "expression": candidates[fp].expression,
                      "family_fingerprint": dna.get("family_fingerprint", ""),
                      "fields": dna.get("fields", []), "operators": dna.get("operators", []),
                      "mean_fitness": (sum(vals) / len(vals)) if vals else None, "vector": vec_map[fp]})
    out = cluster_dna(items, k=k)
    out["scope"] = {"region": region or "all", "delay": delay, "measured_only": True}
    for cluster in out.get("clusters", []):
        fields = Counter(f for row in cluster["members"] for f in row.get("fields", []))
        operators = Counter(op for row in cluster["members"] for op in row.get("operators", []))
        fits = [float(row["mean_fitness"]) for row in cluster["members"] if row.get("mean_fitness") is not None]
        cluster["top_fields"] = dict(fields.most_common(10)); cluster["top_operators"] = dict(operators.most_common(10))
        cluster["mean_fitness"] = (sum(fits) / len(fits)) if fits else None
    return out


def pnl_correlation_clusters(*, alpha_ids: list[str], years: int = 4, k: int = 0,
                             structural_weight: float = 0.25, correlation_mode: str = "signed",
                             progress=None) -> dict:
    """Cluster measured alphas using aligned BRAIN PnL correlation plus Alpha-DNA distance.

    This is an explicit evidence-acquisition operation: PnL is fetched through Analytics only when
    the caller starts the job. Missing PnL is excluded rather than imputed. ``signed`` correlation
    treats anti-correlated alphas as dissimilar/complementary; ``absolute`` groups both +/- high
    correlation as similar. Structural DNA is blended as a bounded secondary distance.
    """
    from app.analytics import service as analytics
    from .dna import euclidean_distance

    ids = list(dict.fromkeys(str(x).strip() for x in alpha_ids if str(x).strip()))
    if len(ids) < 2:
        raise ValueError("PnL/correlation clustering requires at least two alpha IDs.")
    structural_weight = max(0.0, min(1.0, float(structural_weight)))
    correlation_mode = str(correlation_mode or "signed").lower()
    if correlation_mode not in {"signed", "absolute"}:
        raise ValueError("correlation_mode must be signed or absolute")
    corr = analytics.correlation(ids, threshold=1.01, years=years, progress=progress)
    corr_ids = [str(x) for x in corr.get("alpha_ids") or []]
    matrix = corr.get("matrix") or []
    if len(corr_ids) < 2:
        raise ValueError("At least two alphas need aligned PnL for clustering.")
    with SessionLocal() as db:
        sim_by = {}
        for aid in corr_ids:
            row = db.query(M.SimResult).filter_by(alpha_id=aid).order_by(M.SimResult.created_at.desc()).first()
            if row: sim_by[aid] = row
    rows = []
    for aid in corr_ids:
        sim = sim_by.get(aid)
        if not sim: continue
        try: dna, vec = build_alpha_dna(sim.expression or "")
        except Exception: dna, vec = ({"family_fingerprint":"","fields":[],"operators":[]}, [])
        rows.append({"alpha_id":aid,"expression":sim.expression,"fitness":sim.fitness,"sharpe":sim.sharpe,
                     "passed_gate":bool(sim.passed_gate),"region":sim.region,"delay":sim.delay,
                     "family_fingerprint":dna.get("family_fingerprint", ""),"fields":dna.get("fields",[]),
                     "operators":dna.get("operators",[]),"vector":vec})
    eligible = [x["alpha_id"] for x in rows]
    index = {aid:i for i,aid in enumerate(corr_ids)}
    row_by = {x["alpha_id"]:x for x in rows}
    if len(eligible) < 2:
        raise ValueError("Stored result metadata is missing for the correlated alphas.")

    def cval(a: str, b: str):
        try: return matrix[index[a]][index[b]]
        except Exception: return None
    def distance(a: str, b: str) -> float:
        v = cval(a,b)
        if v is None:
            corr_d = 1.0
        else:
            fv = max(-1.0, min(1.0, float(v)))
            corr_d = (1.0 - abs(fv)) if correlation_mode == "absolute" else (1.0 - fv) / 2.0
        da = row_by[a].get("vector") or []; db = row_by[b].get("vector") or []
        raw = euclidean_distance(da, db) if da and db else 0.0
        dna_d = raw / (1.0 + raw) if raw > 0 else 0.0
        return (1.0 - structural_weight) * corr_d + structural_weight * dna_d

    n=len(eligible); target_k = int(k) if int(k or 0)>0 else max(2, min(12, round(math.sqrt(n))))
    target_k=max(1,min(target_k,n))
    avg={a:sum(distance(a,b) for b in eligible if b!=a)/max(1,n-1) for a in eligible}
    first=sorted(eligible,key=lambda a:(-avg[a],a))[0]; medoids=[first]
    while len(medoids)<target_k:
        choices=[a for a in eligible if a not in medoids]
        nxt=sorted(choices,key=lambda a:(-min(distance(a,m) for m in medoids),a))[0]
        medoids.append(nxt)
    assigned={m:[] for m in medoids}
    for aid in eligible:
        m=min(medoids,key=lambda x:(distance(aid,x),x));assigned[m].append(aid)
    clusters=[]
    for ordinal,m in enumerate(medoids):
        members=sorted(assigned[m]); pair_vals=[]
        for i,a in enumerate(members):
            for b in members[i+1:]:
                v=cval(a,b)
                if v is not None: pair_vals.append(float(v))
        clusters.append({"cluster":ordinal,"medoid_alpha_id":m,"size":len(members),
                         "members":[row_by[x] for x in members],
                         "mean_within_correlation":(sum(pair_vals)/len(pair_vals)) if pair_vals else None,
                         "mean_abs_within_correlation":(sum(abs(x) for x in pair_vals)/len(pair_vals)) if pair_vals else None})
    clusters.sort(key=lambda x:(-x["size"],x["medoid_alpha_id"]))
    return {"count":len(eligible),"cluster_count":len(clusters),"clusters":clusters,
            "method":"pnl-correlation-alpha-dna-kmedoids-v1","correlation_mode":correlation_mode,
            "structural_weight":structural_weight,"years":int(years),"days":corr.get("days"),
            "missing":corr.get("missing",[]),
            "notes":["Clusters use explicitly fetched aligned BRAIN PnL correlation plus bounded Alpha-DNA distance.",
                     "Missing PnL is excluded, never imputed. Clustering is descriptive and not a performance ranking."]}
