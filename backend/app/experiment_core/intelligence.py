from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from statistics import mean

from app.catalog import service as catalog
from app.db import models as M
from app.db.base import SessionLocal
from .dna import DNA_VERSION, build_alpha_dna


def _loads(value, fallback):
    try:
        return json.loads(value or "")
    except Exception:
        return fallback


def _explicit_gate(result: dict):
    value = result.get("passed_gate")
    if isinstance(value, bool):
        return value
    gate = result.get("gate")
    if isinstance(gate, dict) and isinstance(gate.get("passed"), bool):
        return gate["passed"]
    return None


def _metric(values):
    clean = []
    for value in values:
        try:
            x = float(value)
            if math.isfinite(x):
                clean.append(x)
        except Exception:
            pass
    if not clean:
        return {"count": 0, "mean": None, "min": None, "max": None}
    return {"count": len(clean), "mean": mean(clean), "min": min(clean), "max": max(clean)}


def _cfg_matches(cfg: dict, *, instrument: str = "", region: str = "", delay: int | None = None,
                 universe: str = "") -> bool:
    if instrument and str(cfg.get("instrument") or "EQUITY").upper() != instrument.upper():
        return False
    if region and str(cfg.get("region") or "").upper() != region.upper():
        return False
    if delay is not None and cfg.get("delay") is not None and int(cfg.get("delay")) != int(delay):
        return False
    if universe and str(cfg.get("universe") or "") != universe:
        return False
    return True


def _dna_maps(db):
    payloads = {r.candidate_fingerprint: _loads(r.payload_json, {})
                for r in db.query(M.CandidateFeature).filter_by(version=DNA_VERSION).all()}
    candidates = {r.fingerprint: r for r in db.query(M.Candidate).all()}
    for fp, candidate in candidates.items():
        if fp in payloads:
            continue
        try:
            payloads[fp] = build_alpha_dna(candidate.expression, grammar=candidate.grammar)[0]
        except Exception:
            pass
    return payloads, candidates


def _config_map(db):
    return {r.fingerprint: _loads(r.payload_json, {}) for r in db.query(M.Configuration).all()}


def _account_region_options(instrument: str, region: str):
    delays, universes, neutralizations = set(), set(), set()
    try:
        rows = catalog.account_options()
    except Exception:
        rows = []
    for row in rows:
        if str(row.get("instrument") or "EQUITY").upper() != instrument.upper():
            continue
        if str(row.get("region") or "").upper() != region.upper():
            continue
        try:
            delays.add(int(row.get("delay")))
        except Exception:
            pass
        universes.update(str(x) for x in (row.get("universes") or []) if str(x))
        neutralizations.update(str(x) for x in (row.get("neutralizations") or []) if str(x))
    return delays, universes, neutralizations


def region_profile(*, region: str, instrument: str = "EQUITY", delay: int | None = None,
                   universe: str = "", top_n: int = 20) -> dict:
    """Evidence-backed market profile from local catalog + normalized measured trials.

    The profile never promotes historical performance into a market rule.  Account options describe
    validity; catalog rows describe availability; normalized trials describe only measured local evidence.
    """
    region = str(region or "").upper()
    if not region:
        raise ValueError("region is required")
    limit = max(1, min(int(top_n), 100))
    with SessionLocal() as db:
        dataset_concepts = {r.dataset_id: r for r in db.query(M.DatasetConcept).all()}
        field_concepts = {r.field_id: r for r in db.query(M.FieldConcept).all()}
        ds_avail = [r for r in db.query(M.DatasetAvailability).filter_by(instrument=instrument, region=region, available=True).all()
                    if (delay is None or int(r.delay) == int(delay)) and (not universe or r.universe == universe)]
        field_avail = [r for r in db.query(M.FieldAvailability).filter_by(instrument=instrument, region=region, available=True).all()
                       if (delay is None or int(r.delay) == int(delay)) and (not universe or r.universe == universe)]
        configs = _config_map(db); dna_map, candidates = _dna_maps(db)
        trials = db.query(M.Trial).all()

    opt_delays, opt_universes, opt_neuts = _account_region_options(instrument, region)
    cat_delays = {int(x.delay) for x in ds_avail} | {int(x.delay) for x in field_avail}
    cat_universes = {str(x.universe) for x in ds_avail} | {str(x.universe) for x in field_avail}

    datasets = {x.dataset_id for x in ds_avail}
    fields = {x.field_id for x in field_avail}
    categories = Counter(); types = Counter(); natures = Counter(); ds_coverages = []; field_coverages = []; date_coverages = []
    for did in datasets:
        concept = dataset_concepts.get(did)
        categories[str(getattr(concept, "category", "") or "Uncategorized")] += 1
    for row in field_avail:
        concept = field_concepts.get(row.field_id)
        types[str(getattr(concept, "type", "") or "UNKNOWN")] += 1
        nature = str(getattr(concept, "nature", "") or "unknown")
        natures[nature] += 1
        if row.coverage is not None: field_coverages.append(row.coverage)
        if row.date_coverage is not None: date_coverages.append(row.date_coverage)
    ds_coverages.extend(x.coverage for x in ds_avail if x.coverage is not None)

    trial_count = passes = fails = 0; measured_fields = Counter(); measured_datasets = Counter(); families = Counter()
    fitness = []; sharpe = []; turnover = []
    for trial in trials:
        cfg = configs.get(trial.configuration_fingerprint, {})
        if not _cfg_matches(cfg, instrument=instrument, region=region, delay=delay, universe=universe):
            continue
        dna = dna_map.get(trial.candidate_fingerprint, {})
        if not dna:
            continue
        trial_count += 1
        gate = _explicit_gate(_loads(trial.result_json, {}))
        passes += int(gate is True); fails += int(gate is False)
        result = _loads(trial.result_json, {})
        for bucket, name in ((fitness, "fitness"), (sharpe, "sharpe"), (turnover, "turnover")):
            if result.get(name) is not None: bucket.append(result[name])
        families[str(dna.get("family_fingerprint") or "unknown")] += 1
        for fid in set(dna.get("fields") or []):
            measured_fields[fid] += 1
            ds = getattr(field_concepts.get(fid), "dataset_id", "") or "unknown"
            measured_datasets[ds] += 1

    underexplored = []
    for fid in sorted(fields, key=lambda x: (measured_fields.get(x, 0), x))[:limit]:
        concept = field_concepts.get(fid)
        underexplored.append({"field_id": fid, "dataset_id": getattr(concept, "dataset_id", "") or "",
                              "type": getattr(concept, "type", "") or "", "trial_presence": int(measured_fields.get(fid, 0))})
    total_explicit = passes + fails
    return {
        "context": {"instrument": instrument, "region": region, "delay": delay, "universe": universe or "all"},
        "valid_market_space": {"delays": sorted(opt_delays | cat_delays),
                               "universes": sorted(opt_universes | cat_universes),
                               "neutralizations": sorted(opt_neuts),
                               "source": "account-options+local-catalog"},
        "catalog": {"datasets": len(datasets), "fields": len(fields),
                    "categories": dict(categories.most_common()), "field_types": dict(types.most_common()),
                    "field_natures": dict(natures.most_common()), "dataset_coverage": _metric(ds_coverages),
                    "field_coverage": _metric(field_coverages), "date_coverage": _metric(date_coverages)},
        "measured_evidence": {"trials": trial_count, "explicit_passes": passes, "explicit_fails": fails,
                              "explicit_pass_rate": (passes / total_explicit) if total_explicit else None,
                              "fitness": _metric(fitness), "sharpe": _metric(sharpe), "turnover": _metric(turnover),
                              "unique_families": len(families),
                              "top_families": [{"family_fingerprint": k, "trials": v} for k, v in families.most_common(limit)],
                              "top_datasets": [{"dataset_id": k, "trial_presence": v} for k, v in measured_datasets.most_common(limit)]},
        "coverage": {"researched_fields": len(set(measured_fields) & fields),
                     "field_coverage_rate": (len(set(measured_fields) & fields) / len(fields)) if fields else None,
                     "underexplored_fields": underexplored},
        "notes": ["Historical outcomes are descriptive evidence, not a claim that a region or field is intrinsically good or bad.",
                  "Market validity comes from account options when available; data availability comes from the synchronized local catalog."],
    }


def field_profile(field_id: str, *, region: str = "", instrument: str = "EQUITY", delay: int | None = None,
                  universe: str = "", top_n: int = 20) -> dict | None:
    field_id = str(field_id or "").strip()
    if not field_id:
        return None
    limit = max(1, min(int(top_n), 100))
    with SessionLocal() as db:
        concept = db.get(M.FieldConcept, field_id)
        availability = db.query(M.FieldAvailability).filter_by(field_id=field_id, available=True).all()
        configs = _config_map(db); dna_map, candidates = _dna_maps(db); trials = db.query(M.Trial).all()
    if concept is None and not availability:
        return None
    availability = [r for r in availability
                    if (not instrument or r.instrument == instrument) and (not region or r.region.upper() == region.upper())
                    and (delay is None or int(r.delay) == int(delay)) and (not universe or r.universe == universe)]
    contexts = [{"instrument": r.instrument, "region": r.region, "delay": int(r.delay), "universe": r.universe,
                 "coverage": r.coverage, "date_coverage": r.date_coverage, "alpha_count": r.alpha_count,
                 "is_virgin": bool(r.is_virgin), "last_verified": r.last_verified} for r in availability]
    candidate_fps = {fp for fp, dna in dna_map.items() if field_id in set(dna.get("fields") or [])}
    result_rows = []; operators = Counter(); families = Counter(); regions = Counter(); passes = fails = 0
    fitness = []; sharpe = []; turnover = []
    for trial in trials:
        if trial.candidate_fingerprint not in candidate_fps:
            continue
        cfg = configs.get(trial.configuration_fingerprint, {})
        if not _cfg_matches(cfg, instrument=instrument, region=region, delay=delay, universe=universe):
            continue
        dna = dna_map.get(trial.candidate_fingerprint, {})
        result = _loads(trial.result_json, {})
        gate = _explicit_gate(result); passes += int(gate is True); fails += int(gate is False)
        for bucket, name in ((fitness, "fitness"), (sharpe, "sharpe"), (turnover, "turnover")):
            if result.get(name) is not None: bucket.append(result[name])
        families[str(dna.get("family_fingerprint") or "unknown")] += 1
        for op in set(dna.get("operators") or []): operators[op] += 1
        if cfg.get("region"): regions[str(cfg["region"])] += 1
        result_rows.append({"trial_fingerprint": trial.fingerprint, "candidate_fingerprint": trial.candidate_fingerprint,
                            "expression": getattr(candidates.get(trial.candidate_fingerprint), "expression", ""),
                            "region": cfg.get("region"), "delay": cfg.get("delay"), "universe": cfg.get("universe"),
                            "neutralization": cfg.get("neutralization"), "passed_gate": gate,
                            "fitness": result.get("fitness"), "sharpe": result.get("sharpe")})
    explicit = passes + fails
    return {
        "field": {"field_id": field_id, "dataset_id": getattr(concept, "dataset_id", "") or "",
                  "description": getattr(concept, "description", "") or "", "type": getattr(concept, "type", "") or "",
                  "prefix": getattr(concept, "prefix", "") or "", "nature": getattr(concept, "nature", "") or ""},
        "scope": {"instrument": instrument, "region": region or "all", "delay": delay, "universe": universe or "all"},
        "availability": {"contexts": contexts, "context_count": len(contexts),
                         "coverage": _metric([r.coverage for r in availability]),
                         "date_coverage": _metric([r.date_coverage for r in availability])},
        "measured_evidence": {"trials": len(result_rows), "explicit_passes": passes, "explicit_fails": fails,
                              "explicit_pass_rate": (passes / explicit) if explicit else None,
                              "fitness": _metric(fitness), "sharpe": _metric(sharpe), "turnover": _metric(turnover),
                              "unique_families": len(families), "regions": dict(regions.most_common()),
                              "top_operators": [{"operator": k, "trial_presence": v} for k, v in operators.most_common(limit)],
                              "top_families": [{"family_fingerprint": k, "trials": v} for k, v in families.most_common(limit)]},
        "recent_trials": result_rows[-limit:][::-1],
        "notes": ["Operator frequencies describe how the field has been used locally; they are not recommendations.",
                  "No historical evidence means untested in ACE, not low quality."],
    }


def dataset_relationships(*, region: str = "", instrument: str = "EQUITY", delay: int | None = None,
                          universe: str = "", dataset_ids: list[str] | None = None, limit: int = 100) -> dict:
    """Dataset relationship graph grounded only in co-availability and measured co-use."""
    requested = {str(x) for x in (dataset_ids or []) if str(x)}
    limit = max(1, min(int(limit), 500))
    with SessionLocal() as db:
        concepts = {r.dataset_id: r for r in db.query(M.DatasetConcept).all()}
        field_to_dataset = {r.field_id: r.dataset_id for r in db.query(M.FieldConcept).all()}
        avail = db.query(M.DatasetAvailability).filter_by(instrument=instrument, available=True).all()
        configs = _config_map(db); dna_map, _candidates = _dna_maps(db); trials = db.query(M.Trial).all()
    avail = [r for r in avail if (not region or r.region.upper() == region.upper())
             and (delay is None or int(r.delay) == int(delay)) and (not universe or r.universe == universe)
             and (not requested or r.dataset_id in requested)]
    by_context = defaultdict(set)
    for row in avail:
        by_context[(row.instrument, row.region, int(row.delay), row.universe)].add(row.dataset_id)
    pair_contexts = Counter()
    for datasets in by_context.values():
        items = sorted(datasets)
        for i, left in enumerate(items):
            for right in items[i+1:]: pair_contexts[(left, right)] += 1
    paired_trials = Counter(); paired_passes = Counter(); paired_fails = Counter(); paired_fitness = defaultdict(list)
    node_trials = Counter()
    for trial in trials:
        cfg = configs.get(trial.configuration_fingerprint, {})
        if not _cfg_matches(cfg, instrument=instrument, region=region, delay=delay, universe=universe): continue
        dna = dna_map.get(trial.candidate_fingerprint, {})
        datasets = sorted({field_to_dataset.get(fid, "") for fid in dna.get("fields") or [] if field_to_dataset.get(fid, "")})
        if requested: datasets = [x for x in datasets if x in requested]
        if not datasets: continue
        for did in datasets: node_trials[did] += 1
        result = _loads(trial.result_json, {}); gate = _explicit_gate(result)
        for i, left in enumerate(datasets):
            for right in datasets[i+1:]:
                pair = (left, right); paired_trials[pair] += 1
                paired_passes[pair] += int(gate is True); paired_fails[pair] += int(gate is False)
                if result.get("fitness") is not None: paired_fitness[pair].append(result["fitness"])
    all_ids = sorted({x.dataset_id for x in avail} | set(node_trials))
    nodes = []
    for did in all_ids:
        c = concepts.get(did)
        nodes.append({"dataset_id": did, "name": getattr(c, "name", "") or "", "category": getattr(c, "category", "") or "",
                      "subcategory": getattr(c, "subcategory", "") or "", "measured_trial_presence": int(node_trials.get(did, 0))})
    pairs = set(pair_contexts) | set(paired_trials)
    edges = []
    for pair in pairs:
        passes, fails = paired_passes[pair], paired_fails[pair]; explicit = passes + fails
        edges.append({"source": pair[0], "target": pair[1], "coavailable_contexts": int(pair_contexts[pair]),
                      "paired_trials": int(paired_trials[pair]), "explicit_passes": int(passes), "explicit_fails": int(fails),
                      "explicit_pass_rate": (passes / explicit) if explicit else None,
                      "fitness": _metric(paired_fitness[pair])})
    edges.sort(key=lambda x: (x["paired_trials"], x["coavailable_contexts"], x["source"], x["target"]), reverse=True)
    return {"scope": {"instrument": instrument, "region": region or "all", "delay": delay, "universe": universe or "all"},
            "nodes": nodes[:limit], "edges": edges[:limit],
            "notes": ["Edges mean catalog co-availability and/or measured co-use only; ACE does not invent semantic relationships.",
                      "A high paired pass rate is descriptive and may reflect selection bias; it is not causal evidence."]}


def _replace_fields(expression: str, mapping: dict[str, str]) -> str:
    out = expression
    for source in sorted(mapping, key=len, reverse=True):
        target = mapping[source]
        out = re.sub(rf"\b{re.escape(source)}\b", target, out)
    return out


def transfer_plan(*, expression: str, target_region: str, target_delay: int = 1, instrument: str = "EQUITY",
                  target_universe: str = "", target_neutralization: str = "", substitutions: dict[str, str] | None = None,
                  allow_cross_dataset: bool = False) -> dict:
    """Validate a structural transfer against the synchronized target catalog.

    Exact field IDs are preserved whenever available. Missing inputs remain explicit unless the caller supplies a
    substitution mapping; supplied mappings are validated for target availability and, by default, same dataset+type.
    """
    expression = str(expression or "").strip(); target_region = str(target_region or "").upper()
    if not expression or not target_region: raise ValueError("expression and target_region are required")
    dna, _vector = build_alpha_dna(expression)
    fields = list(dict.fromkeys(dna.get("fields") or [])); substitutions = {str(k): str(v) for k, v in (substitutions or {}).items()}
    with SessionLocal() as db:
        concepts = {r.field_id: r for r in db.query(M.FieldConcept).all()}
        avail = db.query(M.FieldAvailability).filter_by(instrument=instrument, region=target_region, delay=int(target_delay), available=True).all()
    available_by_id = defaultdict(list)
    for row in avail: available_by_id[row.field_id].append(row)
    target_universes = sorted({r.universe for r in avail})
    if target_universe and target_universe in target_universes: resolved_universe = target_universe
    elif target_universes: resolved_universe = target_universes[0]
    else: resolved_universe = target_universe
    exact, missing, applied, invalid = [], [], [], []
    resolved_map = {}
    for fid in fields:
        exact_available = [r for r in available_by_id.get(fid, []) if not resolved_universe or r.universe == resolved_universe]
        if exact_available:
            exact.append(fid); resolved_map[fid] = fid; continue
        replacement = substitutions.get(fid, "")
        if not replacement:
            missing.append({"field_id": fid, "dataset_id": getattr(concepts.get(fid), "dataset_id", "") or "",
                            "type": getattr(concepts.get(fid), "type", "") or "", "reason": "not available in target context"})
            continue
        target_rows = [r for r in available_by_id.get(replacement, []) if not resolved_universe or r.universe == resolved_universe]
        source_c, target_c = concepts.get(fid), concepts.get(replacement)
        reasons = []
        if not target_rows: reasons.append("replacement is unavailable in target context")
        if source_c and target_c:
            if str(source_c.type or "") != str(target_c.type or ""): reasons.append("field type differs")
            if not allow_cross_dataset and str(source_c.dataset_id or "") != str(target_c.dataset_id or ""):
                reasons.append("dataset differs")
        elif not target_c: reasons.append("replacement lacks catalog metadata")
        if reasons:
            invalid.append({"source": fid, "target": replacement, "reasons": reasons}); continue
        resolved_map[fid] = replacement
        applied.append({"source": fid, "target": replacement,
                        "source_dataset": getattr(source_c, "dataset_id", "") or "",
                        "target_dataset": getattr(target_c, "dataset_id", "") or "",
                        "type": getattr(target_c, "type", "") or ""})
    unresolved = [x["field_id"] for x in missing] + [x["source"] for x in invalid]
    adapted = _replace_fields(expression, {k: v for k, v in resolved_map.items() if k != v}) if not unresolved else ""
    # Neutralizations are validity metadata from account options only; no live BRAIN lookup is required.
    _delays, _universes, neuts = _account_region_options(instrument, target_region)
    resolved_neut = target_neutralization if target_neutralization in neuts else (sorted(neuts)[0] if neuts else target_neutralization)
    suggestions = []
    for item in missing:
        source_c = concepts.get(item["field_id"])
        if not source_c: continue
        candidates = []
        for target_id, rows in available_by_id.items():
            target_c = concepts.get(target_id)
            if not target_c or target_id == item["field_id"]: continue
            if str(target_c.type or "") != str(source_c.type or ""): continue
            if str(target_c.dataset_id or "") != str(source_c.dataset_id or ""): continue
            if resolved_universe and not any(r.universe == resolved_universe for r in rows): continue
            score = int(bool(source_c.prefix and target_c.prefix == source_c.prefix)) + int(bool(source_c.nature and target_c.nature == source_c.nature))
            candidates.append((score, target_id))
        suggestions.append({"source": item["field_id"], "candidates": [x[1] for x in sorted(candidates, key=lambda z: (-z[0], z[1]))[:10]],
                            "constraint": "same dataset + same type; suggestion only, never silently applied"})
    return {"source_expression": expression, "target_context": {"instrument": instrument, "region": target_region,
            "delay": int(target_delay), "universe": resolved_universe, "neutralization": resolved_neut},
            "source_fields": fields, "exact_fields": exact, "missing_fields": missing,
            "applied_substitutions": applied, "invalid_substitutions": invalid, "suggested_substitutions": suggestions,
            "adapted_expression": adapted, "ready": bool(not unresolved),
            "family_fingerprint": dna.get("family_fingerprint", ""),
            "notes": ["ACE never silently replaces an unavailable input.",
                      "Suggested replacements are constrained by synchronized catalog metadata and still require explicit selection before application."]}


def empirical_transfer_ranking(*, expression: str, target_regions: list[str] | None = None,
                               source_region: str = "", target_delay: int = 1,
                               instrument: str = "EQUITY", limit: int = 20) -> dict:
    """Rank transfer destinations by *measured local evidence* and exact target compatibility.

    Ranking is evidence-tiered rather than a synthetic prediction: exact-expression evidence is
    strongest, then same structural family with the same field set, then structural-family evidence,
    then catalog-valid but unmeasured destinations. Historical pass/Fitness/Sharpe are descriptive
    and never treated as causal guarantees. No BRAIN calls are made.
    """
    expression=str(expression or "").strip()
    if not expression: raise ValueError("expression is required")
    source_dna,_=build_alpha_dna(expression)
    source_fp=str(source_dna.get("candidate_fingerprint") or "")
    source_family=str(source_dna.get("family_fingerprint") or "")
    source_fields=set(source_dna.get("fields") or [])
    with SessionLocal() as db:
        cfgs=_config_map(db); dna_map,candidates=_dna_maps(db); trials=db.query(M.Trial).all()
        avail_regions=sorted({str(x.region).upper() for x in db.query(M.FieldAvailability).filter_by(instrument=instrument,available=True).all() if x.region})
    regions=[str(x).upper() for x in (target_regions or []) if str(x).strip()]
    if not regions:
        try:
            opts=catalog.account_options()
            regions=sorted({str(x.get("region") or "").upper() for x in opts if str(x.get("instrument") or "EQUITY").upper()==instrument.upper() and x.get("region")})
        except Exception:
            regions=avail_regions
    regions=list(dict.fromkeys(regions))[:max(1,min(int(limit),100))]
    measured=defaultdict(lambda:{"exact":[],"same_fields_family":[],"family":[]})
    for t in trials:
        cfg=cfgs.get(t.configuration_fingerprint,{})
        reg=str(cfg.get("region") or "").upper()
        if reg not in regions or not _cfg_matches(cfg,instrument=instrument,region=reg,delay=target_delay):continue
        dna=dna_map.get(t.candidate_fingerprint,{})
        if not dna:continue
        result=_loads(t.result_json,{})
        item={"trial_fingerprint":t.fingerprint,"candidate_fingerprint":t.candidate_fingerprint,
              "alpha_id":t.alpha_id,"universe":cfg.get("universe"),"neutralization":cfg.get("neutralization"),
              "status":t.status,"passed_gate":_explicit_gate(result),"fitness":result.get("fitness"),
              "sharpe":result.get("sharpe"),"turnover":result.get("turnover")}
        if t.candidate_fingerprint==source_fp:
            measured[reg]["exact"].append(item)
        elif str(dna.get("family_fingerprint") or "")==source_family:
            if set(dna.get("fields") or [])==source_fields:measured[reg]["same_fields_family"].append(item)
            else:measured[reg]["family"].append(item)
    rows=[]
    for reg in regions:
        try:plan=transfer_plan(expression=expression,target_region=reg,target_delay=target_delay,instrument=instrument)
        except Exception as exc:plan={"ready":False,"reason":str(exc),"missing_fields":[],"invalid_substitutions":[],"target_context":{"region":reg,"delay":target_delay}}
        buckets=measured[reg]
        strongest=buckets["exact"] or buckets["same_fields_family"] or buckets["family"]
        tier=("exact_expression" if buckets["exact"] else "same_fields_family" if buckets["same_fields_family"] else "structural_family" if buckets["family"] else "catalog_only" if plan.get("ready") else "incompatible")
        tier_rank={"exact_expression":0,"same_fields_family":1,"structural_family":2,"catalog_only":3,"incompatible":4}[tier]
        gates=[x["passed_gate"] for x in strongest if isinstance(x.get("passed_gate"),bool)]
        fits=[x.get("fitness") for x in strongest if x.get("fitness") is not None]
        sharpes=[x.get("sharpe") for x in strongest if x.get("sharpe") is not None]
        pass_rate=(sum(1 for x in gates if x)/len(gates)) if gates else None
        fit_metric=_metric(fits); sharpe_metric=_metric(sharpes)
        rows.append({"region":reg,"delay":int(target_delay),"compatibility":plan,"evidence_tier":tier,
                     "evidence_tier_rank":tier_rank,"measured_trials":len(strongest),
                     "exact_expression_trials":len(buckets["exact"]),"same_fields_family_trials":len(buckets["same_fields_family"]),
                     "family_trials":len(buckets["family"]),"explicit_pass_rate":pass_rate,
                     "fitness":fit_metric,"sharpe":sharpe_metric,"examples":strongest[:10]})
    def sort_key(x):
        # Tier first; within measured tiers use amount of evidence, explicit pass rate, then mean Fitness/Sharpe.
        pr=x.get("explicit_pass_rate"); fm=(x.get("fitness") or {}).get("mean"); sm=(x.get("sharpe") or {}).get("mean")
        return (int(x["evidence_tier_rank"]),-int(x.get("measured_trials") or 0),-(float(pr) if pr is not None else -1.0),
                -(float(fm) if fm is not None else -1e9),-(float(sm) if sm is not None else -1e9),x["region"])
    rows.sort(key=sort_key)
    for i,row in enumerate(rows,1):row["evidence_rank"]=i
    return {"source":{"expression":expression,"candidate_fingerprint":source_fp,"family_fingerprint":source_family,
                      "fields":sorted(source_fields),"source_region":str(source_region or "").upper()},
            "targets":rows,
            "ranking_policy":"exact measured expression > same-field structural family > structural family > catalog-valid unmeasured > incompatible; then evidence volume/pass/Fitness/Sharpe",
            "notes":["This ranking uses only synchronized catalog compatibility and already-measured ACE trials; it makes no new BRAIN calls.",
                     "Historical pass/Fitness/Sharpe are descriptive and may reflect selection bias. Exact transfer evidence is not a causal guarantee."]}
