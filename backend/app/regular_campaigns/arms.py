
"""Freeze only pre-Final decision inputs and the comparable TWN playbooks."""
from copy import deepcopy
from math import isfinite

from app.heuristics.is_protocol import ISSchedule, detect_final_leakage
from .evidence import measurement
from .errors import CampaignError
from .models import ComparisonArm

ARMS = ("A", "B")
VERSION = "TWN40_V1"
BUDGET = 40
SHORTLIST = 3
METRICS = {"sharpe", "fitness", "turnover", "returns", "drawdown", "max_weight", "self_corr", "prod_corr"}
GATE_FIELDS = {"code", "kind", "applicability", "observed", "threshold", "comparator", "verified", "verdict"}


def phase_evidence(evidence, phase, days, *, sources=("FIXTURE",)):
    raw = evidence.get(phase) if isinstance(evidence, dict) else None
    if not isinstance(raw, dict) or any(raw.get(key) for key in
            ("aggregate", "final_exposed", "contains_final", "includes_final", "conflict")):
        return None
    values, reason = measurement(raw, phase=phase.upper(), days=days, sources=sources)
    if reason:
        return None
    from .dossier import daily_points

    points = daily_points(raw.get("pnl_points", []), set(raw["dates"]))
    if points is None:
        return None
    gates = [{key: value for key, value in gate.items() if key in GATE_FIELDS
              and (value is None or type(value) in {str, bool, int, float})}
             for gate in raw.get("gates") or [] if isinstance(gate, dict)]
    return {**{key: raw[key] for key in ("source", "phase", "dates", "period")},
            "metrics": {key: val for key, val in values.items() if key in METRICS}, "pnl_points": points,
            "gates": gates, "gates_complete": raw.get("gates_complete") is True,
            "status": raw.get("status") if raw.get("status") in {"PASS", "FAIL", "WARNING"} else "UNKNOWN"}


def _safe_corpus(corpus):
    return [{key: item[key] for key in ("id", "expression", "settings", "context", "source") if key in item}
            for item in corpus if isinstance(item, dict) and isinstance(item.get("expression"), str)
            and not any(item.get(key) for key in ("contains_final", "final_exposed", "includes_final"))]


def freeze(profile, pool, safety):
    config = pool.get("comparison") or {}
    expressions = list(dict.fromkeys(pool["expressions"]))
    manual = config.get("a_order")
    if not isinstance(manual, list) or any(not isinstance(expr, str) for expr in manual) or (
        len(manual) != len(expressions) or set(manual) != set(expressions)
    ):
        raise CampaignError("BASELINE_UNVERIFIED", "A/B requires a saved, complete ordering for the baseline.")
    prior, warnings = {}, []
    train = set(profile["periods"]["train"])
    for expression, record in (config.get("train_priorities") or {}).items():
        if expression not in expressions or not isinstance(record, dict):
            continue
        score, dates = record.get("score"), record.get("dates")
        if (record.get("source") == "saved_train" and isinstance(dates, list) and dates and set(dates) <= train
                and type(score) in (int, float) and isfinite(score)
                and not any(record.get(key) for key in ("contains_final", "includes_final", "final_exposed"))):
            prior[expression] = score
        else:
            warnings.append("UNVERIFIED_TRAIN_PRIOR")
    schedule = ISSchedule(*[profile["periods"][phase] for phase in ("train", "validation", "final")]) if (
        profile["periods"].get("validation") and profile["periods"].get("final")
    ) else None
    if schedule and config.get("used_provenance"):
        leaked, reasons = detect_final_leakage(config["used_provenance"], schedule)
        if leaked:
            warnings.extend(["UNVERIFIED_DECISION_PROVENANCE"] * len(reasons))
    return {"expressions": expressions, "a_order": manual, "priorities": prior,
            "corpus": _safe_corpus(pool.get("corpus", [])),
            "safety": {key: deepcopy(safety[key]) for key in ("cores", "blocked_fields", "policy") if key in safety},
            "warnings": sorted(set(warnings))}


def order(arm, snapshot):
    if arm == "A":
        return list(snapshot["a_order"])
    return sorted(snapshot["expressions"], key=lambda expr: (-snapshot["priorities"].get(expr, 0), expr))


def design(limits):
    common = {"version": VERSION, "seed": 42, "budget": BUDGET, "limits": limits,
              "shortlist": SHORTLIST, "selection": "validation_fitness",
              "tiebreak": "train_fitness_then_candidate_key",
              "repair": "one_guarded_026_variant_per_parent",
              "robustness": "first_locked_candidate_with_complete_plan",
              "parallel_groups": 1,
              "advanced_labs": False}
    return {"A": {**common, "policy": "FROZEN_BASELINE_ORDER"},
            "B": {**common, "policy": "SAVED_TRAIN_PRIORITY"}}


def initialize(db, campaign, profile, pool, safety, now):
    snapshot = freeze(profile, pool, safety)
    designs = design(campaign.preview["limits"])
    for arm in ARMS:
        db.add(ComparisonArm(campaign_id=campaign.id, arm=arm, design=designs[arm],
                             snapshot={**snapshot, "order": order(arm, snapshot)}, created_at=now.isoformat()))
    db.flush()
