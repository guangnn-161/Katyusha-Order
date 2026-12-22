from __future__ import annotations

import json
import math
import random
import re
import time

from sqlalchemy import delete, desc, select

from app.brain import engine
from app.db import models as M
from app.db.base import SessionLocal
from app.generation import service as gen
from app.ops_center.jobs import DispatchContext, JobCenterError
from app.simulation import service as sim
from app.quality_guards import integration as quality
from app.experiment_core.algorithms import (nsga2_select, nsga3_select, MapElites, ThompsonBandit, TPEOptimizer, EnsembleSurrogate,
    beam_search, hill_climb, simulated_annealing, tabu_search, monte_carlo_tree_search, age_layered, island_migrate)
from app.experiment_core import repository as xrepo
from app.experiment_core import typed_ir
from app.experiment_core import diversity as dna_diversity
from app.experiment_core import memory as research_memory
from app.experiment_core import regimes as market_regimes
from app.experiment_core.dna import build_alpha_dna
from app.experiment_core.identity import candidate_fingerprint as core_candidate_fingerprint
import validator as V


WINDOWS = [2, 5, 10, 20, 40, 60, 90, 120, 180, 252]
GROUPS = ["subindustry", "industry", "sector", "market"]
OP_ALTERNATIVES = {
    "rank": ["zscore", "scale"], "zscore": ["rank", "scale"], "scale": ["rank", "zscore"],
    "ts_rank": ["ts_zscore", "ts_scale", "ts_delta"],
    "ts_zscore": ["ts_rank", "ts_scale", "ts_delta"],
    "ts_scale": ["ts_rank", "ts_zscore", "ts_delta"],
    "ts_mean": ["ts_median", "ts_sum"], "ts_median": ["ts_mean"], "ts_sum": ["ts_mean"],
    "ts_std_dev": ["ts_av_diff"], "ts_av_diff": ["ts_std_dev"],
    "group_rank": ["group_zscore", "group_scale"],
    "group_zscore": ["group_rank", "group_scale"], "group_scale": ["group_rank", "group_zscore"],
    "vec_avg": ["vec_sum", "vec_norm", "vec_max", "vec_min"],
    "vec_sum": ["vec_avg", "vec_norm"], "vec_max": ["vec_avg", "vec_min"], "vec_min": ["vec_avg", "vec_max"],
}


def _json_safe(value):
    """Recursively normalize non-finite floats before API responses or JSON persistence.

    Older v2.0.87 evolution runs may already contain `Infinity` because Python's json encoder accepts
    it by default. Starlette intentionally rejects that value in HTTP JSON, so read paths also pass
    through this sanitizer to make existing run history viewable without deleting the database.
    """
    if isinstance(value, float):
        if math.isnan(value):
            return 0.0
        if math.isinf(value):
            return 1e9 if value > 0 else -1e9
        return value
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    if isinstance(value, tuple):
        return [_json_safe(v) for v in value]
    return value


def _serialize(node) -> str:
    """Stable FastExpr serialization used for reproducible identity and hashing."""
    if isinstance(node, V.Num): return node.raw
    if isinstance(node, V.Str): return node.raw
    if isinstance(node, V.Ident): return node.name
    if isinstance(node, V.KwArg): return f"{node.name}={_serialize(node.value)}"
    if isinstance(node, V.Call): return f"{node.name}({', '.join(_serialize(x) for x in node.args)})"
    if isinstance(node, V.Unary): return f"{node.op}({_serialize(node.operand)})"
    if isinstance(node, V.BinOp): return f"({_serialize(node.left)} {node.op} {_serialize(node.right)})"
    if isinstance(node, V.Seq): return "; ".join(_serialize(x) for x in node.statements)
    raise TypeError(type(node).__name__)


def canonical(expression: str) -> str:
    return _serialize(V.parse(expression.strip()))


def expression_hash(expression: str) -> str:
    import hashlib
    return hashlib.sha256(canonical(expression).encode("utf-8")).hexdigest()


PRESETS = {
    "quick": {"population_size": 8, "generations": 2, "elite_size": 3, "max_operators": 4,
              "mutation_rate": .65, "robustness": "pilot"},
    "balanced": {"population_size": 12, "generations": 4, "elite_size": 4, "max_operators": 6,
                 "mutation_rate": .80, "robustness": "promote"},
    "robust": {"population_size": 20, "generations": 6, "elite_size": 6, "max_operators": 8,
               "mutation_rate": .90, "robustness": "full"},
}
MUTATION_GRAMMAR_VERSION = "manual-ast-1"


def _clean_evolution_neutralizations(values) -> list[str]:
    """Return unique usable Evolution neutralizations.

    ``NONE`` is deliberately excluded from Evolution because live/preview research should
    compare explicit neutralization choices.  The returned order is stable so balanced
    rotation can give every remaining neutralization equal exposure.
    """
    out: list[str] = []
    for raw in values or []:
        value = str(raw or "").strip()
        if not value or value.upper() == "NONE":
            continue
        if value not in out:
            out.append(value)
    return out


def _evolution_neutralizations(protocol: dict) -> list[str]:
    """Resolve the safe neutralization pool for Preview/Live Evolution.

    New runs are already region-scoped by the API layer.  This additional resolver protects
    resumed/older stored runs too: if BRAIN currently advertises a regional pool, only values
    still present in that pool are retained and ``NONE`` is never reintroduced.
    """
    requested = _clean_evolution_neutralizations(protocol.get("neutralizations") or [])
    valid: list[str] = []
    instrument = str(protocol.get("instrument") or "")
    region = str(protocol.get("region") or "")
    delay = protocol.get("delay")
    if instrument and region and delay is not None:
        try:
            raw_valid = sorted(engine.valid_neutralizations(instrument, region, int(delay)))
            valid = _clean_evolution_neutralizations(raw_valid)
            if raw_valid and not valid:
                return []  # BRAIN explicitly exposes only NONE/no usable Evolution neutralization.
        except Exception:
            valid = []
    if valid:
        chosen = [x for x in requested if x in valid]
        return chosen if len(chosen)==len(requested) else []
    return requested


def _balanced_neutralization(pool: list[str], ordinal: int, seed: int = 0) -> str:
    """Deterministic equal-priority rotation across neutralizations.

    Rotation is used instead of a learned/fitness-weighted categorical choice.  Across a
    sequence of candidates/settings groups, exposure counts differ by at most one.
    """
    clean = _clean_evolution_neutralizations(pool)
    if not clean:
        raise RuntimeError("Evolution requires at least one neutralization other than NONE.")
    return clean[(int(seed) + int(ordinal)) % len(clean)]

MUTATION_METHODS = {
    "horizon": "Change lookback windows while preserving the operator structure.",
    "field": "Replace a field inside the chosen dataset/category boundary.",
    "operator": "Swap an operator for a compatible operator from the same family.",
    "atlas": "Introduce compatible operators from the user's complete Operator Atlas.",
    "parameter": "Vary supported keyword parameters declared by Operator Atlas signatures.",
    "sign": "Test whether the economic direction is reversed.",
    "group": "Change the grouping level used by a group operation.",
    "normalize": "Add rank, z-score, or scale normalization.",
    "smooth": "Add a mean, median, or decay horizon around the signal.",
    "difference": "Test changes rather than levels with delta or average-difference transforms.",
    "simplify": "Remove a removable outer transform to test a simpler descendant.",
    "crossover": "Combine two validated parents and revalidate the resulting type flow.",
}

PARAMETER_VALUES = {
    "constant": [0, 0.5, 1], "rate": [1, 2, 3], "std": [2, 3, 4, 6],
    "tolerance": [0.001, 0.01, 0.05], "scale": [0.5, 1, 2], "hump": [0.001, 0.01, 0.05],
    "maxpercent": [0.005, 0.01, 0.02, 0.05], "lag": [0, 1, 2], "rettype": [0, 1, 2],
    "mode": [0, 1, 2], "dense": ["false", "true"], "driver": ['"gaussian"', '"uniform"', '"cauchy"'],
    "factor": [0.25, 0.5, 0.75], "sensitivity": [0.25, 0.5, 0.75], "force": [0.05, 0.1, 0.2],
    "k": [1, 2, 5], "period": [2, 5, 10, 20], "target_tvr": [0.05, 0.1, 0.2],
    "lambda_min": [0, 0.01, 0.05], "lambda_max": [0.5, 0.75, 1],
    "lower": [-1, 0, 0.01], "upper": [0, 0.01, 1], "minimum": [-1, 0, 0.01],
    "maximum": [0, 0.01, 1], "newval": [-1, 0, 1], "value": [-1, 0, 1],
}


def _operator_family(name: str) -> str:
    if name.startswith("vec_"): return "vector"
    if name.startswith("group_"): return "group"
    if "tvr" in name or name in {"hump", "keep", "jump_decay"}: return "turnover-control"
    if name.startswith("ts_"): return "time-series"
    if "regression" in name or name.endswith("_proj") or name.endswith("_neut"): return "regression"
    if name in {"add", "subtract", "multiply", "divide", "power", "signed_power", "max", "min"}: return "arithmetic"
    if name in {"and", "or", "not", "equal", "not_equal", "greater", "greater_equal", "less", "less_equal", "if_else", "trade_when"}: return "logical"
    if name in {"rank", "zscore", "scale", "normalize", "quantile", "winsorize", "truncate", "clamp", "tail", "left_tail", "right_tail"}: return "cross-sectional"
    return "transform"


def operator_atlas_catalog() -> list[dict]:
    """Freeze the user's REGULAR Operator Atlas into a compact, mutation-safe run snapshot."""
    try:
        from app.operators import service as operators
        rows = operators.list_ops("REGULAR")
    except Exception:
        return []
    out = []
    for row in rows:
        params = [{"name": str(p.get("name") or "").strip(), "kind": p.get("kind", "positional"),
                   "required": bool(p.get("required", False)), "default": str(p.get("default") or ""),
                   "semantic_role": str(p.get("semantic_role") or ""),
                   "accepted_types": list(p.get("accepted_types") or ["ANY"])}
                  for p in row.get("params", []) if str(p.get("name") or "").strip()]
        out.append({"name": row["name"], "family": _operator_family(row["name"]),
                    "signature": row.get("signature", ""), "params": params,
                    "return_type": str(row.get("return_type") or row.get("output_type") or "SCALAR"),
                    "type_confidence": str(row.get("type_confidence") or "unknown"),
                    "user_edited": bool(row.get("user_edited"))})
    return out


def _operator_shape(op: dict) -> tuple:
    """Compatibility signature for operator substitution.

    Arity/required keywords are always compared. When the Atlas exposes conservative type
    contracts, required positional argument types and return type are compared too. This prevents
    an arity-compatible but type-incompatible mutation (for example SCALAR→VECTOR) from being
    proposed merely because both operators take one argument.
    """
    positional = [p for p in op.get("params", []) if p.get("kind") == "positional" and p.get("required", True)]
    required_keywords = sorted(p.get("name", "").lower() for p in op.get("params", [])
                               if p.get("kind") == "keyword" and p.get("required"))
    positional_types = tuple(tuple(sorted(str(t).upper() for t in (p.get("accepted_types") or ["ANY"])))
                             for p in positional)
    return (len(positional), tuple(required_keywords), positional_types,
            str(op.get("return_type") or "SCALAR").upper())


def _vector_reducers(atlas: list[dict]) -> list[str]:
    """Vector operators that safely reduce one VECTOR input to a scalar series."""
    out = []
    for op in atlas:
        if op.get("family") != "vector":
            continue
        shape = _operator_shape(op)
        if shape[0] == 1 and shape[1] == ():
            out.append(op["name"])
    return out


def _atlas_variants(expressions: list[str], atlas: list[dict], windows: list[int], limit: int) -> list[dict]:
    """Build broad Atlas-driven wrappers using signature shape; validation remains authoritative."""
    out: list[dict] = []; seen: set[str] = set()
    cap = max(1, int(limit * .65))  # reserve the remainder for valid multi-input operators
    def add(expr, parent, mutation):
        if expr not in seen and len(out) < cap:
            seen.add(expr); out.append({"expression": expr, "parent": parent, "mutation": mutation})
    unsafe = {"bucket", "densify", "ts_step", "group_cartesian_product", "group_multi_regression", "multi_regression"}
    def values_for(param):
        values = list(PARAMETER_VALUES.get(param["name"].lower(), []))
        default = str(param.get("default") or "").strip()
        if default and default not in {str(x) for x in values}: values.insert(0, default)
        return values
    def add_parameterized(name, args, params, base, mutation):
        keywords = [p for p in params if p["kind"] == "keyword"]
        required = [p for p in keywords if p.get("required")]
        required_parts = []
        for param in required:
            values = values_for(param)
            if not values: return  # never emit a call missing a required keyword
            required_parts.append(f"{param['name']}={values[0]}")
        call_args = [*args, *required_parts]
        add(f"{name}({', '.join(call_args)})", base, mutation)
        for param in keywords:
            for value in values_for(param)[:3]:
                variants = [x for x in required_parts if not x.startswith(param["name"] + "=")]
                variants.append(f"{param['name']}={value}")
                add(f"{name}({', '.join([*args, *variants])})", base,
                    mutation + f" · {param['name']}={value}")
    family_order = ["time-series", "cross-sectional", "group", "regression", "arithmetic",
                    "logical", "turnover-control", "transform", "vector"]
    family_buckets = {family: [op for op in atlas if op["family"] == family] for family in family_order}
    ordered_atlas = []
    while any(family_buckets.values()):
        for family in family_order:
            if family_buckets[family]: ordered_atlas.append(family_buckets[family].pop(0))
    for base in expressions:
        for op in ordered_atlas:
            name, family, params = op["name"], op["family"], op["params"]
            if name in unsafe or name in gen._operators_in(base): continue
            positional = [p for p in params if p["kind"] == "positional"]
            required = [p for p in positional if p.get("required", True)]
            if family == "vector": continue  # introduced only when scalarizing a VECTOR field
            if family == "time-series" and len(required) == 2 and required[1]["name"].lower() in {"d", "days", "window", "lookback", "period", "periods", "l", "length", "lag"}:
                for window in windows: add_parameterized(name, [base, str(window)], params, base, f"atlas {family}: {name} · d={window}")
            elif family == "group" and len(required) == 2 and required[1]["name"].lower() in {"group", "g", "by"}:
                for group in GROUPS: add_parameterized(name, [base, group], params, base, f"atlas {family}: {name} · group={group}")
            elif len(required) == 1 and required[0]["name"].lower() not in {"group", "g"}:
                add_parameterized(name, [base], params, base, f"atlas {family}: {name}")
    cap = limit
    pairs = [(left, right) for i, left in enumerate(expressions[:20]) for right in expressions[i + 1:20]]
    for op in ordered_atlas:
        name, family = op["name"], op["family"]
        required = [p for p in op["params"] if p["kind"] == "positional" and p.get("required", True)]
        for left, right in pairs:
            if family in {"arithmetic", "logical", "regression"} and len(required) == 2:
                add_parameterized(name, [left, right], op["params"], left, f"atlas {family}: {name} · paired input")
            elif family == "time-series" and len(required) == 3 and required[-1]["name"].lower() in {"d", "days", "window", "lookback", "period", "periods", "l", "length"}:
                for window in windows: add_parameterized(name, [left, right, str(window)], op["params"], left, f"atlas {family}: {name} · paired · d={window}")
            elif family == "group" and len(required) == 3 and required[-1]["name"].lower() in {"group", "g", "by"}:
                for group in GROUPS: add_parameterized(name, [left, right, group], op["params"], left, f"atlas {family}: {name} · paired · group={group}")
            if len(out) >= limit: return out
    return out


def _parameter_variants(expressions: list[str], atlas: list[dict], limit: int) -> list[dict]:
    out: list[dict] = []; seen: set[str] = set()
    declared = {o["name"]: {p["name"].lower() for p in o["params"]} for o in atlas}
    for base in expressions:
        for op in gen._operators_in(base):
            for param in declared.get(op, set()):
                values = PARAMETER_VALUES.get(param)
                if not values: continue
                pattern = re.compile(r"(?i)(?<![\w])" + re.escape(param) + r"\s*=\s*([^,\)]+)")
                match = pattern.search(base)
                if not match: continue
                for value in values:
                    child = base[:match.start(1)] + str(value) + base[match.end(1):]
                    if child != base and child not in seen:
                        seen.add(child); out.append({"expression": child, "parent": base,
                            "mutation": f"parameter {op}.{param}→{value}"})
                    if len(out) >= limit: return out
    return out


def validate_seeds(protocol: dict) -> dict:
    """Lightweight seed validation shared by Preview and Live Evolution start-up."""
    preset_name = str(protocol.get("preset", "balanced")).lower()
    preset = dict(PRESETS.get(preset_name, PRESETS["balanced"]))
    fields = protocol.get("fields") or []
    seeds = list(dict.fromkeys(str(x).strip() for x in protocol.get("expressions", []) if str(x).strip()))
    checked = gen.validate_expressions(seeds, fields, protocol.get("max_operators",preset["max_operators"]), multi_field=True)
    max_fields = int((protocol.get("direction") or {}).get("max_fields_per_expression", 2))
    field_ids = {f.get("id") for f in fields}
    for verdict in checked["results"]:
        used = set(gen._fields_in(verdict["expr"], field_ids))
        if verdict["ok"] and (not used or len(used) > max_fields):
            verdict["ok"] = False
            verdict["issues"].append(f"field count {len(used)} exceeds mode limit {max_fields}")
    return {
        "preset": preset_name, "expanded": preset,
        "valid": [canonical(x["expr"]) for x in checked["results"] if x["ok"]],
        "invalid": [{"expression": x["expr"], "issues": x["issues"]} for x in checked["results"] if not x["ok"]],
    }


def preview(protocol: dict) -> dict:
    validation = validate_seeds(protocol)
    preset_name = validation["preset"]
    preset = dict(validation["expanded"])
    preset["max_operators"] = protocol.get("max_operators",preset["max_operators"])
    fields = protocol.get("fields") or []
    valid = validation["valid"]
    invalid = validation["invalid"]
    candidate_count = max(4, min(int(protocol.get("candidate_count", 30)), 400))
    universes = protocol.get("universes") or [protocol.get("universe", "TOP3000")]
    neutralizations = _evolution_neutralizations(protocol)
    if not neutralizations:
        raise RuntimeError("Evolution requires at least one neutralization other than NONE.")
    protocol = dict(protocol); protocol["neutralizations"] = neutralizations
    configs = max(1, len(universes) * len(neutralizations))
    promoted = 0
    if preset["robustness"] == "promote" and configs > 1:
        promoted = max(preset["elite_size"], math.ceil(candidate_count / 3))
    elif preset["robustness"] == "full" and configs > 1:
        promoted = max(preset["elite_size"], math.ceil(candidate_count / 2))
    promoted = min(candidate_count, promoted)
    robustness_configs = min(max(0, configs - 1), int(protocol.get("robustness_config_limit", configs - 1)))
    max_configurations = candidate_count + promoted * robustness_configs
    field_map = {f.get("id"): f for f in fields if f.get("id")}
    seed_profiles = []
    for expression in valid:
        used = [field_map[x] for x in gen._fields_in(expression, set(field_map))]
        datasets = sorted({str(x.get("dataset_id") or "unknown") for x in used})
        cats = sorted({str(x.get("category") or "unknown") for x in used})
        seed_profiles.append({"expression": expression, "fields": [x["id"] for x in used],
            "datasets": datasets, "categories": cats,
            "relationship": "single field" if len(used) == 1 else
                ("same dataset" if len(datasets) == 1 else "different datasets, same category" if len(cats) == 1
                 else "different datasets and categories")})
    relationship_counts: dict[str, int] = {}
    for profile in seed_profiles:
        relationship_counts[profile["relationship"]] = relationship_counts.get(profile["relationship"], 0) + 1
    generated: list[dict] = []
    generated_ids: set[str] = set()
    parents = valid
    rng = random.Random(int(protocol.get("random_seed", 1)))
    preview_arms = ["typed_gp", "beam", "hill", "anneal", "tabu", "mcts"]
    preview_bandit = ThompsonBandit(preview_arms, seed=int(protocol.get("random_seed", 1)))
    preview_archive: dict[str, dict] = {}
    preview_telemetry = {"proposal_attempts": 0, "neighbor_expansions": 0, "strategy_attempts": {},
                         "accepted": 0, "fallback_accepted": 0}
    qd = MapElites(bins=(8, 8))
    if valid:
        # Preview is a researcher-facing local generator, not a hidden deep optimization run.
        # Use at most three evolutionary waves so one seed can still develop lineage without
        # repeating expensive setup dozens of times for a large requested population.
        planned = min(3, max(1, math.ceil(candidate_count / max(40, preset["population_size"] * 2))))
        for generation in range(planned):
            remaining = candidate_count - len(generated)
            wanted = math.ceil(remaining / max(1, planned - generation))
            if wanted <= 0: break
            # Preview uses the same advanced proposal portfolio as live Evolution, but it never
            # contacts BRAIN.  With no performance labels yet, the surrogate acquisition falls
            # back to structural novelty + parsimony.  Users can inspect these descendants and
            # choose exactly which ones to send to Simulation.
            batch = _adaptive_candidates(parents, fields, wanted, generated_ids,
                preset["max_operators"], protocol.get("categories") or {},
                protocol.get("direction") or {}, preview_archive, rng, preview_bandit, generation,
                search_profile="preview", telemetry=preview_telemetry)
            enriched_batch = []
            for row in batch:
                row = dict(row); row["generation"] = generation + 1; row["status"] = "generated"
                row["expression_hash"] = expression_hash(row["expression"])
                row["complexity"] = _complexity(row["expression"])
                novelty = _novelty(row["expression"], list(preview_archive.values())) if preview_archive else 1.0
                quality = max(0.0, min(1.0, .72 * novelty + .28 / (1.0 + row["complexity"] / 8.0)))
                row["novelty"] = novelty; row["preview_score"] = quality
                feat, vec = xrepo.structural_features(row["expression"])
                descriptor = [min(.999999, float(feat.get("operator_count", 0)) / 12.0),
                              min(.999999, float(feat.get("field_tokens", 0)) / 5.0)]
                qd.add({"item": row}, descriptor, quality)
                preview_bandit.update(str(row.get("strategy") or "typed_gp"), quality)
                generated.append(row); enriched_batch.append(row); generated_ids.add(row["expression"])
                preview_archive[row["expression"]] = row
            if not enriched_batch: break
            # Retain structural diversity between preview generations rather than blindly using
            # every prior descendant as a parent.  This is a no-simulation analogue of ALPS/QD.
            ranked = sorted(enriched_batch, key=lambda x: (-float(x.get("preview_score", 0.0)), x["expression"]))
            parents = [x["expression"] for x in ranked[:max(2, min(len(ranked), preset["elite_size"] * 2))]]
    atlas = protocol.get("direction", {}).get("operator_atlas") or []
    family_by_name = {x["name"]: x["family"] for x in atlas}
    operators_used = sorted({op for row in generated for op in gen._operators_in(row["expression"])})
    families_used = sorted({family_by_name[op] for op in operators_used if op in family_by_name})
    generated_field_counts = {fid: 0 for fid in field_map}
    mutation_counts: dict[str, int] = {}
    for row in generated:
        for fid in set(gen._fields_in(row["expression"], set(field_map))):
            generated_field_counts[fid] = generated_field_counts.get(fid, 0) + 1
        family = str(row.get("mutation", "seed")).split(" ", 1)[0]
        mutation_counts[family] = mutation_counts.get(family, 0) + 1
    rejected = list((protocol.get("direction") or {}).get("rejection_ledger") or [])
    rejection_counts: dict[str, int] = {}
    for row in rejected: rejection_counts[row.get("reason", "validation")] = rejection_counts.get(row.get("reason", "validation"), 0) + 1
    for ordinal, row in enumerate(generated):
        row["settings"] = _genetic_settings(row, protocol, {}, ordinal)
    return {"preset": preset_name, "expanded": preset, "valid_seeds": valid, "invalid_seeds": invalid,
            "seed_profiles": seed_profiles[:8], "relationship_counts": relationship_counts,
            "generated_candidates": generated, "generated_count": len(generated),
            "operator_atlas_count": len(atlas), "operators_used": operators_used,
            "operator_families_used": families_used,
            "field_coverage": generated_field_counts, "mutation_coverage": mutation_counts,
            "rejected_candidates": rejected[:250], "rejection_counts": rejection_counts,
            "field_count": len(fields), "candidate_count": candidate_count,
            "pilot_configurations": candidate_count, "promoted_candidates": promoted,
            "max_configurations": max_configurations,
            "configurations_per_promoted_candidate": 1 + robustness_configs,
            "scope": protocol.get("scope", "selected"),
            "diversity": ["field exposure", "operator family", "horizon", "structure"],
            "preview_intelligence": {"mode": "structural-no-simulation",
                "strategies": preview_arms, "allocation_state": preview_bandit.snapshot(),
                "selection": "typed validity + novelty + parsimony + quality-diversity",
                "settings_optimizer": "TPE for universe/decay/truncation + equal-priority neutralization rotation", "population_model": "typed portfolio + QD",
                "neutralization_policy": {"excluded": ["NONE"], "eligible": neutralizations,
                    "selection": "equal-priority balanced rotation"},
                "waves": planned if valid else 0, "compute_profile": "bounded-preview",
                "proposal_attempts": preview_telemetry["proposal_attempts"],
                "neighbor_expansions": preview_telemetry["neighbor_expansions"],
                "strategy_attempts": preview_telemetry["strategy_attempts"],
                "fallback_accepted": preview_telemetry["fallback_accepted"]},
            "quality_diversity": {"occupied_niches": len(qd.archive),
                "elites": [{"item": x.get("item", {}), "score": x.get("quality"), "cell": x.get("cell")} for x in qd.elites()]}}


def create_run(protocol: dict) -> int:
    if not protocol.get("experiment_id"):
        try:
            protocol["experiment_id"] = xrepo.create_experiment(
                kind="evolution", title="Evolution study", goal=protocol.get("hypothesis", ""),
                policy=protocol.get("preset", "balanced"),
                budget={"evaluations": protocol.get("max_evaluations", protocol.get("candidate_count", 0))},
                context={k: protocol.get(k) for k in ("instrument","region","delay","universes","neutralizations")})
        except Exception:
            protocol["experiment_id"] = ""
    with SessionLocal() as db:
        row = M.EvolutionRun(hypothesis=protocol.get("hypothesis", ""),
                             protocol_json=json.dumps(protocol), status="queued")
        db.add(row); db.commit(); db.refresh(row); return row.id


def _tuple_tree(value):
    return tuple(_tuple_tree(x) for x in value) if isinstance(value, list) else value


def _checkpoint(run_id: int, payload: dict) -> None:
    with SessionLocal() as db:
        row = db.get(M.EvolutionRun, run_id)
        if row:
            row.result_json = json.dumps(_json_safe({"checkpoint": payload}), allow_nan=False)
            row.updated_at = time.time(); db.commit()


def _replace_word(expr: str, old: str, new: str) -> str:
    return re.sub(r"(?<![\w.])" + re.escape(old) + r"(?![\w])", new, expr, count=1)


def _typed_subtrees(expression: str, fields: list[dict]) -> list[tuple[str, str]]:
    try:
        rows=typed_ir.collect(expression,fields,GROUPS)
        kind={typed_ir.GROUP:"group",typed_ir.VECTOR:"vector",typed_ir.SCALAR:"scalar",typed_ir.BOOL:"bool"}
        return [(x["text"],kind.get(x["type"],"scalar")) for x in rows if x["path"]]
    except Exception:
        return []


def _typed_crossover(left: str, right: str, fields: list[dict], rng: random.Random, direction: dict | None = None) -> tuple[str,str]:
    contracts={str(x.get("name") or "").lower():x for x in ((direction or {}).get("operator_atlas") or []) if x.get("name")}
    try:return typed_ir.typed_crossover(left,right,fields,rng,GROUPS,contracts)
    except Exception:return left,"typed crossover unavailable"


def _mutate(expr: str, fields: list, rng: random.Random, mate: str = "", direction: dict | None = None) -> tuple[str, str]:
    direction = direction or {}
    requested = direction.get("allowed_mutations", list(MUTATION_METHODS))
    choices = [x for x in requested if x in MUTATION_METHODS and x != "crossover"]
    if mate and mate != expr and "crossover" in requested: choices.append("crossover")
    if not choices: return expr, "no permitted mutation available"
    kind = rng.choice(choices)
    if kind not in {"atlas","parameter","crossover"}:
        typed_expr, typed_desc, handled = typed_ir.mutate(expr, fields, kind, rng, groups=GROUPS,
            windows=[int(x) for x in direction.get("windows", WINDOWS) if 1 <= int(x) <= 1000] or WINDOWS,
            direction=direction, operator_alternatives=OP_ALTERNATIVES, operator_shape=_operator_shape)
        if handled:
            return typed_expr, typed_desc
    out = expr
    if kind == "horizon":
        nums = list(re.finditer(r"(?<![\w.])(?:2|3|4|5|10|20|40|60|90|120|180|252)(?![\w.])", expr))
        if nums:
            m = rng.choice(nums)
            allowed_windows = [int(x) for x in direction.get("windows", WINDOWS) if 1 <= int(x) <= 1000]
            pool = [x for x in (allowed_windows or WINDOWS) if str(x) != m.group()]
            if not pool: return expr, "window unchanged"
            new = str(rng.choice(pool))
            out = expr[:m.start()] + new + expr[m.end():]
            return out, f"horizon {m.group()}→{new}"
    elif kind == "field":
        types = {f.get("id"): str(f.get("type", "MATRIX")).upper() for f in fields}
        used = gen._fields_in(expr, set(types))
        if used:
            forbidden = set(direction.get("forbidden_fields", []))
            old = rng.choice(used); pool = [f for f, t in types.items() if t == types.get(old) and f != old and f not in forbidden]
            if pool:
                new = rng.choice(pool); return _replace_word(expr, old, new), f"field {old}→{new}"
    elif kind == "operator":
        atlas = direction.get("operator_atlas") or []
        family_by_name = {x["name"]: x["family"] for x in atlas}
        atlas_by_name = {x["name"]: x for x in atlas}
        used = [o for o in gen._operators_in(expr) if o in OP_ALTERNATIVES or o in family_by_name]
        if used:
            old = rng.choice(used)
            allowed_ops = set(direction.get("operators", []))
            pool = list(OP_ALTERNATIVES.get(old, []))
            if old in family_by_name:
                old_shape = _operator_shape(atlas_by_name[old])
                pool += [x["name"] for x in atlas if x["family"] == family_by_name[old]
                         and x["name"] != old and _operator_shape(x) == old_shape]
            pool = list(dict.fromkeys(x for x in pool if not allowed_ops or x in allowed_ops))
            if not pool: return expr, "operator unchanged"
            new = rng.choice(pool)
            return re.sub(r"(?<![\w.])" + re.escape(old) + r"(?=\s*\()", new, expr, count=1), f"operator {old}→{new}"
    elif kind == "sign":
        return f"-({expr})" if not expr.startswith("-(") else expr[2:-1], "invert expected sign"
    elif kind == "group":
        present = [g for g in GROUPS if re.search(r"(?<![\w.])" + g + r"(?![\w])", expr)]
        if present:
            old = rng.choice(present); new = rng.choice([g for g in GROUPS if g != old])
            return _replace_word(expr, old, new), f"group {old}→{new}"
    elif kind == "normalize":
        op = rng.choice(["rank", "zscore", "scale"])
        return f"{op}({expr})", f"normalize with {op}"
    elif kind == "smooth":
        op = rng.choice(["ts_mean", "ts_median"]); window = rng.choice(WINDOWS)
        return f"{op}({expr}, {window})", f"smooth with {op} over {window}"
    elif kind == "difference":
        op = rng.choice(["ts_delta", "ts_av_diff"]); window = rng.choice(WINDOWS)
        return f"{op}({expr}, {window})", f"difference with {op} over {window}"
    elif kind == "atlas":
        variants = _atlas_variants([expr], direction.get("operator_atlas") or [],
            direction.get("windows") or WINDOWS, 200)
        if variants:
            row = rng.choice(variants); return row["expression"], row["mutation"]
    elif kind == "parameter":
        variants = _parameter_variants([expr], direction.get("operator_atlas") or [], 100)
        if variants:
            row = rng.choice(variants); return row["expression"], row["mutation"]
    elif kind == "simplify":
        try:
            root = V.parse(expr)
            if isinstance(root, V.Call):
                positional = [x for x in root.args if not isinstance(x, V.KwArg)]
                if positional: return _serialize(positional[0]), f"simplify by removing {root.name}"
        except Exception: pass
    elif kind == "crossover":
        return _typed_crossover(expr,mate,fields,rng,direction)
    if direction:
        return expr, "no permitted mutation available"
    return f"rank({expr})", "cross-sectional normalization"


def _field_variants(expressions: list[str], fields: list[dict], offset: int = 0,
                    vector_ops: list[str] | None = None) -> list[dict]:
    """Create deterministic field substitutions before random mutations.

    A single-field seed otherwise leaves field exploration to chance. Matrix inputs may be
    replaced by a VECTOR after scalarizing it; VECTOR-to-MATRIX substitution is avoided because
    the surrounding vec_* operator would no longer type-check.
    """
    ids = {str(f.get("id")): str(f.get("type") or "MATRIX").upper() for f in fields if f.get("id")}
    targets = list(ids)
    if targets: targets = targets[offset % len(targets):] + targets[:offset % len(targets)]
    out: list[dict] = []
    reducers = vector_ops or ["vec_avg"]
    for expr in expressions:
        used = gen._fields_in(expr, set(ids))
        for old in used:
            for new in targets:
                if new == old: continue
                old_type, new_type = ids.get(old, "MATRIX"), ids.get(new, "MATRIX")
                if old_type == "VECTOR" and new_type != "VECTOR": continue
                replacements = [new] if old_type == new_type else [f"{op}({new})" for op in reducers]
                for replacement in replacements:
                    child = _replace_word(expr, old, replacement)
                    out.append({"expression": child, "parent": expr,
                                "mutation": f"field {old}→{replacement} (selected pool)"})
    return out


def _coverage_population(expressions: list[str], fields: list[dict], size: int, offset: int = 0,
                         vector_ops: list[str] | None = None) -> list[dict]:
    """Build a population that covers selected fields before adding redundant seed shapes."""
    ids = {str(f.get("id")): str(f.get("type") or "MATRIX").upper() for f in fields if f.get("id")}
    targets = list(ids)
    if targets: targets = targets[offset % len(targets):] + targets[:offset % len(targets)]
    population: list[dict] = []
    seen: set[str] = set()
    for index, target in enumerate(targets):
        for seed in expressions[index % len(expressions):] + expressions[:index % len(expressions)]:
            used = gen._fields_in(seed, set(ids))
            if not used: continue
            if target in used:
                child, mutation = seed, "seed selected for field coverage"
            else:
                old = next((x for x in used if ids.get(x) != "VECTOR" or ids[target] == "VECTOR"), None)
                if not old: continue
                reducers = vector_ops or ["vec_avg"]
                replacement = target if ids.get(old) == ids[target] else f"{reducers[index % len(reducers)]}({target})"
                child, mutation = _replace_word(seed, old, replacement), f"field {old}→{replacement} (selected pool)"
            if child not in seen:
                population.append({"expression": child, "parent": "" if child == seed else seed, "mutation": mutation})
                seen.add(child)
                break
        if len(population) >= size: return population
    for seed in expressions:
        if seed not in seen:
            population.append({"expression": seed, "parent": "", "mutation": "seed"})
            seen.add(seed)
        if len(population) >= size: return population
    for variant in _field_variants(expressions, fields, offset, vector_ops):
        if variant["expression"] not in seen:
            population.append(variant); seen.add(variant["expression"])
        if len(population) >= size: break
    return population


def _systematic_variants(expressions: list[str], fields: list[dict], limit: int = 1000,
                         vector_ops: list[str] | None = None, windows: list[int] | None = None) -> list[dict]:
    """Enumerate useful one-step mutations before relying on random sampling.

    This keeps a one-seed study from collapsing when random mutation repeatedly selects an
    unavailable operation.  The caller validates every returned expression, so this function can
    generate broadly while remaining safe for BRAIN.
    """
    out: list[dict] = []; seen = set(expressions)
    def add(expr: str, parent: str, mutation: str):
        if expr and expr not in seen and len(out) < limit:
            seen.add(expr); out.append({"expression": expr, "parent": parent, "mutation": mutation})
    bases = list(expressions)
    horizon_values = windows or WINDOWS
    field_rows = _field_variants(expressions, fields, vector_ops=vector_ops)
    for row in field_rows:
        add(row["expression"], row["parent"], row["mutation"])
    bases += [x["expression"] for x in field_rows]
    for base in bases:
        for match in list(re.finditer(r"(?<![\w.])(?:2|3|4|5|10|20|40|60|90|120|180|252)(?![\w.])", base)):
            for window in horizon_values:
                if str(window) != match.group():
                    add(base[:match.start()] + str(window) + base[match.end():], base,
                        f"horizon {match.group()}→{window}")
        for old in gen._operators_in(base):
            for new in OP_ALTERNATIVES.get(old, []):
                add(re.sub(r"(?<![\w.])" + re.escape(old) + r"(?=\s*\()", new, base, count=1),
                    base, f"operator {old}→{new}")
        for old in GROUPS:
            if re.search(r"(?<![\w.])" + old + r"(?![\w])", base):
                for new in GROUPS:
                    if new != old: add(_replace_word(base, old, new), base, f"group {old}→{new}")
        add(f"-({base})", base, "sign inversion")
        for wrapper in ("rank", "zscore", "scale"):
            add(f"{wrapper}({base})", base, f"normalize with {wrapper}")
        for op in ("ts_mean", "ts_median"):
            for window in (5, 20, 60, 120, 252):
                add(f"{op}({base}, {window})", base, f"smooth with {op} over {window}")
        for op in ("ts_delta", "ts_av_diff"):
            for window in (5, 20, 60, 120, 252):
                add(f"{op}({base}, {window})", base, f"difference with {op} over {window}")
        try:
            root = V.parse(base)
            if isinstance(root, V.Call):
                positional = [x for x in root.args if not isinstance(x, V.KwArg)]
                if positional: add(_serialize(positional[0]), base, f"simplify by removing {root.name}")
        except Exception: pass
        if len(out) >= limit: break
    return out


def _build_unique_population(parents: list[str], fields: list[dict], size: int, offset: int,
                             evaluated: set[str], max_ops: int, categories: dict,
                             direction: dict, rng: random.Random) -> list[dict]:
    """Fill a generation with validated, unseen and structurally distinct expressions."""
    allowed = set(direction.get("allowed_mutations", MUTATION_METHODS))
    vector_ops = _vector_reducers(direction.get("operator_atlas", []))
    if "field" in allowed:
        coverage_size = min(size, max(len(parents), min(len(fields), max(2, math.ceil(size / 3)))))
        raw = _coverage_population(parents, fields, coverage_size, offset, vector_ops)
    else:
        raw = [{"expression": x, "parent": "", "mutation": "seed"} for x in parents]
    systematic_fields = fields
    if "field" not in allowed:
        used_ids = {fid for expr in parents for fid in gen._fields_in(expr, {f.get("id") for f in fields})}
        systematic_fields = [f for f in fields if f.get("id") in used_ids]
    systematic = _systematic_variants(parents, systematic_fields, max(size * 30, 300), vector_ops,
        direction.get("windows") or WINDOWS)
    atlas = direction.get("operator_atlas") or []
    if "atlas" in allowed and atlas:
        atlas_rows = _atlas_variants(parents, atlas, direction.get("windows") or WINDOWS,
            max(size * 30, 900))
        atlas_buckets: dict[str, list[dict]] = {}
        for row in atlas_rows:
            family = row["mutation"].split(":", 1)[0]
            atlas_buckets.setdefault(family, []).append(row)
        diverse_atlas: list[dict] = []
        while any(atlas_buckets.values()):
            for family in sorted(atlas_buckets):
                if atlas_buckets[family]: diverse_atlas.append(atlas_buckets[family].pop(0))
        atlas_rows = diverse_atlas
        if atlas_rows:
            pivot = offset % len(atlas_rows); atlas_rows = atlas_rows[pivot:] + atlas_rows[:pivot]
        systematic.extend(atlas_rows)
    if "parameter" in allowed and atlas:
        systematic.extend(_parameter_variants(parents, atlas, max(size * 20, 200)))
    def method(row):
        text = row["mutation"]
        if text.startswith("field "): return "field"
        if text.startswith("horizon "): return "horizon"
        if text.startswith("operator "): return "operator"
        if text.startswith("atlas "): return "atlas"
        if text.startswith("parameter "): return "parameter"
        if text.startswith("group "): return "group"
        if text.startswith("sign "): return "sign"
        if text.startswith("normalize "): return "normalize"
        if text.startswith("smooth "): return "smooth"
        if text.startswith("difference "): return "difference"
        if text.startswith("simplify "): return "simplify"
        return "seed"
    systematic = [x for x in systematic if method(x) == "seed" or method(x) in allowed]
    if "crossover" in allowed and len(parents) > 1:
        for i, left in enumerate(parents):
            for right in parents[i + 1:]:
                for seed in range(3):
                    child,mutation=_typed_crossover(left,right,fields,random.Random(offset+i*31+seed),direction)
                    if child!=left: systematic.append({"expression":child,"parent":left,"mutation":mutation})
    # Interleave method families. A large selected field pool must not crowd every
    # structural method out of the candidate target.
    buckets: dict[str, list[dict]] = {}
    for row in systematic: buckets.setdefault(method(row) if not row["mutation"].startswith("crossover") else "crossover", []).append(row)
    ordered: list[dict] = []
    while any(buckets.values()):
        for name in direction.get("allowed_mutations", list(MUTATION_METHODS)):
            quota = 4 if name == "atlas" else 2 if name in {"operator", "parameter"} else 1
            for _ in range(quota):
                if buckets.get(name): ordered.append(buckets[name].pop(0))
        if buckets.get("seed"): ordered.append(buckets["seed"].pop(0))
    raw.extend(ordered)
    diagnostics = candidate_diagnostics(raw, fields, max_ops, categories, direction)
    valid = diagnostics["accepted"]
    ledger = direction.setdefault("rejection_ledger", [])
    ledger.extend(diagnostics["rejected"][:2000])
    chosen, seen = [], {expression_hash(x) for x in evaluated}
    for row in valid:
        key = expression_hash(row["expression"])
        if key not in seen:
            row["expression"] = canonical(row["expression"]); chosen.append(row); seen.add(key)
        if len(chosen) >= size: return chosen
    attempts = 0
    frontier = [x["expression"] for x in valid] or list(parents)
    while len(chosen) < size and attempts < size * 100 and frontier:
        attempts += 1
        parent = rng.choice(frontier); mate = rng.choice(frontier)
        child, mutation = _mutate(parent, fields, rng, mate, direction)
        try: key = expression_hash(child)
        except Exception: continue
        if key in seen: continue
        row = {"expression": child, "parent": parent, "mutation": mutation}
        detail = candidate_diagnostics([row], fields, max_ops, categories, direction)
        checked = detail["accepted"]
        ledger.extend(detail["rejected"])
        if checked:
            checked[0]["expression"] = canonical(child)
            chosen.append(checked[0]); frontier.append(child); seen.add(key)
    return chosen


def _rejection_reason(expression: str, verdict: dict, fields: list, categories: dict | None,
                      direction: dict | None) -> str:
    """Return one stable, user-facing reason for a discarded genetic candidate."""
    issues = [str(x).lower() for x in verdict.get("issues", [])]
    joined = " ".join(issues)
    if "parse" in joined or "syntax" in joined or "parenthes" in joined: return "syntax"
    if "keyword" in joined: return "missing or invalid keyword"
    if "argument" in joined or "arity" in joined or "parameter" in joined: return "arity"
    if "vector" in joined or "matrix" in joined or "type" in joined: return "datatype"
    if "operator" in joined: return "operator"
    ids = {f.get("id") for f in fields}
    used = set(gen._fields_in(expression, ids))
    max_fields = int((direction or {}).get("max_fields_per_expression", 2))
    if not used or len(used) > max_fields: return "field count"
    if categories and len({categories.get(x) for x in used if categories.get(x)}) > 2:
        return "category limit"
    if _structurally_redundant(expression): return "duplication or redundant structure"
    return "validation"


def candidate_diagnostics(candidates: list[dict], fields: list, max_ops: int,
                          categories: dict | None = None, direction: dict | None = None) -> dict:
    """Validate candidates while preserving an auditable rejection ledger."""
    if not candidates: return {"accepted": [], "rejected": [], "counts": {}}
    multi = any(len(set(gen._fields_in(c["expression"], {f.get("id") for f in fields}))) > 1 for c in candidates)
    checked = gen.validate_expressions([c["expression"] for c in candidates], fields, max_ops, multi)
    accepted, rejected, counts = [], [], {}
    for candidate, verdict in zip(candidates, checked["results"]):
        reason = _rejection_reason(candidate["expression"], verdict, fields, categories, direction)
        valid = bool(verdict.get("ok")) and reason not in {"field count", "category limit", "duplication or redundant structure"}
        if valid:
            accepted.append(candidate)
        else:
            counts[reason] = counts.get(reason, 0) + 1
            rejected.append({**candidate, "reason": reason, "issues": verdict.get("issues", [])})
    return {"accepted": accepted, "rejected": rejected, "counts": counts}


def _valid_candidates(candidates: list[dict], fields: list, max_ops: int, categories: dict | None = None,
                      direction: dict | None = None) -> list[dict]:
    return candidate_diagnostics(candidates, fields, max_ops, categories, direction)["accepted"]


def _structurally_redundant(expression: str) -> bool:
    """Reject algebraic/idempotent shapes that pass syntax checks but add no information."""
    try: root = V.parse(expression)
    except Exception: return True
    stack = [root]
    idempotent = {"rank", "zscore", "scale"}
    while stack:
        node = stack.pop()
        if isinstance(node, V.Call):
            pos = [x for x in node.args if not isinstance(x, V.KwArg)]
            if node.name in idempotent and pos and isinstance(pos[0], V.Call) and pos[0].name == node.name:
                return True
            if node.name in {"add", "subtract", "multiply", "divide"} and len(pos) >= 2 and repr(pos[0]) == repr(pos[1]):
                return True
            stack.extend(node.args)
        elif isinstance(node, V.KwArg): stack.append(node.value)
        elif isinstance(node, V.Unary): stack.append(node.operand)
        elif isinstance(node, V.BinOp):
            if node.op in {"-", "/"} and repr(node.left) == repr(node.right): return True
            stack.extend([node.left, node.right])
        elif isinstance(node, V.Seq): stack.extend(node.statements)
    return False


def _complexity(expression: str) -> int:
    try: return V._count_calls(V.parse(expression), ignore_prefixes=("vec_",))
    except Exception: return 999


def _aggregate(rows: list[dict], expr: str, parent: str, mutation: str) -> dict:
    rr = [r for r in rows if r.get("expr") == expr]
    def vals(k, absolute=False): return [(abs(float(r[k])) if absolute else float(r[k])) for r in rr if r.get(k) is not None]
    mean = lambda xs: sum(xs) / len(xs) if xs else 0.0
    sharpe, fitness = vals("sharpe"), vals("fitness")
    turnover, returns, margin, drawdown = vals("turnover", True), vals("returns"), vals("margin"), vals("drawdown", True)
    corr = vals("prod_corr", True) + vals("self_corr", True)
    complexity = _complexity(expr)
    stability = 1.0 / (1.0 + (max(fitness) - min(fitness) if len(fitness) > 1 else 0.0))
    return {"expression": expr, "parent": parent, "mutation": mutation,
            "sharpe": mean(sharpe), "fitness": mean(fitness), "turnover": mean(turnover),
            "returns": mean(returns), "margin": mean(margin), "drawdown": mean(drawdown), "stability": stability,
            "correlation": max(corr) if corr else 0.0,
            "complexity": complexity, "passed_configs": sum(1 for r in rr if r.get("passed")),
            "configs": len(rr), "alpha_ids": [r.get("alpha_id") for r in rr if r.get("alpha_id")]}


def _novelty(expr: str, population: list[dict]) -> float:
    """Alpha-DNA novelty, normalized to [0, 1) for multi-objective selection.

    Earlier builds compared only operator/identifier sets, which treated very different AST topology
    as identical. DNA distance preserves topology plus concrete operator/field identity while staying
    separate from measured fitness.
    """
    try:
        vector = build_alpha_dna(expr)[1]
        refs = [build_alpha_dna(x["expression"])[1] for x in population if x.get("expression") != expr]
        raw = dna_diversity.novelty_score(vector, refs, k=5)
        if raw is None:
            return 1.0
        return float(raw) / (1.0 + float(raw))
    except Exception:
        a = set(gen._operators_in(expr) + gen._leaf_idents(expr))
        others = [set(gen._operators_in(x["expression"]) + gen._leaf_idents(x["expression"])) for x in population if x.get("expression") != expr]
        if not others: return 1.0
        sims = [len(a & b) / max(1, len(a | b)) for b in others]
        return 1.0 - max(sims)


def _attach_regime_evidence(item: dict, protocol: dict, source: dict | None = None) -> dict:
    """Attach existing independent-regime evidence without making any BRAIN/PnL call."""
    policy = str(protocol.get("regime_policy") or "observe").lower()
    region = str(protocol.get("region") or "")
    if policy == "off" or not region:
        return item
    if source is None:
        try:
            source = market_regimes.active_series(region=region, instrument=str(protocol.get("instrument") or "EQUITY"))
        except Exception:
            source = None
    if not source:
        item["market_regime_evidence"] = {"status": "unavailable", "reason": "no active independent benchmark source"}
        return item
    try:
        fp = core_candidate_fingerprint(str(item.get("expression") or ""))
        evidence = market_regimes.candidate_profile(fp, region=str(protocol.get("region") or ""),
                                                    instrument=str(protocol.get("instrument") or "EQUITY"), source=source)
    except Exception as exc:
        evidence = {"status": "unknown", "reason": str(exc), "source": source}
    item["market_regime_evidence"] = {k:v for k,v in evidence.items() if k not in {"value"}}
    item["market_regime_profile"] = dict(evidence.get("profile") or {}) if evidence.get("status") == "available" else {}
    return item


def _regime_pair_complementarity(a: dict, b: dict) -> float | None:
    if not a or not b:
        return None
    out = market_regimes.regime_complementarity({"a": a, "b": b})
    if not out.get("available"):
        return None
    return float(out.get("mean_regime_complementarity"))


def _regime_preserving_selection(prepared: list[dict], base: list[dict], n: int, protocol: dict, source: dict | None) -> tuple[list[dict], dict]:
    """Preserve already-measured regime-complementary parents without inventing missing evidence.

    This layer never triggers new PnL calls.  Unknown candidates remain eligible through the base
    quality/DNA selector; only candidates with evidence from the active independent benchmark can
    receive a regime-complementarity preservation slot.
    """
    policy = str(protocol.get("regime_policy") or "observe").lower()
    if policy not in {"off", "observe", "balanced", "complementary"}:
        policy = "observe"
    requested = max(0.0, min(1.0, float(protocol.get("regime_pressure", 0.30) or 0.0)))
    effective = 0.0 if policy in {"off", "observe"} else (max(0.60, requested) if policy == "complementary" else min(0.60, requested))
    measured = [x for x in prepared if (x.get("market_regime_profile") or {})]
    labels = sorted({k for x in measured for k in (x.get("market_regime_profile") or {})})
    meta = {"policy": policy, "requested_pressure": requested, "effective_pressure": effective,
            "active_source": source or {"status": "unavailable"}, "measured_candidates": len(measured),
            "unknown_candidates": max(0, len(prepared)-len(measured)), "regime_labels": labels,
            "regime_preserved": 0, "note": "Regime preservation uses only previously measured independent-benchmark evidence; unknown evidence is never treated as poor performance."}
    if effective <= 0 or len(measured) < 2 or n <= 1:
        return base[:n], meta
    slots = min(len(measured), n, max(1, int(round(n * effective))))
    qualities = [float(x.get("_research_quality", 0.0) or 0.0) for x in measured]
    qmin, qmax = min(qualities), max(qualities)
    def qnorm(x):
        q = float(x.get("_research_quality", 0.0) or 0.0)
        return 1.0 if qmax <= qmin else (q-qmin)/(qmax-qmin)
    denom = max(1, len(labels))
    chosen: list[dict] = []
    remaining = list(measured)
    while remaining and len(chosen) < slots:
        best = None; best_score = -1e18
        for item in remaining:
            profile = item.get("market_regime_profile") or {}
            coverage = len(profile)/denom
            if not chosen:
                comp = 0.5
            else:
                vals = [_regime_pair_complementarity(profile, x.get("market_regime_profile") or {}) for x in chosen]
                vals = [v for v in vals if v is not None]
                comp = (sum(vals)/len(vals)) if vals else 0.5
            regime_term = 0.70*comp + 0.30*coverage
            score = (1.0-effective)*qnorm(item) + effective*regime_term
            if score > best_score or (score == best_score and str(item.get("expression")) < str((best or {}).get("expression"))):
                best, best_score = item, score
        chosen.append(best); remaining.remove(best)
    out=[]; seen=set()
    for item in chosen + base:
        expr=item.get("expression")
        if expr in seen: continue
        seen.add(expr); out.append(item)
        if len(out) >= n: break
    meta["regime_preserved"] = len(chosen)
    meta["selected_with_regime_evidence"] = sum(1 for x in out if x.get("market_regime_profile"))
    return out, meta


def _diversity_policy(protocol: dict, population: list[dict]) -> tuple[str, float, dict]:
    policy = str(protocol.get("diversity_policy") or "balanced").lower()
    if policy not in {"performance", "balanced", "novelty"}:
        policy = "balanced"
    requested = max(0.0, min(1.0, float(protocol.get("novelty_pressure", 0.35) or 0.0)))
    try:
        report = dna_diversity.diversity_report([x["expression"] for x in population])
    except Exception:
        report = {"count": len(population), "family_concentration": 0.0, "unique_families": 0}
    concentration = float(report.get("family_concentration", 0.0) or 0.0)
    if policy == "performance":
        effective = 0.0
    elif policy == "novelty":
        effective = max(0.65, requested)
    else:
        # Increase exploration only when one structural family is taking over. This is deliberately
        # bounded: diversity preserves options; it never replaces evidence as the objective.
        effective = min(0.75, max(requested, requested + max(0.0, concentration - 0.45) * 0.8))
    return policy, effective, report


def _select_research_parents(rows: list[dict], n: int, protocol: dict) -> tuple[list[dict], dict]:
    if not rows or n <= 0:
        return [], {"policy": str(protocol.get("diversity_policy") or "balanced"), "effective_pressure": 0.0}
    policy, pressure, report = _diversity_policy(protocol, rows)
    regime_source = None
    regime_region = str(protocol.get("region") or "")
    if regime_region and str(protocol.get("regime_policy") or "observe").lower() != "off":
        try:
            regime_source = market_regimes.active_series(region=regime_region,
                                                         instrument=str(protocol.get("instrument") or "EQUITY"))
        except Exception:
            regime_source = None
    prepared = []
    for row in rows:
        item = dict(row)
        try:
            item["_dna_vector"] = build_alpha_dna(item["expression"])[1]
        except Exception:
            item["_dna_vector"] = xrepo.structural_features(item["expression"])[1]
        rank = max(0, int(item.get("pareto_rank", 999)))
        fit = float(item.get("fitness", 0.0) or 0.0)
        risk = float((item.get("memory") or {}).get("risk", 0.0) or 0.0)
        memory_mode = str(protocol.get("memory_policy") or "adaptive").lower()
        risk_penalty = 0.0 if memory_mode == "observe" else 0.25 * risk
        item["_research_quality"] = 1.0 / (1.0 + rank) + 0.05 * fit - risk_penalty
        _attach_regime_evidence(item, protocol, regime_source)
        prepared.append(item)
    base = dna_diversity.select_hybrid(prepared, min(n, len(prepared)),
        score_key="_research_quality", vector_key="_dna_vector", diversity_weight=pressure)
    picked, regime_meta = _regime_preserving_selection(prepared, base, min(n, len(prepared)), protocol, regime_source)
    for item in picked:
        item.pop("_dna_vector", None); item.pop("_research_quality", None)
    meta = {"policy": policy, "requested_pressure": float(protocol.get("novelty_pressure", 0.35) or 0.0),
            "effective_pressure": pressure, "family_concentration": report.get("family_concentration", 0.0),
            "unique_families": report.get("unique_families", 0), "population": report.get("count", len(rows)),
            "regime": regime_meta}
    return picked, meta


def _dominates(a: dict, b: dict) -> bool:
    maximize = ("sharpe", "fitness", "returns", "margin", "stability", "novelty")
    minimize = ("turnover", "drawdown", "correlation", "complexity")
    no_worse = all(a[k] >= b[k] for k in maximize) and all(a[k] <= b[k] for k in minimize)
    better = any(a[k] > b[k] for k in maximize) or any(a[k] < b[k] for k in minimize)
    return no_worse and better


def _pareto(pop: list[dict]) -> list[dict]:
    """True Pareto sorting with diversity-preserving NSGA selection.

    NSGA-II crowding is used for ordinary objectives; NSGA-III reference-point niching is
    used when the archive is large enough for many-objective selection.  `selection_score`
    remains for backwards-compatible UI sorting but is now a transparent diversity score.
    """
    if not pop: return []
    objectives = [("fitness", True), ("sharpe", True), ("stability", True), ("novelty", True),
                  ("turnover", False), ("drawdown", False), ("correlation", False), ("complexity", False)]
    ranked = nsga3_select(pop, len(pop), objectives, divisions=3) if len(pop) >= 24 else nsga2_select(pop, len(pop), objectives)
    for row in ranked:
        cd = row.get("crowding_distance", 0.0)
        # NSGA-II uses +inf internally for boundary points. FastAPI/Starlette correctly rejects
        # non-finite JSON numbers, so normalize the API/checkpoint representation while preserving
        # boundary priority through the same large finite sentinel used by selection_score.
        try:
            finite_cd = float(cd or 0.0)
        except (TypeError, ValueError):
            finite_cd = 0.0
        if not math.isfinite(finite_cd):
            finite_cd = 1e9
        row["crowding_distance"] = finite_cd
        row["selection_score"] = finite_cd
    return sorted(ranked, key=lambda x: (x.get("pareto_rank", 999), -x.get("selection_score", 0.0), -float(x.get("fitness", 0.0))))


def _save_generation(run_id: int, generation: int, pop: list[dict], survivors: set[str]):
    with SessionLocal() as db:
        db.execute(delete(M.EvolutionIndividual).where(
            M.EvolutionIndividual.run_id == run_id,
            M.EvolutionIndividual.generation == generation))
        for x in pop:
            db.add(M.EvolutionIndividual(run_id=run_id, generation=generation, expression=x["expression"],
                    parent_expression=x.get("parent", ""), mutation=x.get("mutation", ""),
                    metrics_json=json.dumps(_json_safe(x), allow_nan=False), pareto_rank=x.get("pareto_rank", 999),
                    survived=x["expression"] in survivors))
        db.commit()


def _genetic_settings(candidate: dict, protocol: dict, lineage: dict, ordinal: int) -> dict:
    """Choose a reproducible settings gene for an expression descendant.

    The first generation deliberately covers the available settings space. Later
    descendants inherit their parent's settings and mutate one gene, so selection
    can carry a useful configuration forward without exposing a settings maze in UI.
    """
    direction = protocol.get("direction") or {}
    universes = list(protocol.get("universes") or [protocol.get("universe", "TOP3000")])
    neutralizations = _evolution_neutralizations(protocol)
    if not neutralizations:
        raise RuntimeError("Evolution requires at least one neutralization other than NONE.")
    decays = list(direction.get("decay_values") or [protocol.get("decay", 4)])
    truncations = list(direction.get("truncation_values") or [protocol.get("truncation", .08)])
    parent = lineage.get(candidate.get("parent") or "", {}).get("settings")
    if parent:
        settings = dict(parent)
        if str(settings.get("neutralization") or "").upper() == "NONE" or settings.get("neutralization") not in neutralizations:
            settings["neutralization"] = _balanced_neutralization(neutralizations, ordinal, int(protocol.get("random_seed", 0) or 0))
        gene = ordinal % 4
        pools = [universes, neutralizations, decays, truncations]
        names = ["universe", "neutralization", "decay", "truncation"]
        pool = pools[gene]
        current = settings.get(names[gene])
        choices = [x for x in pool if x != current]
        if choices: settings[names[gene]] = choices[(ordinal // 4) % len(choices)]
        return settings
    return {"universe": universes[ordinal % len(universes)],
            "neutralization": _balanced_neutralization(neutralizations, ordinal, int(protocol.get("random_seed", 0) or 0)),
            "decay": decays[(ordinal * 3 + ordinal // 5) % len(decays)],
            "truncation": truncations[(ordinal * 5 + ordinal // 7) % len(truncations)]}



def _adaptive_candidates(parents: list[str], fields: list[dict], wanted: int, evaluated: set[str],
                         max_ops: int, categories: dict, direction: dict, archive: dict[str,dict],
                         rng: random.Random, bandit: ThompsonBandit, generation: int, *,
                         search_profile: str = "live", telemetry: dict | None = None) -> list[dict]:
    """Portfolio-search proposal layer.

    ``preview`` is deliberately bounded: it has no observed performance evidence yet, so deep
    local search is wasted CPU and can make a request for 120 visible candidates imply thousands
    of hidden mutations. ``live`` keeps the deeper settings because real BRAIN fitness can justify
    exploitation.  ``telemetry`` exposes the hidden proposal work to the UI/tests.
    """
    if wanted <= 0:return []
    profile=str(search_profile or "live").lower()
    preview_mode=profile=="preview"
    fast_live=profile in {"fast", "live_fast"}
    balanced_live=profile in {"balanced", "live_balanced"}
    stats=telemetry if telemetry is not None else {}
    stats.setdefault("proposal_attempts",0);stats.setdefault("neighbor_expansions",0)
    stats.setdefault("strategy_attempts",{});stats.setdefault("accepted",0);stats.setdefault("fallback_accepted",0)
    # Fit a conservative surrogate only on actually observed fitness.
    model=EnsembleSurrogate(members=3 if preview_mode else (5 if fast_live else 7),
                            k=3 if preview_mode or fast_live else 5,seed=rng.randrange(1_000_000))
    train=[]
    for expr,row in archive.items():
        if row.get("fitness") is not None:
            train.append((xrepo.structural_features(expr)[1],float(row.get("fitness") or 0.0)))
    if train:model.fit([x for x,_ in train],[y for _,y in train])
    archive_rows=list(archive.values())
    score_cache:dict[str,float]={}
    def score_expr(expr:str)->float:
        key=expression_hash(expr)
        if key in score_cache:return score_cache[key]
        vec=xrepo.structural_features(expr)[1]
        if train:score=model.ucb(vec,beta=1.25)
        else:score=_novelty(expr,archive_rows) - .02*_complexity(expr) if archive_rows else -.02*_complexity(expr)
        score_cache[key]=float(score);return float(score)
    neighbor_cache:dict[str,list[str]]={}
    neighbor_width=4 if preview_mode else (5 if fast_live else (6 if balanced_live else 8))
    def neighbors(expr:str):
        key=expression_hash(expr)
        if key in neighbor_cache:return neighbor_cache[key]
        out=[]
        for _ in range(neighbor_width):
            stats["neighbor_expansions"]+=1
            mate=rng.choice(parents) if parents else expr
            child,_mutation=_mutate(expr,fields,rng,mate,direction)
            if child!=expr:out.append(child)
        rows=list(dict.fromkeys(out));neighbor_cache[key]=rows;return rows
    arms=["typed_gp","beam","hill","anneal","tabu","mcts"]
    rows=[];seen={expression_hash(x) for x in evaluated}
    # Preview gets a hard hidden-work ceiling.  Live search intentionally gets a larger budget.
    max_attempts=max(wanted, wanted*(8 if preview_mode else (10 if fast_live else (14 if balanced_live else 20))))
    attempts=0
    while len(rows)<wanted and attempts<max_attempts:
        attempts+=1;stats["proposal_attempts"]+=1;arm=bandit.choose();parent=rng.choice(parents)
        stats["strategy_attempts"][arm]=int(stats["strategy_attempts"].get(arm,0))+1
        try:
            if arm=="typed_gp":
                child,mutation=_mutate(parent,fields,rng,rng.choice(parents),direction)
            elif arm=="beam":
                width = 2 if preview_mode else (3 if fast_live else 4)
                depth = 1 if preview_mode or fast_live else 2
                opts=beam_search(parent,neighbors,score_expr,width=width,depth=depth)
                child=max(opts,key=score_expr) if opts else parent;mutation="beam search"
            elif arm=="hill":
                steps = 2 if preview_mode else (3 if fast_live else (4 if balanced_live else 6))
                child=hill_climb(parent,neighbors,score_expr,steps=steps);mutation="hill climb"
            elif arm=="anneal":
                steps = 4 if preview_mode else (8 if fast_live else (11 if balanced_live else 15))
                child=simulated_annealing(parent,neighbors,score_expr,steps=steps,
                                          temp=.55 if preview_mode else .7,cooling=.82 if preview_mode else .9,rng=rng)
                mutation="simulated annealing"
            elif arm=="tabu":
                steps = 3 if preview_mode else (5 if fast_live else (7 if balanced_live else 10))
                tenure = 2 if preview_mode else (3 if fast_live else 5)
                child=tabu_search(parent,neighbors,score_expr,steps=steps,tenure=tenure);mutation="tabu search"
            else:
                iterations = 5 if preview_mode else (8 if fast_live else (12 if balanced_live else 18))
                max_depth = 4 if preview_mode else (8 if fast_live else (12 if balanced_live else 16))
                child=monte_carlo_tree_search(parent,neighbors,score_expr,iterations=iterations,
                    exploration=1.0 if preview_mode else 1.1,rng=rng,max_depth=max_depth);mutation="MCTS"
            child=canonical(child);key=expression_hash(child)
        except Exception:
            continue
        if child==parent or key in seen:continue
        detail=candidate_diagnostics([{"expression":child,"parent":parent,"mutation":mutation,"strategy":arm,
                                       "birth_generation":generation}],fields,max_ops,categories,direction)
        direction.setdefault("rejection_ledger",[]).extend(detail["rejected"])
        if detail["accepted"]:
            row=detail["accepted"][0];row["strategy"]=arm;row["birth_generation"]=generation
            rows.append(row);seen.add(key);stats["accepted"]+=1
    # Deterministic systematic GP fills holes. Preview limits fallback construction to the exact
    # missing count and therefore never expands another deep local-search tree just to fill output.
    if len(rows)<wanted:
        missing=wanted-len(rows)
        fallback=_build_unique_population(parents,fields,missing,generation*max(1,wanted),
                                          evaluated | set(r["expression"] for r in rows),
                                          max_ops,categories,direction,rng)
        for r in fallback:
            r["strategy"]="typed_gp";r["birth_generation"]=generation;rows.append(r)
            stats["fallback_accepted"]+=1
    return rows[:wanted]

def observations(protocol, trials):
    """Only measured, ordered, exact evaluations from this run enter TPE."""
    direction = protocol.get("direction") or {}
    domains = {"universe": protocol.get("universes") or [protocol.get("universe")],
               "decay": direction.get("decay_values") or [protocol.get("decay", 4)],
               "truncation": direction.get("truncation_values") or [protocol.get("truncation", .08)],
               "neutralization": _evolution_neutralizations(protocol)}
    for row in trials:
        values, score = row.get("settings") or {}, row.get("fitness")
        if (row.get("status") == "done" and row.get("alpha_id") and row.get("expression")
                and not row.get("error") and type(score) in (float,int) and math.isfinite(score)
                and all(values.get(k) in pool for k,pool in domains.items())):
            yield values, score


def proposals(protocol, trials, count, seed):
    direction = protocol.get("direction") or {}
    space = {"universe": protocol.get("universes") or [protocol.get("universe","TOP3000")],
             "decay": direction.get("decay_values") or [protocol.get("decay",4)],
             "truncation": direction.get("truncation_values") or [protocol.get("truncation",.08)]}
    tpe = TPEOptimizer(space, seed=seed)
    for st, score in observations(protocol, trials):
        tpe.observe(st, score)
    neuts = _evolution_neutralizations(protocol)
    if not neuts:
        raise ValueError("Missing neutralization")
    groups = []
    limit = {"fast":1, "balanced":2, "deep":count}[protocol.get("speed_profile","fast")]
    for i in range(min(count, limit)):
        st = tpe.suggest()
        st["neutralization"] = neuts[(seed+i) % len(neuts)]
        groups.append(dict(settings=st, observations=len(tpe.history),
                           mode="explore" if tpe.exploring else "exploit"))
    return [dict(groups[i % limit]) for i in range(count)]


def _live_settings_batch(protocol, archive, count, seed):
    return [row["settings"] for row in proposals(protocol, archive.values(), count, seed)]


def dispatch_simulation_batch(transport, batch, *, dispatch: DispatchContext):
    """Guard the study transport's one-shot submit before handing its receipt to polling."""
    if transport.scope.account != dispatch.scope.account_id:
        raise JobCenterError("AUTH_REQUIRED", "The Evolution attempt belongs to another account.")
    payloads = [transport.payload(trial) for trial in batch]
    payload = payloads if len(payloads) > 1 else payloads[0]

    def post_once():
        # EvolutionTransport returns a validated simulation ID from Location.
        receipt_id = transport.submit(batch)
        return {"location": f"/simulations/{receipt_id}"} if receipt_id else {}

    result = dispatch.send("EVOLUTION", payload, post_once)
    return result["location"].rsplit("/", 1)[-1]


def run_evolution(*, run_id: int, protocol: dict, progress, should_cancel) -> dict:
    """Run a deterministic search with pilot evaluation and preset-based promotion."""
    protocol = dict(protocol)
    protocol["neutralizations"] = _evolution_neutralizations(protocol)
    if not protocol["neutralizations"]:
        raise RuntimeError("Evolution requires at least one neutralization other than NONE.")
    random_seed = int(protocol.get("random_seed", run_id))
    rng = random.Random(random_seed)
    saved: dict = {}
    with SessionLocal() as db:
        row = db.get(M.EvolutionRun, run_id)
        if row:
            try: saved = json.loads(row.result_json or "{}").get("checkpoint", {})
            except (TypeError, ValueError): saved = {}
            row.status = "running"; row.updated_at = time.time(); db.commit()

    fields = list(protocol["fields"]); max_ops = protocol["max_operators"]
    policy = protocol.get("catalog_policy", "selected")
    if policy != "selected":
        from app.catalog.service import compatible_fields
        expanded = {f.get("id"): f for f in fields}
        for base in list(fields):
            for field in compatible_fields(base.get("id"), protocol["instrument"], protocol["region"],
                    protocol["delay"], protocol["universes"][0], policy,
                    protocol.get("max_catalog_fields", 40)):
                expanded.setdefault(field["id"], field)
        fields = list(expanded.values())[:len(protocol["fields"]) + protocol.get("max_catalog_fields", 40)]

    categories = dict(protocol.get("categories") or {})
    categories.update({f["id"]: f.get("category", "") for f in fields if f.get("category")})
    protocol["categories"] = categories; protocol["effective_field_count"] = len(fields)
    memory_policy = str(protocol.get("memory_policy") or "adaptive").lower()
    if memory_policy not in {"observe", "adaptive", "avoid_failed"}: memory_policy = "adaptive"
    memory_min_evidence = max(1, int(protocol.get("memory_min_evidence", 3) or 3))
    memory_fail_threshold = max(0.0, min(1.0, float(protocol.get("memory_fail_threshold", .80) or .80)))
    memory_index = research_memory.failure_index(region=protocol.get("region", ""), delay=protocol.get("delay"),
        min_evidence=memory_min_evidence, fail_threshold=memory_fail_threshold)
    seeds = list(dict.fromkeys(e.strip() for e in protocol["expressions"] if e.strip()))
    checked = gen.validate_expressions(seeds, fields, max_ops, multi_field=True)
    max_fields = int((protocol.get("direction") or {}).get("max_fields_per_expression", 2))
    field_ids = {f.get("id") for f in fields}
    checked["results"] = [x for x in checked["results"]
        if 1 <= len(set(gen._fields_in(x["expr"], field_ids))) <= max_fields]
    seeds = [canonical(x["expr"]) for x in checked["results"] if x["ok"]]
    if not seeds:
        raise RuntimeError("None of the seed expressions passed validation with the selected fields.")

    pop_size = protocol["population_size"]; elite_n = min(protocol["elite_size"], pop_size)
    candidate_target = int(protocol.get("candidate_count", 30)); budget = int(protocol["max_evaluations"])
    universes = list(protocol["universes"]); neutralizations = list(protocol["neutralizations"])
    pilot_universe, pilot_neutralization = universes[0], neutralizations[0]
    evaluated: set[str] = set(saved.get("evaluated", [])); parents = saved.get("parents") or seeds
    used_budget = int(saved.get("used_budget", 0)); history: list[dict] = saved.get("history", [])
    archive: dict[str, dict] = saved.get("archive", {}); evidence: dict[str, list[dict]] = saved.get("evidence", {})
    lineage: dict[str, dict] = saved.get("lineage", {}); final: list[dict] = saved.get("final", [])
    start_generation = int(saved.get("next_generation", 0))
    if saved.get("rng_state"):
        rng.setstate(_tuple_tree(saved["rng_state"]))
    search_arms=["typed_gp","beam","hill","anneal","tabu","mcts"]
    bandit=ThompsonBandit(search_arms,state=saved.get("strategy_state") or {},seed=random_seed + 17)
    last_pilot_checkpoint: dict = {}
    guards = quality.BranchGuards("evolution", sessions=SessionLocal)
    preflight = saved.get("preflight", {})

    def save_pilot_checkpoint(next_generation: int, *, pending_generation: int | None = None,
                              pending_candidates: list[dict] | None = None,
                              pending_group_index: int = 0, pending_rows: list[dict] | None = None) -> None:
        payload = {"phase": "pilot", "next_generation": next_generation,
            "evaluated": sorted(evaluated), "parents": parents, "used_budget": used_budget,
            "history": history, "archive": archive, "evidence": evidence, "lineage": lineage,
            "final": final, "strategy_state": bandit.snapshot(), "rng_state": rng.getstate(),
            "preflight": preflight}
        if pending_generation is not None:
            payload.update({"pending_generation": int(pending_generation),
                "pending_candidates": pending_candidates or [],
                "pending_group_index": int(pending_group_index),
                "pending_rows": pending_rows or []})
        last_pilot_checkpoint.clear(); last_pilot_checkpoint.update(_json_safe(payload))
        _checkpoint(run_id, payload)

    def simulate(expressions: list[str], universe: str, neutralization: str,
                 decay: int | None = None, truncation: float | None = None,
                 status_prefix: str = "BRAIN evaluation", *, stage_id: str) -> list[dict]:
        nonlocal used_budget
        if not expressions: return []
        settings = dict(region=protocol["region"], instrument=protocol["instrument"], delay=protocol["delay"],
                        universe=universe, neutralization=neutralization, test_period="P0Y",
                        decay=protocol["decay"] if decay is None else decay,
                        truncation=protocol["truncation"] if truncation is None else truncation)
        candidates = [quality.candidate(f"evolution:{run_id}:{stage_id}:{expression_hash(expr)}",
                                        expr, settings) for expr in expressions]
        verdicts = guards.preflight(protocol["region"], candidates)
        preflight.update(verdicts)
        expressions = [row["expression"] for row in candidates
                       if verdicts.get(row["candidate_id"], {}).get("status") not in quality.BLOCKED]
        if not expressions:
            return []
        base_budget = used_budget
        def nested_progress(**kw):
            details = {k: kw[k] for k in ("batch_total", "batch_complete", "batch_active",
                       "batch_queued", "batch_failed", "longest_active_seconds",
                       "inflight_configs", "queued_configs", "worker_total", "worker_active",
                       "configs_succeeded", "configs_failed", "configs_retried", "configs_recovered",
                       "throughput_per_min", "avg_batch_seconds", "effective_batch_size",
                       "effective_concurrency", "resource_profile", "throttle_events", "wave_count") if k in kw}
            inner = str(kw.get("message") or "").strip()
            msg = status_prefix + (f" · {inner}" if inner else "")
            progress(total=budget, done=base_budget, message=msg,
                     phase=kw.get("phase") or "brain_poll", **details)
        result = sim.run_simulation(expressions=expressions, region=protocol["region"],
            delay=protocol["delay"], instrument=protocol["instrument"], universes=[universe],
            neutralizations=[neutralization], decay=protocol["decay"] if decay is None else decay,
            truncation=protocol["truncation"] if truncation is None else truncation,
            test_period="P0Y", pasteurization="ON", unit_handling="VERIFY", nan_handling="OFF",
            max_trade="OFF", visualization=False, concurrency=protocol["concurrency"], limit_of_multi=10,
            max_turnover=.70, min_sharpe=sim.gate_thresholds(protocol["delay"])["sharpe"],
            min_fitness=sim.gate_thresholds(protocol["delay"])["fitness"], max_corr=.70, tag="",
            winner_tag="", winner_color="GREEN", tag_winners_above=1.0,
            check_submission=protocol.get("correlation_checks", False), get_pnl=False, get_stats=False,
            reuse_cache=True, progress=nested_progress, should_cancel=should_cancel)
        used_budget += int(result.get("fresh_calls", result.get("configs", len(expressions))))
        return result.get("results", [])

    try:
        planned_population = list(protocol.get("planned_candidates") or [])
        planned_generations = min(50, max(protocol["generations"], math.ceil(candidate_target / pop_size)))
        for generation in range(start_generation, planned_generations):
            if should_cancel() or len(evaluated) >= candidate_target: break
            wanted = min(pop_size, candidate_target - len(evaluated))
            resuming_pending = int(saved.get("pending_generation", -1)) == generation and bool(saved.get("pending_candidates"))
            memory_meta = {"policy": memory_policy, "considered": 0, "selected": 0, "known": 0, "flagged": 0, "avoided": 0}
            if resuming_pending:
                candidates = [dict(x) for x in saved.get("pending_candidates", [])
                              if x.get("expression") not in evaluated][:wanted]
                memory_meta.update({"considered": len(candidates), "selected": len(candidates), "resumed": True})
            elif planned_population:
                pool = [dict(x) for x in planned_population
                    if int(x.get("generation", 1)) == generation + 1 and x["expression"] not in evaluated]
                candidates, memory_meta = research_memory.select_with_failure_memory(pool, wanted, index=memory_index, policy=memory_policy)
            else:
                live_profile = str(protocol.get("speed_profile") or (protocol.get("direction") or {}).get("live_search_profile") or "fast")
                proposal_wanted = wanted if memory_policy == "observe" or not memory_index else min(max(wanted * 2, wanted + 8), max(wanted, pop_size * 3))
                pool = _adaptive_candidates(parents, fields, proposal_wanted, evaluated, max_ops, categories,
                    protocol.get("direction") or {}, archive, rng, bandit, generation, search_profile=live_profile)
                pool = [c for c in pool if c["expression"] not in evaluated]
                candidates, memory_meta = research_memory.select_with_failure_memory(pool, wanted, index=memory_index, policy=memory_policy)
            candidates = [c for c in candidates if c["expression"] not in evaluated][:wanted]
            if not candidates: break
            # TPE learns useful settings jointly with expression search. Before enough history exists it explores uniformly.
            if not resuming_pending:
                settings_batch=_live_settings_batch(protocol,archive,len(candidates),random_seed + generation*1009)
                for index, candidate in enumerate(candidates):
                    candidate["settings"] = settings_batch[index] if index < len(settings_batch) else _genetic_settings(candidate, protocol, lineage, len(evaluated) + index)
            rejected_total = len((protocol.get("direction") or {}).get("rejection_ledger") or [])
            progress(total=budget, done=used_budget,
                message=f"Generation {generation + 1}/{planned_generations}: simulating {len(candidates)} accepted candidates",
                generation=generation + 1, generation_total=planned_generations,
                target_candidates=candidate_target, generated_candidates=len(evaluated) + len(candidates),
                accepted_candidates=len(candidates), rejected_candidates=rejected_total,
                simulated_candidates=len(evaluated))
            rows = list(saved.get("pending_rows", [])) if resuming_pending else []
            setting_groups: dict[tuple, list[str]] = {}
            for candidate in candidates:
                settings = candidate["settings"]
                key = (settings["universe"], settings["neutralization"], int(settings["decay"]), float(settings["truncation"]))
                setting_groups.setdefault(key, []).append(candidate["expression"])
            resume_group_index = int(saved.get("pending_group_index", 0)) if resuming_pending else 0
            # Persist the exact generated candidates/settings before the first external BRAIN call.
            # A restart therefore resumes this generation rather than regenerating a different one.
            save_pilot_checkpoint(generation, pending_generation=generation, pending_candidates=candidates,
                                  pending_group_index=resume_group_index, pending_rows=rows)
            completed_groups = resume_group_index
            for group_zero, ((universe, neutralization, decay, truncation), expressions) in enumerate(setting_groups.items()):
                if group_zero < resume_group_index:
                    continue
                group_index = group_zero + 1
                rows.extend(simulate(expressions, universe, neutralization, decay, truncation,
                    status_prefix=f"Generation {generation + 1}/{planned_generations} · settings group {group_index}/{len(setting_groups)}",
                    stage_id=f"pilot:{generation}"))
                completed_groups = group_index
                save_pilot_checkpoint(generation, pending_generation=generation, pending_candidates=candidates,
                                      pending_group_index=completed_groups, pending_rows=rows)
                if should_cancel() and completed_groups < len(setting_groups):
                    break
            if should_cancel() and completed_groups < len(setting_groups):
                break
            measured = []
            for candidate in candidates:
                expr = candidate["expression"]
                evaluated.add(expr)
                verdict = preflight.get(f"evolution:{run_id}:pilot:{generation}:{expression_hash(expr)}", {})
                if verdict.get("status") in quality.BLOCKED:
                    continue
                measured.append(candidate)
                completed = [r for r in rows if r.get("expr") == expr]
                parent = candidate["parent"]
                baseline = [r for r in evidence.get(parent, []) if r.get("alpha_id")]
                if parent != expr and baseline:
                    settings = {**candidate["settings"], "region": protocol["region"], "delay": protocol["delay"],
                                "instrument": protocol["instrument"], "test_period": "P0Y"}
                    for result in completed:
                        guards.complete_simulation(
                            quality.attempt_id("evolution-legacy", run_id, generation, expression_hash(expr)),
                            baseline[0]["alpha_id"], parent, result, settings,
                        )
                evidence.setdefault(expr, []).extend(completed)
                lineage[expr] = candidate
                archive[expr] = _aggregate(evidence[expr], expr, candidate["parent"], candidate["mutation"])
                archive[expr]["settings"] = candidate["settings"]
                archive[expr]["strategy"] = candidate.get("strategy", "typed_gp")
                archive[expr]["memory"] = candidate.get("memory", {})
                archive[expr]["birth_generation"] = int(candidate.get("birth_generation", generation))
                archive[expr]["age"] = max(0,generation-archive[expr]["birth_generation"])
                # Bandit reward is bounded and derived only from observed outcomes.
                fit=float(archive[expr].get("fitness") or 0.0);passed=float(archive[expr].get("passed_configs") or 0)>0
                reward=max(0.0,min(1.0,(fit+1.0)/4.0 + (0.25 if passed else 0.0)))
                bandit.update(candidate.get("strategy","typed_gp"),reward)
                try:
                    xrepo.lineage(expr, candidate.get("parent", ""), experiment_id=protocol.get("experiment_id", ""),
                                  strategy=candidate.get("strategy","typed_gp"), operation=candidate.get("mutation", ""),
                                  payload={"generation": generation, "settings": candidate.get("settings", {})})
                except Exception:
                    pass
            combined = list(archive.values())
            for item in combined:
                item["novelty"] = _novelty(item["expression"], combined)
                item["age"] = max(0,generation-int(item.get("birth_generation",generation)))
            final = _pareto(combined)
            # Age layers plus ring-island migration keep one early family from taking over the whole search.
            age_pool=age_layered(final,max(elite_n,min(len(final),elite_n*2)),score_key="fitness")
            islands=[[],[],[]]
            for item in age_pool:islands[int(expression_hash(item["expression"]),16)%3].append(item)
            migrated=island_migrate(islands,migrants=1,score_key="fitness")
            parent_rows=[];seen_parent=set()
            for island in migrated:
                for item in island:
                    if item["expression"] not in seen_parent:parent_rows.append(item);seen_parent.add(item["expression"])
            parent_rows=sorted(parent_rows,key=lambda x:(x.get("pareto_rank",999),-float(x.get("fitness",0) or 0)))
            selected_parents, diversity_meta = _select_research_parents(parent_rows or final, elite_n, protocol)
            parents=[x["expression"] for x in (selected_parents or final[:elite_n])] or parents
            scored = [archive[c["expression"]] for c in measured]
            _save_generation(run_id, generation, scored, set(parents))
            history.append({"generation": generation + 1, "stage": "pilot", "evaluated": len(scored),
                            "survivors": final[:elite_n], "parent_selection": diversity_meta,
                            "memory_selection": memory_meta})
            # Simulations above have now written normalized trials. Refresh the failure index so a
            # family repeatedly failing in this run can influence later proposal waves as measured evidence.
            memory_index = research_memory.failure_index(region=protocol.get("region", ""), delay=protocol.get("delay"),
                min_evidence=memory_min_evidence, fail_threshold=memory_fail_threshold)
            save_pilot_checkpoint(generation + 1)
            # Only the checkpoint persisted above is authoritative after a completed generation.
            # Clear the in-memory resume marker so later generations cannot reuse stale pending rows.
            saved = {}
            progress(total=budget, done=used_budget,
                log=f"generation {generation + 1}: {len(scored)} new; {len(evaluated)}/{candidate_target} unique candidates",
                generation=generation + 1, generation_total=planned_generations,
                target_candidates=candidate_target, generated_candidates=len(evaluated),
                accepted_candidates=len(scored), rejected_candidates=rejected_total,
                simulated_candidates=len(evaluated))

        preset = PRESETS.get(protocol.get("preset", "balanced"), PRESETS["balanced"])
        remaining_configs = [(u, n) for u in universes for n in neutralizations
                             if (u, n) != (pilot_universe, pilot_neutralization)]
        remaining_configs = remaining_configs[:int(protocol.get("robustness_config_limit", len(remaining_configs)))]
        promote_n = 0
        if remaining_configs and preset["robustness"] == "promote":
            promote_n = max(elite_n, math.ceil(len(evaluated) / 3))
        elif remaining_configs and preset["robustness"] == "full":
            promote_n = max(elite_n, math.ceil(len(evaluated) / 2))
        # Explicit racing step: pilot survivors are promoted through successive halving rather
        # than an arbitrary slice. Pareto rank remains primary; selection_score/fitness break ties.
        if promote_n and final:
            from app.experiment_core.algorithms import successive_halving
            racing=list(final)
            while len(racing)>promote_n:
                racing=successive_halving(racing,lambda x: -1000*float(x.get("pareto_rank",999)) + float(x.get("selection_score",x.get("fitness",0))),eta=2,min_keep=promote_n)
            promoted=[x["expression"] for x in racing[:promote_n]]
        else:
            promoted=[]
        robustness_start = int(saved.get("robustness_index", 0)) if saved.get("phase") == "robustness" else 0
        robustness_done = robustness_start
        for index, (universe, neutralization) in enumerate(remaining_configs):
            if index < robustness_start: continue
            if should_cancel(): break
            progress(total=budget, done=used_budget,
                message=f"Robustness {index + 1}/{len(remaining_configs)}: {universe} · {neutralization}")
            rows = []
            promoted_groups: dict[tuple, list[str]] = {}
            for expr in promoted:
                inherited = lineage.get(expr, {}).get("settings") or {}
                key = (int(inherited.get("decay", protocol["decay"])), float(inherited.get("truncation", protocol["truncation"])))
                promoted_groups.setdefault(key, []).append(expr)
            for group_index, ((decay, truncation), expressions) in enumerate(promoted_groups.items(), 1):
                rows.extend(simulate(expressions, universe, neutralization, decay, truncation,
                    status_prefix=f"Robustness {index + 1}/{len(remaining_configs)} · settings group {group_index}/{len(promoted_groups)}",
                    stage_id=f"robustness:{index}"))
            for expr in promoted:
                evidence.setdefault(expr, []).extend([r for r in rows if r.get("expr") == expr])
                meta = lineage[expr]
                archive[expr] = _aggregate(evidence[expr], expr, meta["parent"], meta["mutation"])
                archive[expr]["settings"] = meta.get("settings", {})
            _checkpoint(run_id, {"phase": "robustness", "next_generation": planned_generations,
                "robustness_index": index + 1, "evaluated": sorted(evaluated), "parents": parents,
                "used_budget": used_budget, "history": history, "archive": archive,
                "evidence": evidence, "lineage": lineage, "final": final, "strategy_state": bandit.snapshot(),
                 "rng_state": rng.getstate(), "preflight": preflight})
            robustness_done = index + 1

        combined = list(archive.values())
        final_regime_source = None
        if str(protocol.get("region") or "") and str(protocol.get("regime_policy") or "observe").lower() != "off":
            try:
                final_regime_source = market_regimes.active_series(region=str(protocol.get("region") or ""),
                                                                   instrument=str(protocol.get("instrument") or "EQUITY"))
            except Exception:
                final_regime_source = None
        for item in combined:
            item["novelty"] = _novelty(item["expression"], combined)
            _attach_regime_evidence(item, protocol, final_regime_source)
        final = _pareto(combined) if combined else []
        robustness = None
        if protocol.get("final_walk_forward") and final:
            ids = {f.get("id") for f in fields if f.get("id")}
            _, d0, u0 = engine.valid_combo(protocol["instrument"], protocol["region"], 0, "TOP3000")
            _, d1, u1 = engine.valid_combo(protocol["instrument"], protocol["region"], 1, "TOP3000")
            common = ids if d0 == 0 and d1 == 1 else set()
            if common:
                common &= engine.datafields_present(protocol["region"], 0, u0, protocol["instrument"], ids)
                common &= engine.datafields_present(protocol["region"], 1, u1, protocol["instrument"], ids)
            if common == ids:
                robustness = sim.run_walk_forward(expressions=[x["expression"] for x in final[:elite_n]],
                    region=protocol["region"], instrument=protocol["instrument"],
                    neutralizations=protocol["neutralizations"], decay=protocol["decay"],
                    truncation=protocol["truncation"], concurrency=protocol["concurrency"], limit_of_multi=10,
                    tag="", winner_tag="", progress=lambda **k: None, should_cancel=should_cancel)
            else:
                robustness = {"skipped": "delay 0 and delay 1 do not share every selected datafield"}

        survivor_ids = {x["expression"] for x in final[:elite_n]}
        promoted_ids = set(promoted)
        for item in archive.values():
            item["stage"] = "robustness" if item["expression"] in promoted_ids else "pilot"
            item["status"] = "survivor" if item["expression"] in survivor_ids else "evaluated"
            item["expression_hash"] = expression_hash(item["expression"])
        evolved = sorted(archive.values(), key=lambda x: (x.get("pareto_rank", 999), -x.get("selection_score", 0)))
        field_coverage = {f.get("id"): 0 for f in fields if f.get("id")}
        operator_coverage: dict[str, int] = {}
        for item in evolved:
            for fid in set(gen._fields_in(item["expression"], set(field_coverage))): field_coverage[fid] += 1
            for op in gen._operators_in(item["expression"]): operator_coverage[op] = operator_coverage.get(op, 0) + 1
        rejections = list((protocol.get("direction") or {}).get("rejection_ledger") or [])
        rejection_counts: dict[str, int] = {}
        for item in rejections: rejection_counts[item.get("reason", "validation")] = rejection_counts.get(item.get("reason", "validation"), 0) + 1
        qd = MapElites((8, 8))
        for item in evolved:
            qd.add(item, [min(0.999, item.get("complexity",0)/12), min(0.999, item.get("turnover",0))], float(item.get("fitness",0)))
        default_checkpoint = {"phase": "robustness" if should_cancel() and len(evaluated) >= candidate_target else ("pilot" if should_cancel() else "complete"),
                   "next_generation": planned_generations if len(evaluated) >= candidate_target else len(history),
                   "robustness_index": robustness_done, "evaluated": sorted(evaluated), "parents": parents,
                   "used_budget": used_budget, "history": history, "archive": archive,
                   "evidence": evidence, "lineage": lineage, "final": final, "strategy_state": bandit.snapshot(),
                 "rng_state": rng.getstate(), "preflight": preflight}
        resume_checkpoint = (last_pilot_checkpoint if should_cancel() and last_pilot_checkpoint.get("pending_generation") is not None
                             else default_checkpoint)
        regime_source = final_regime_source if 'final_regime_source' in locals() else None
        if regime_source is None and str(protocol.get("region") or ""):
            try:
                regime_source = market_regimes.active_series(region=str(protocol.get("region") or ""),instrument=str(protocol.get("instrument") or "EQUITY"))
            except Exception:
                regime_source = None
        survivor_regime = [x for x in final[:elite_n] if x.get("market_regime_profile")]
        evolved_regime = [x for x in evolved if x.get("market_regime_profile")]
        regime_awareness = {"policy": str(protocol.get("regime_policy") or "observe"),
                            "requested_pressure": float(protocol.get("regime_pressure", 0.30) or 0.0),
                            "source": regime_source or {"status":"unavailable"},
                            "measured_evolved_candidates": len(evolved_regime),
                            "measured_pareto_survivors": len(survivor_regime),
                            "pareto_survivor_profiles": [{"expression_hash": expression_hash(x["expression"]),
                                                          "regimes": sorted((x.get("market_regime_profile") or {}).keys())}
                                                         for x in survivor_regime],
                            "note": "Regime-aware preservation uses only previously acquired independent-benchmark evidence and never triggers hidden PnL calls during Evolution."}
        out = {"run_id": run_id, "experiment_id": protocol.get("experiment_id", ""), "hypothesis": protocol.get("hypothesis", ""), "evaluations": used_budget,
               "evaluated_expressions": len(archive), "target_expressions": candidate_target,
               "preflight": list(preflight.values()),
               "budget": budget, "generations": history, "pareto_survivors": final[:elite_n],
               "evolved_expressions": evolved, "search_exhausted": len(evaluated) < candidate_target and not should_cancel(),
               "promotion": {"pilot": len(evaluated), "promoted": len(promoted),
                             "additional_configurations": len(remaining_configs)},
               "coverage": {"fields": field_coverage, "operators": operator_coverage},
               "quality_diversity": {"occupied_niches": len(qd.archive), "elites": qd.elites()},
               "selection_method": "NSGA-III" if len(evolved) >= 24 else "NSGA-II",
               "search_portfolio": {"arms": search_arms, "allocation_state": bandit.snapshot(),
                                    "settings_optimizer": ("TPE · 1 batch/generation" if str(protocol.get("speed_profile","fast")) == "fast" else
                                                           "TPE · ≤2 batches/generation" if str(protocol.get("speed_profile","fast")) == "balanced" else "TPE · deep per-candidate"),
                                    "speed_profile": str(protocol.get("speed_profile", "fast")),
                                    "population_model": "age-layered islands",
                                    "diversity_policy": str(protocol.get("diversity_policy", "balanced")),
                                    "novelty_pressure": float(protocol.get("novelty_pressure", 0.35) or 0.0),
                                    "memory_policy": memory_policy,
                                    "memory_failure_families": sum(1 for x in memory_index.values() if x.get("avoid")),
                                    "latest_memory_selection": history[-1].get("memory_selection", {}) if history else {},
                                    "latest_parent_selection": history[-1].get("parent_selection", {}) if history else {},
                                    "regime_policy": str(protocol.get("regime_policy", "observe")),
                                    "regime_pressure": float(protocol.get("regime_pressure", 0.30) or 0.0),
                                    "market_regime_source": regime_source or {"status":"unavailable"},
                                    "regime_awareness": regime_awareness},
               "rejections": {"total": len(rejections), "counts": rejection_counts,
                              "items": rejections[:500]},
               "robustness": robustness, "cancelled": should_cancel(), "random_seed": random_seed,
               "checkpoint": resume_checkpoint,
               "reproducibility": {"random_seed": random_seed,
                   "seed_hashes": [expression_hash(x) for x in seeds], "fields": fields,
                   "operator_reference": "runtime", "protocol": protocol}}
        with SessionLocal() as db:
            row = db.get(M.EvolutionRun, run_id)
            row.status = "cancelled" if should_cancel() else "done"; row.updated_at = time.time()
            row.result_json = json.dumps(_json_safe(out), allow_nan=False); db.commit()
        return _json_safe(out)
    except Exception:
        with SessionLocal() as db:
            row = db.get(M.EvolutionRun, run_id)
            if row: row.status = "error"; row.updated_at = time.time(); db.commit()
        raise

def list_runs(limit=30) -> list:
    with SessionLocal() as db:
        rows = db.scalars(select(M.EvolutionRun).order_by(desc(M.EvolutionRun.created_at)).limit(limit)).all()
        return [{"id": r.id, "created_at": r.created_at, "status": r.status, "hypothesis": r.hypothesis,
                 "protocol": _json_safe(json.loads(r.protocol_json or "{}")), "result": _json_safe(json.loads(r.result_json or "{}"))} for r in rows]


def get_run(run_id: int) -> dict | None:
    with SessionLocal() as db:
        run = db.get(M.EvolutionRun, run_id)
        if not run: return None
        inds = db.scalars(select(M.EvolutionIndividual).where(M.EvolutionIndividual.run_id == run_id)
                          .order_by(M.EvolutionIndividual.generation, M.EvolutionIndividual.pareto_rank)).all()
        return {"id": run.id, "status": run.status, "hypothesis": run.hypothesis,
                "protocol": _json_safe(json.loads(run.protocol_json or "{}")), "result": _json_safe(json.loads(run.result_json or "{}")),
                "individuals": [{"generation": x.generation, "expression": x.expression,
                    "parent": x.parent_expression, "mutation": x.mutation, "pareto_rank": x.pareto_rank,
                    "survived": x.survived, "metrics": _json_safe(json.loads(x.metrics_json or "{}"))} for x in inds]}


def replay_run(run_id: int) -> dict | None:
    """Build a generation-by-generation replay from immutable persisted individuals/results."""
    detail = get_run(run_id)
    if not detail:
        return None
    grouped: dict[int, list[dict]] = {}
    for row in detail.get("individuals", []):
        grouped.setdefault(int(row.get("generation", 0)), []).append(row)
    generations = []
    for generation in sorted(grouped):
        rows = grouped[generation]
        survivors = [x for x in rows if x.get("survived")]
        expressions = [x.get("expression", "") for x in rows if x.get("expression")]
        try:
            diversity = dna_diversity.diversity_report(expressions)
            diversity = {k: v for k, v in diversity.items() if k != "rows"}
        except Exception:
            diversity = {"count": len(expressions)}
        mutations: dict[str, int] = {}
        strategies: dict[str, int] = {}
        edges = []
        for row in rows:
            mutation = str(row.get("mutation") or "seed")
            mutations[mutation] = mutations.get(mutation, 0) + 1
            strategy = str((row.get("metrics") or {}).get("strategy") or mutation or "unknown")
            strategies[strategy] = strategies.get(strategy, 0) + 1
            if row.get("parent"):
                edges.append({"parent": row["parent"], "child": row["expression"], "mutation": mutation})
        generations.append({
            "generation": generation + 1,
            "evaluated": len(rows),
            "survivors": len(survivors),
            "survivor_expressions": [x["expression"] for x in survivors],
            "mutations": mutations,
            "strategies": strategies,
            "diversity": diversity,
            "edges": edges,
            "individuals": rows,
        })
    result = detail.get("result") or {}
    return {
        "run_id": run_id, "status": detail.get("status"), "hypothesis": detail.get("hypothesis", ""),
        "branchable_generations": [x["generation"] for x in generations if x.get("survivors")],
        "generations": generations,
        "checkpoint": result.get("checkpoint", {}),
        "reproducibility": result.get("reproducibility", {}),
        "branch_parent": (detail.get("protocol") or {}).get("branch_parent"),
    }


def branch_protocol(run_id: int, *, generation: int = 0, overrides: dict | None = None) -> tuple[dict, dict] | None:
    """Create an immutable child protocol from survivors of a persisted parent generation.

    ``generation`` is 1-based for the API/UI; 0 means the latest branchable generation.
    The parent run is never modified. A branch starts a new experiment and gets a fresh deterministic
    seed recorded in the child protocol.
    """
    detail = get_run(run_id)
    if not detail:
        return None
    grouped: dict[int, list[dict]] = {}
    for row in detail.get("individuals", []):
        grouped.setdefault(int(row.get("generation", 0)) + 1, []).append(row)
    branchable = [g for g, rows in grouped.items() if any(x.get("survived") for x in rows)]
    if not branchable:
        return None
    chosen_generation = int(generation or max(branchable))
    if chosen_generation not in grouped:
        raise ValueError(f"Generation {chosen_generation} is not available in run {run_id}.")
    rows = grouped[chosen_generation]
    survivors = [x for x in rows if x.get("survived")]
    if not survivors:
        survivors = sorted(rows, key=lambda x: (int(x.get("pareto_rank", 999)), -float((x.get("metrics") or {}).get("fitness") or 0)))[:3]
    seeds = list(dict.fromkeys(x["expression"] for x in survivors if x.get("expression")))
    if not seeds:
        raise ValueError("The selected generation has no branchable expressions.")
    protocol = json.loads(json.dumps(detail.get("protocol") or {}))
    parent_experiment = protocol.pop("experiment_id", "")
    protocol.pop("planned_candidates", None)
    protocol["expressions"] = seeds
    protocol["random_seed"] = random.SystemRandom().randrange(2**31)
    protocol["branch_parent"] = {
        "run_id": int(run_id), "generation": chosen_generation,
        "experiment_id": parent_experiment, "seed_hashes": [expression_hash(x) for x in seeds],
    }
    opts = dict(overrides or {})
    for key in ("candidate_count", "speed_profile", "diversity_policy", "novelty_pressure",
                "memory_policy", "memory_min_evidence", "memory_fail_threshold",
                "regime_policy", "regime_pressure", "hypothesis"):
        if opts.get(key) is not None:
            protocol[key] = opts[key]
    # Recompute the evaluation ceiling consistently with the chosen branch target while preserving
    # the parent's market/configuration shape. The route-level protocol builder is intentionally not
    # called because branching must preserve the exact historical research context.
    candidate_count = max(4, min(400, int(protocol.get("candidate_count", len(seeds) * 10) or 30)))
    protocol["candidate_count"] = candidate_count
    preset = "quick" if candidate_count <= 20 else "balanced" if candidate_count <= 100 else "robust"
    protocol["preset"] = preset
    expanded = PRESETS[preset]
    protocol.update({k: expanded[k] for k in ("population_size", "elite_size", "generations", "max_operators", "robustness") if k in expanded})
    configs = max(1, len(protocol.get("universes") or [])) * max(1, len(protocol.get("neutralizations") or []))
    base_limit = 0 if preset == "quick" else 2 if preset == "balanced" else 4
    speed = str(protocol.get("speed_profile") or "fast")
    robustness_limit = min(base_limit, 1 if preset == "balanced" else 2) if speed == "fast" else base_limit
    protocol["robustness_config_limit"] = robustness_limit
    promoted = 0 if preset == "quick" else max(int(protocol.get("elite_size", 1)), math.ceil(candidate_count / (3 if preset == "balanced" else 2)))
    protocol["max_evaluations"] = candidate_count + min(candidate_count, promoted) * min(max(0, configs - 1), robustness_limit)
    return protocol, {"parent_run_id": run_id, "generation": chosen_generation, "seed_count": len(seeds), "seed_expressions": seeds}
