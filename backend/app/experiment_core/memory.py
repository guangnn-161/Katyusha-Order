from __future__ import annotations

from collections import Counter, defaultdict
from statistics import median

from app.db import models as M
from app.db.base import SessionLocal
from .dna import DNA_VERSION, build_alpha_dna
from .repository import _loads


def _finite(values):
    return [float(x) for x in values if x is not None and float(x) == float(x) and abs(float(x)) != float("inf")]


def _metric_summary(values):
    vals = _finite(values)
    if not vals:
        return {"count": 0, "min": None, "median": None, "max": None}
    return {"count": len(vals), "min": min(vals), "median": median(vals), "max": max(vals)}


def _context_matches(cfg: dict, *, region: str = "", delay: int | None = None,
                     universe: str = "", neutralization: str = "") -> bool:
    if region and str(cfg.get("region") or "").upper() != region.upper(): return False
    if delay is not None and cfg.get("delay") is not None and int(cfg.get("delay")) != int(delay): return False
    if universe and str(cfg.get("universe") or "") != universe: return False
    if neutralization and str(cfg.get("neutralization") or "") != neutralization: return False
    return True


def _explicit_gate(result: dict):
    value = result.get("passed_gate", result.get("passed"))
    return value if value is True or value is False else None


def _load_memory_rows():
    with SessionLocal() as db:
        candidates = db.query(M.Candidate).all()
        trials = db.query(M.Trial).all()
        configs = db.query(M.Configuration).all()
        feature_rows = db.query(M.CandidateFeature).filter_by(version=DNA_VERSION).all()
    feature_map = {x.candidate_fingerprint: _loads(x.payload_json, {}) for x in feature_rows}
    candidate_map = {x.fingerprint: x for x in candidates}
    config_map = {x.fingerprint: _loads(x.payload_json, {}) for x in configs}

    def dna_for(fp: str):
        payload = feature_map.get(fp)
        if payload: return payload
        c = candidate_map.get(fp)
        if not c: return {}
        try: return build_alpha_dna(c.expression, grammar=c.grammar)[0]
        except Exception: return {}

    return candidates, trials, config_map, dna_for


def failure_index(*, region: str = "", delay: int | None = None, min_evidence: int = 3,
                  fail_threshold: float = .80) -> dict[str, dict]:
    """Region-aware empirical failure memory keyed by Alpha-DNA structural family.

    Only explicit stored pass/fail gate outcomes count as performance evidence. API/runtime failures
    are deliberately excluded so a flaky connection cannot poison a research motif.  The index is
    safe to use as a proposal prior because it never converts unmeasured candidates into failures.
    """
    _candidates, trials, config_map, dna_for = _load_memory_rows()
    rows = defaultdict(lambda: {"passes": 0, "fails": 0, "fitness": [], "sharpe": [],
                                "universes": Counter(), "neutralizations": Counter()})
    for trial in trials:
        cfg = config_map.get(trial.configuration_fingerprint, {})
        if not _context_matches(cfg, region=region, delay=delay): continue
        result = _loads(trial.result_json, {})
        gate = _explicit_gate(result)
        if gate is None: continue
        dna = dna_for(trial.candidate_fingerprint)
        family = dna.get("family_fingerprint")
        if not family: continue
        row = rows[family]
        row["passes"] += int(gate is True); row["fails"] += int(gate is False)
        if result.get("fitness") is not None: row["fitness"].append(result.get("fitness"))
        if result.get("sharpe") is not None: row["sharpe"].append(result.get("sharpe"))
        if cfg.get("universe"): row["universes"][str(cfg["universe"])] += 1
        if cfg.get("neutralization"): row["neutralizations"][str(cfg["neutralization"])] += 1
    out = {}
    for family, row in rows.items():
        n = row["passes"] + row["fails"]
        fail_rate = row["fails"] / n if n else 0.0
        # confidence ramps to 1 over 2× min evidence, preventing three observations from receiving
        # the same force as a long record. The avoid flag still requires the explicit minimum.
        confidence = min(1.0, n / max(1.0, float(max(1, min_evidence) * 2)))
        out[family] = {
            "family_fingerprint": family, "evidence": n, "passes": row["passes"], "fails": row["fails"],
            "fail_rate": fail_rate, "confidence": confidence, "risk": fail_rate * confidence,
            "avoid": bool(n >= max(1, min_evidence) and fail_rate >= float(fail_threshold)),
            "fitness": _metric_summary(row["fitness"]), "sharpe": _metric_summary(row["sharpe"]),
            "universes": dict(row["universes"].most_common()),
            "neutralizations": dict(row["neutralizations"].most_common()),
        }
    return out


def candidate_failure_signal(expression: str, index: dict[str, dict]) -> dict:
    try:
        family = build_alpha_dna(expression)[0]["family_fingerprint"]
    except Exception:
        return {"family_fingerprint": "", "evidence": 0, "risk": 0.0, "avoid": False}
    row = index.get(family)
    if not row:
        return {"family_fingerprint": family, "evidence": 0, "risk": 0.0, "avoid": False}
    return dict(row)


def select_with_failure_memory(candidates: list[dict], n: int, *, index: dict[str, dict],
                               policy: str = "adaptive") -> tuple[list[dict], dict]:
    """Prefer candidates outside repeatedly failed measured families while keeping exploration safe.

    ``observe`` annotates only. ``adaptive`` avoids flagged motifs when alternatives exist but keeps
    enough candidates to make progress. ``avoid_failed`` is stricter and drops flagged motifs unless
    that would empty the whole batch. No policy changes measured fitness or fabricates evidence.
    """
    if not candidates or n <= 0:
        return [], {"policy": policy, "considered": len(candidates), "avoided": 0, "known": 0}
    mode = str(policy or "adaptive").lower()
    if mode not in {"observe", "adaptive", "avoid_failed"}: mode = "adaptive"
    annotated = []
    for pos, candidate in enumerate(candidates):
        row = dict(candidate); signal = candidate_failure_signal(str(row.get("expression") or ""), index)
        row["memory"] = signal; annotated.append((pos, row))
    known = sum(1 for _, r in annotated if int(r["memory"].get("evidence", 0)) > 0)
    flagged = sum(1 for _, r in annotated if bool(r["memory"].get("avoid")))
    if mode == "observe":
        picked = [r for _, r in annotated[:n]]
    else:
        # Risk is only a proposal prior. Stable original order is the final tie-breaker.
        ranked = sorted(annotated, key=lambda x: (bool(x[1]["memory"].get("avoid")),
                                                   float(x[1]["memory"].get("risk", 0.0)), x[0]))
        picked = [r for _, r in ranked if not r["memory"].get("avoid")][:n]
        if len(picked) < n and mode == "adaptive":
            ids = {id(x) for x in picked}
            picked.extend([r for _, r in ranked if id(r) not in ids][:n-len(picked)])
        if not picked:  # strict mode must never deadlock a run if the whole known space is flagged.
            picked = [ranked[0][1]]
    picked = picked[:n]
    avoided = max(0, min(len(annotated), n) - sum(1 for r in picked if r["memory"].get("avoid"))) if mode != "observe" else 0
    return picked, {"policy": mode, "considered": len(candidates), "selected": len(picked),
                    "known": known, "flagged": flagged, "avoided": avoided,
                    "selected_known": sum(1 for r in picked if int(r["memory"].get("evidence",0))>0),
                    "selected_flagged": sum(1 for r in picked if bool(r["memory"].get("avoid")))}


def research_memory(limit_families: int = 100, *, region: str = "", delay: int | None = None,
                    min_evidence: int = 3, fail_threshold: float = .80) -> dict:
    candidates, trials, config_map, dna_for = _load_memory_rows()
    families = defaultdict(lambda: {
        "candidate_fingerprints": set(), "trials": 0, "done": 0, "failed": 0,
        "explicit_passes": 0, "explicit_fails": 0, "fitness": [], "sharpe": [], "turnover": [],
        "regions": Counter(), "universes": Counter(), "neutralizations": Counter(),
    })
    operator_trials = Counter(); field_trials = Counter(); failures = Counter(); cache_hits = 0
    scoped_trials = 0

    for trial in trials:
        cfg = config_map.get(trial.configuration_fingerprint, {})
        if not _context_matches(cfg, region=region, delay=delay): continue
        scoped_trials += 1
        dna = dna_for(trial.candidate_fingerprint)
        family = dna.get("family_fingerprint") or f"unparsed:{trial.candidate_fingerprint}"
        row = families[family]
        row["candidate_fingerprints"].add(trial.candidate_fingerprint); row["trials"] += 1
        row["done"] += int(trial.status == "done"); row["failed"] += int(trial.status not in {"done", "pending", "running"})
        cache_hits += int(bool(trial.cache_hit))
        if trial.error_class: failures[trial.error_class] += 1
        result = _loads(trial.result_json, {})
        passed = _explicit_gate(result)
        if passed is True: row["explicit_passes"] += 1
        elif passed is False: row["explicit_fails"] += 1
        for metric in ("fitness", "sharpe", "turnover"):
            if result.get(metric) is not None: row[metric].append(result.get(metric))
        for key, bucket in (("region", "regions"), ("universe", "universes"), ("neutralization", "neutralizations")):
            value = cfg.get(key) or result.get(key) or (result.get("settings") or {}).get(key)
            if value: row[bucket][str(value)] += 1
        for op in set(dna.get("operators") or []): operator_trials[op] += 1
        for field in set(dna.get("fields") or []): field_trials[field] += 1

    risk_index = failure_index(region=region, delay=delay, min_evidence=min_evidence, fail_threshold=fail_threshold)
    family_rows = []
    for family, row in families.items():
        risk = risk_index.get(family, {})
        family_rows.append({
            "family_fingerprint": family, "candidate_count": len(row["candidate_fingerprints"]),
            "trials": row["trials"], "done": row["done"], "failed": row["failed"],
            "explicit_passes": row["explicit_passes"], "explicit_fails": row["explicit_fails"],
            "explicit_fail_rate": risk.get("fail_rate"), "memory_risk": risk.get("risk", 0.0),
            "avoid": bool(risk.get("avoid")), "fitness": _metric_summary(row["fitness"]),
            "sharpe": _metric_summary(row["sharpe"]), "turnover": _metric_summary(row["turnover"]),
            "regions": dict(row["regions"].most_common()), "universes": dict(row["universes"].most_common()),
            "neutralizations": dict(row["neutralizations"].most_common()),
        })
    family_rows.sort(key=lambda x: (x["trials"], x["candidate_count"]), reverse=True)
    failure_motifs = sorted((x for x in family_rows if x.get("avoid")),
                            key=lambda x: (float(x.get("memory_risk") or 0), x["trials"]), reverse=True)
    return {
        "scope": {"region": region or "all", "delay": delay},
        "candidate_count": len(candidates), "trial_count": scoped_trials,
        "completed_trials": sum(1 for x in trials if x.status == "done" and _context_matches(config_map.get(x.configuration_fingerprint, {}), region=region, delay=delay)),
        "cache_hits": cache_hits, "cache_hit_rate": (cache_hits / scoped_trials) if scoped_trials else 0.0,
        "failure_classes": dict(failures.most_common()),
        "top_operators_by_trial_presence": [{"operator": k, "trials": v} for k, v in operator_trials.most_common(50)],
        "top_fields_by_trial_presence": [{"field": k, "trials": v} for k, v in field_trials.most_common(50)],
        "families": family_rows[: max(1, min(int(limit_families), 1000))],
        "failure_motifs": failure_motifs[: max(1, min(int(limit_families), 1000))],
        "failure_policy": {"minimum_explicit_evidence": int(min_evidence), "fail_rate_threshold": float(fail_threshold),
                           "runtime_errors_count_as_performance_failure": False},
        "notes": [
            "Pass/fail memory uses only explicit stored gate outcomes; missing gate evidence is not inferred.",
            "Runtime/API errors remain operational failures and never poison a structural research family.",
            "Memory risk is a proposal prior only; measured BRAIN fitness remains the quality signal.",
        ],
    }
