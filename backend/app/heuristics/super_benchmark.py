"""Controlled finite-grid and adaptive benchmarks for SuperAlpha trials."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import dataclass

from app.experiment_core.algorithms import MapElites, TPEOptimizer
from app.heuristics.catalog_guard import candidate_key, profile_fingerprint


@dataclass(frozen=True)
class SuperControlConfig:
    factor: str
    fixed_expression: str
    component_scope_id: str
    eligible_component_ids: list[str]
    expected_component_ids: list[str] | None
    expected_component_count: int
    cohort_rule: str
    trial_cap: int
    candidate_values: list[str]


def validate_super_control(control: SuperControlConfig, profile_key: str) -> None:
    context = f"Invalid Super control for profile {profile_key}"
    if control.factor not in {"COMBO", "SELECTION"}:
        raise ValueError(f"{context}: factor must be COMBO or SELECTION")
    if not control.fixed_expression.strip():
        raise ValueError(f"{context}: fixed_expression must be non-empty")
    expected = control.expected_component_ids
    if control.factor == "COMBO" and expected is None:
        raise ValueError(f"{context}: expected_component_ids are required for COMBO")
    if expected is not None and control.expected_component_count != len(expected):
        raise ValueError(f"{context}: expected_component_count must match expected_component_ids")
    if control.trial_cap < 1:
        raise ValueError(f"{context}: trial_cap must be at least 1")


def _trial_template(
    control: SuperControlConfig, profile: dict, base_settings: dict, arm: str
) -> dict:
    profile_key = profile_fingerprint(profile)
    validate_super_control(control, profile_key)

    settings = {**base_settings, **profile.get("settings", {})}
    for key in ("region", "universe", "delay", "neutralization"):
        if key in profile:
            settings[key] = profile[key]
    if "instrument" in profile:
        if "instrument" in settings:
            settings["instrument"] = profile["instrument"]
        settings["instrumentType"] = profile["instrument"]

    return deepcopy({
        "arm": arm,
        "factor": control.factor,
        "fixed_expression": control.fixed_expression,
        "component_scope_id": control.component_scope_id,
        "eligible_component_ids": control.eligible_component_ids,
        "expected_component_ids": control.expected_component_ids,
        "expected_component_count": control.expected_component_count,
        "cohort_rule": control.cohort_rule,
        "trial_cap": control.trial_cap,
        "profile": profile,
        "profile_key": profile_key,
        "settings": settings,
    })


def _build_trial(template: dict, value: str, number: int) -> dict:
    trial = deepcopy(template)
    varied = trial["factor"].lower()
    fixed = "selection" if varied == "combo" else "combo"
    trial[varied] = value
    trial[fixed] = trial["fixed_expression"]
    trial["trial_key"] = f"{trial['arm']}:{number}"
    trial["candidate_key"] = candidate_key(
        "SUPER", None, trial["selection"], trial["combo"], trial["settings"]
    )
    trial["evidence_status"] = "PENDING"
    return trial


def _candidate_values(control: SuperControlConfig) -> list[str]:
    # Candidate identity ignores outer whitespace while retaining the original spelling.
    values: dict[str, str] = {}
    for expression in control.candidate_values:
        values.setdefault(expression.strip(), expression)
    return list(values.values())


def build_finite_grid_trials(
    control: SuperControlConfig, *, profile: dict, base_settings: dict
) -> list[dict]:
    template = _trial_template(control, profile, base_settings, "super_grid")
    return [
        _build_trial(template, value, number)
        for number, value in enumerate(_candidate_values(control)[: control.trial_cap], 1)
    ]


def build_tpe_map_elites_trials(
    control: SuperControlConfig,
    *,
    profile: dict,
    base_settings: dict,
    seed: int,
    evaluator: Callable[[dict], dict | float | None],
) -> list[dict]:
    """Evaluate proposals in order, with optional score and 2D descriptor feedback.

    Mapping results can carry BRAIN acceptance and evidence fields. A numeric
    result supplies only a score. Finite scores feed TPE and MAP-Elites, and
    returned rows identify the final archive elites with is_elite.
    """
    template = _trial_template(control, profile, base_settings, "super_adaptive")
    values = _candidate_values(control)
    if not values:
        return []

    factor = template["factor"].lower()
    optimizer = TPEOptimizer({factor: values}, seed=seed)
    archive = MapElites()
    remaining = dict.fromkeys(values)
    positions = {value: index for index, value in enumerate(values)}
    trials = []
    for number in range(1, min(template["trial_cap"], len(values)) + 1):
        for _ in range(8):
            value = optimizer.suggest()[factor]
            if value in remaining:
                break
        else:
            # Categorical TPE may keep suggesting a value already evaluated.
            value = next(iter(remaining))
        remaining.pop(value)

        proposal = _build_trial(template, value, number)
        result = evaluator(deepcopy(proposal))
        feedback = deepcopy(result) if isinstance(result, dict) else {"score": result}
        evidence_status = feedback.get("evidence_status", "PENDING")
        trial = {**feedback, **proposal, "evidence_status": evidence_status}
        trials.append(trial)

        score = feedback.get("score")
        if score is None or not math.isfinite(score):
            continue
        optimizer.observe({factor: value}, score)
        descriptor = feedback.get("descriptor")
        if descriptor is None:
            descriptor = (positions[value] / max(1, len(values) - 1), 0.5)
        archive.add(trial, descriptor, score)

    elite_keys = {trial["trial_key"] for trial in archive.elites()}
    for trial in trials:
        trial["is_elite"] = trial["trial_key"] in elite_keys
    return trials


def _evidence_outcome(
    control: SuperControlConfig,
    *,
    locked_profile_key: str,
    observed_profile_key: str,
    selection: str,
    combo: str,
    verified_component_ids: list[str] | None,
    verified_component_count: int | None,
    source_ref: str | None,
) -> tuple[str, str, str | None]:
    if observed_profile_key != locked_profile_key:
        return "CONTEXT_MISMATCH", "context_mismatch", "profile_mismatch"
    if control.factor == "COMBO" and selection != control.fixed_expression:
        return "CONTEXT_MISMATCH", "context_mismatch", "fixed_selection_mismatch"
    if control.factor == "SELECTION" and combo != control.fixed_expression:
        return "CONTEXT_MISMATCH", "context_mismatch", "fixed_combo_mismatch"
    if verified_component_ids is None or verified_component_count is None or not source_ref:
        return "INCOMPLETE", "missing_components", "missing_component_identity_or_count"

    observed = set(verified_component_ids)
    if control.factor == "COMBO":
        if verified_component_count != control.expected_component_count:
            return "CONTEXT_MISMATCH", "cohort_mismatch", "component_count_mismatch"
        if observed != set(control.expected_component_ids or []):
            return "CONTEXT_MISMATCH", "cohort_mismatch", "component_identity_mismatch"
    else:
        if not observed.issubset(control.eligible_component_ids):
            return "CONTEXT_MISMATCH", "cohort_mismatch", "ineligible_component_ids"
        if verified_component_count != len(observed):
            return "CONTEXT_MISMATCH", "cohort_mismatch", "component_count_mismatch"
        if verified_component_count < max(1, control.expected_component_count):
            return "CONTEXT_MISMATCH", "cohort_mismatch", "component_count_below_minimum"
    return "VERIFIED", "matched", None


def verify_super_trial_evidence(
    *,
    trial_key: str,
    account_id: str,
    candidate_id: str,
    control: SuperControlConfig,
    locked_profile_key: str,
    observed_profile_key: str,
    selection: str,
    combo: str,
    verified_component_ids: list[str] | None,
    verified_component_count: int | None,
    source_ref: str | None,
) -> dict:
    validate_super_control(control, locked_profile_key)
    status, state, reason = _evidence_outcome(
        control,
        locked_profile_key=locked_profile_key,
        observed_profile_key=observed_profile_key,
        selection=selection,
        combo=combo,
        verified_component_ids=verified_component_ids,
        verified_component_count=verified_component_count,
        source_ref=source_ref,
    )
    return {
        "trial_key": trial_key,
        "account_id": account_id,
        "candidate_id": candidate_id,
        "factor": control.factor,
        "profile_key": locked_profile_key,
        "selection": selection,
        "combo": combo,
        "eligible_component_ids": list(control.eligible_component_ids),
        "expected_component_ids": deepcopy(control.expected_component_ids),
        "expected_component_count": control.expected_component_count,
        "verified_component_ids": (
            list(dict.fromkeys(verified_component_ids)) if verified_component_ids is not None else None
        ),
        "verified_component_count": verified_component_count,
        "evidence_status": status,
        "evidence_state": state,
        "evidence_reason": reason,
        "source_ref": source_ref,
    }


def summarize_super_comparison(
    grid_trials: Iterable[dict], adaptive_trials: Iterable[dict], *, trial_cap: int
) -> dict:
    """Summarize both arms using explicit BRAIN acceptance independently of evidence."""
    if trial_cap < 1:
        raise ValueError("trial_cap must be at least 1")

    comparison = {"trial_cap": trial_cap, "caveats": []}
    for arm, trials in (("super_grid", grid_trials), ("super_adaptive", adaptive_trials)):
        counts: Counter[str] = Counter()
        accepted_count = 0
        for trial in trials:
            accepted = trial.get("brain_accepted", trial.get("accepted", False))
            accepted_count += accepted is True
            counts[trial.get("evidence_status", "PENDING")] += 1
        if accepted_count > trial_cap:
            raise ValueError(f"{arm} accepted {accepted_count} trials above the cap of {trial_cap}")

        matched_count = counts["VERIFIED"]
        incomplete_count = counts["INCOMPLETE"]
        mismatch_count = counts["CONTEXT_MISMATCH"]
        caveats = []
        if incomplete_count:
            caveats.append(f"{incomplete_count} trial(s) had incomplete component evidence.")
        if mismatch_count:
            caveats.append(f"{mismatch_count} trial(s) had a context or cohort mismatch.")
        if not matched_count:
            caveats.append("No verified trials in the matched sample.")
        comparison[arm] = {
            "accepted_count": accepted_count,
            "matched_count": matched_count,
            "incomplete_count": incomplete_count,
            "mismatch_count": mismatch_count,
            "caveats": caveats,
        }
        comparison["caveats"].extend(f"{arm}: {caveat}" for caveat in caveats)
    return comparison
