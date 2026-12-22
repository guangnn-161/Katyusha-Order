from __future__ import annotations

import json
import math
from collections import Counter
from statistics import median

from app.db.base import SessionLocal
from app.db import models as M
from app.operators import service as operator_service
from . import repository as repo
from . import typed_ir


def _loads(text, default):
    try:
        return json.loads(text or "")
    except Exception:
        return default


def _num(value):
    try:
        x = float(value)
        return x if math.isfinite(x) else None
    except Exception:
        return None


def _first_number(row: dict, names: tuple[str, ...]):
    lower = {str(k).lower(): v for k, v in (row or {}).items()}
    for name in names:
        if name.lower() in lower:
            value = _num(lower[name.lower()])
            if value is not None:
                return value
    return None


def _first_text(row: dict, names: tuple[str, ...]):
    lower = {str(k).lower(): v for k, v in (row or {}).items()}
    for name in names:
        if name.lower() in lower and lower[name.lower()] not in (None, ""):
            return str(lower[name.lower()])
    return ""


def expression_structure(candidate_fp: str) -> dict | None:
    """Return a JSON-safe typed AST view without evaluating BRAIN internals."""
    with SessionLocal() as db:
        cand = db.query(M.Candidate).filter_by(fingerprint=candidate_fp).one_or_none()
        if not cand:
            return None
        dna = repo.candidate_dna(candidate_fp) or {}
        payload = dna.get("payload") or {}
        field_ids = list(dict.fromkeys(payload.get("fields") or []))
        groups = list(dict.fromkeys(payload.get("groups") or []))
        field_rows = db.query(M.FieldConcept).filter(M.FieldConcept.field_id.in_(field_ids)).all() if field_ids else []
        fields = [{"id": x.field_id, "type": x.type or "MATRIX", "dataset_id": x.dataset_id} for x in field_rows]
        op_names = list(dict.fromkeys(payload.get("operators") or []))
        op_rows = db.query(M.OperatorRef).filter(M.OperatorRef.name.in_(op_names), M.OperatorRef.scope == "REGULAR").all() if op_names else []
        contracts = {}
        for row in op_rows:
            params = _loads(row.params_json, [])
            # Derive the same conservative contract used by Operator Atlas without contacting BRAIN.
            semantic = []
            for p in params:
                p = dict(p)
                name = str(p.get("name") or "").lower()
                role = "window" if name in operator_service._WINDOW_PARAM_NAMES else "group" if name in operator_service._GROUP_PARAM_NAMES or "group" in name else "lag" if name == "lag" else "threshold" if name in {"threshold", "limit", "lower", "upper"} else "regression setting" if name in {"rettype", "lambda"} else "input"
                p["semantic_role"] = role
                semantic.append(p)
            contracts[row.name.lower()] = operator_service._type_contract(row.name, semantic)
    try:
        nodes = typed_ir.collect(cand.expression, fields, groups, contracts)
    except Exception as exc:
        return {"candidate_fingerprint": candidate_fp, "expression": cand.expression, "status": "parse_error", "error": str(exc), "nodes": []}
    out = []
    for index, item in enumerate(nodes):
        path = list(item["path"])
        node = item["node"]
        kind = type(node).__name__
        out.append({
            "index": index,
            "path": path,
            "path_text": "root" if not path else ".".join(str(x) for x in path),
            "parent_path": None if not path else ("root" if len(path) == 1 else ".".join(str(x) for x in path[:-1])),
            "kind": kind,
            "type": item["type"],
            "text": item["text"],
            "depth": len(path),
            "operator": getattr(node, "name", "") if kind == "Call" else "",
            "is_evaluable_subexpression": item["type"] == typed_ir.SCALAR and kind in {"Call", "BinOp", "Unary"},
        })
    return {
        "candidate_fingerprint": candidate_fp,
        "expression": cand.expression,
        "status": "available",
        "fields": fields,
        "groups": groups,
        "nodes": out,
        "methodology": "typed AST inspection; optional node simulations evaluate each scalar subexpression as a standalone alpha and do not expose BRAIN's hidden intermediate cross-sectional values",
    }


def temporal_regime_summary(yearly: list[dict]) -> dict:
    """Describe temporal stability without inventing independent market-regime labels."""
    normalized = []
    for i, raw in enumerate(yearly or []):
        if not isinstance(raw, dict):
            continue
        normalized.append({
            "index": i,
            "year": _first_text(raw, ("year", "date", "period")) or str(i + 1),
            "sharpe": _first_number(raw, ("sharpe",)),
            "returns": _first_number(raw, ("returns", "return")),
            "turnover": _first_number(raw, ("turnover",)),
            "pnl": _first_number(raw, ("pnl",)),
            "raw": raw,
        })
    metric_name = "sharpe" if sum(x["sharpe"] is not None for x in normalized) >= 2 else "returns"
    vals = sorted(x[metric_name] for x in normalized if x[metric_name] is not None)
    if vals:
        low = vals[max(0, int((len(vals) - 1) / 3))]
        high = vals[min(len(vals) - 1, int(2 * (len(vals) - 1) / 3))]
    else:
        low = high = None
    for row in normalized:
        v = row.get(metric_name)
        if v is None or low is None or high is None:
            row["alpha_performance_band"] = "unclassified"
        elif v <= low:
            row["alpha_performance_band"] = "weaker alpha-year"
        elif v >= high:
            row["alpha_performance_band"] = "stronger alpha-year"
        else:
            row["alpha_performance_band"] = "middle alpha-year"
    sharpes = [x["sharpe"] for x in normalized if x["sharpe"] is not None]
    returns = [x["returns"] for x in normalized if x["returns"] is not None]
    return {
        "status": "available" if normalized else "unavailable",
        "years": normalized,
        "year_count": len(normalized),
        "summary": {
            "positive_sharpe_years": sum(1 for x in sharpes if x > 0),
            "negative_sharpe_years": sum(1 for x in sharpes if x < 0),
            "sharpe_median": median(sharpes) if sharpes else None,
            "sharpe_min": min(sharpes) if sharpes else None,
            "sharpe_max": max(sharpes) if sharpes else None,
            "positive_return_years": sum(1 for x in returns if x > 0),
            "negative_return_years": sum(1 for x in returns if x < 0),
            "return_median": median(returns) if returns else None,
        },
        "relative_band_metric": metric_name if vals else "",
        "relative_band_thresholds": {"low": low, "high": high},
        "market_regime": {
            "status": "unavailable",
            "reason": "ACE has no independent benchmark/regime feed configured for this candidate. Alpha PnL/yearly statistics cannot be relabeled as bull/bear or high/low-volatility market regimes without external market-state evidence.",
        },
        "methodology": "yearly BRAIN alpha statistics; relative bands are within-alpha temporal performance bands, not market regime labels",
    }


def failure_analysis(summary: dict) -> dict:
    gate_reasons = [str(x) for x in (summary.get("explicit_gate_failures") or [])]
    buckets = {k: [] for k in ("performance", "turnover", "concentration", "coverage", "correlation", "other")}
    for reason in gate_reasons:
        up = reason.upper()
        if any(k in up for k in ("SHARPE", "FITNESS", "RETURN")):
            bucket = "performance"
        elif "TURNOVER" in up:
            bucket = "turnover"
        elif any(k in up for k in ("WEIGHT", "CONCENTR")):
            bucket = "concentration"
        elif any(k in up for k in ("COVERAGE", "COUNT", "LIQUID")):
            bucket = "coverage"
        elif any(k in up for k in ("CORR", "CORREL")):
            bucket = "correlation"
        else:
            bucket = "other"
        buckets[bucket].append(reason)
    observations = summary.get("observations") or []
    sens = next((x for x in observations if x.get("kind") == "parameter_sensitivity"), None)
    corr = next((x for x in observations if x.get("kind") == "correlation"), None)
    derived = []
    if sens and sens.get("retention_mean") is not None:
        derived.append({
            "kind": "parameter_stability",
            "source": "measured_sensitivity",
            "value": sens.get("retention_mean"),
            "interpretation": "neighbor fitness retention measurement; no universal pass/fail threshold is imposed",
        })
    if corr:
        derived.append({"kind": "correlation", "source": "measured_correlation", **corr})
    baseline = (summary.get("baseline") or {}).get("result") or {}
    direct = []
    for name in ("coverage", "coverage_ratio", "max_weight", "weight_concentration"):
        if name in baseline and baseline.get(name) is not None:
            direct.append({"metric": name, "value": baseline.get(name), "source": "baseline_result"})
    return {
        "explicit_brain_gate_categories": [{"category": k, "reasons": v, "count": len(v)} for k, v in buckets.items() if v],
        "runtime_failures": summary.get("runtime_failures") or [],
        "derived_measurements": derived,
        "direct_baseline_diagnostics": direct,
        "evidence_gaps": summary.get("missing_evidence") or [],
        "policy": "BRAIN gate failures are authoritative when explicitly returned; runtime errors are operational failures; derived measurements are descriptive and are not silently promoted into gate failures",
    }


def robustness_matrix(summary: dict) -> dict:
    evidence_rows = {x.get("kind"): x for x in (summary.get("robustness_matrix") or [])}
    sensitivity = summary.get("sensitivity_matrix") or {}
    regime = summary.get("regime_analysis") or {}
    market_regime = summary.get("market_regime_analysis") or {}
    debugger = summary.get("expression_debugger") or {}
    dims = [
        ("parameter_settings", "sensitivity_matrix", sensitivity),
        ("temporal_holdout", "temporal_holdout", evidence_rows.get("temporal_holdout")),
        ("correlation", "correlation", evidence_rows.get("correlation")),
        ("lineage_ablation", "ablation", evidence_rows.get("ablation")),
        ("delay_transfer", "delay_transfer", evidence_rows.get("delay_transfer")),
        ("region_transfer", "region_transfer", evidence_rows.get("region_transfer")),
        ("pnl_statistics", "pnl_statistics", evidence_rows.get("pnl_statistics")),
        ("temporal_regimes", "regime_analysis", regime),
        ("independent_market_regimes", "market_regime_analysis", market_regime),
        ("expression_stages", "expression_debugger", debugger),
    ]
    out = []
    for label, kind, payload in dims:
        if not payload:
            status = "missing"
        else:
            status = str(payload.get("status") or "measured")
            if status == "available":
                status = "measured"
        out.append({"dimension": label, "evidence_kind": kind, "status": status, "payload": payload or {}})
    counts = Counter(x["status"] for x in out)
    return {
        "dimensions": out,
        "counts": dict(counts),
        "policy": "decomposed matrix only; no aggregate robustness score is inferred, and missing/unavailable evidence remains explicit",
    }
