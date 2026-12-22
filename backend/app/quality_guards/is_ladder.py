"""Evaluate the nine IS status steps against verified context-specific evidence."""

from __future__ import annotations

from collections.abc import Mapping
from math import isfinite, isnan
from operator import ge, gt, le, lt
from sys import float_info


RULE_VERSION = 1
_COMPARATORS = {">=": ge, ">": gt, "<=": le, "<": lt}
_GRADES = {3: "0.75", 4: "0.85", 5: "1.00"}


def _number(value):
    return type(value) is float and isfinite(value) or type(value) is int and abs(value) <= float_info.max


def _raw_evidence(value):
    if isinstance(value, float) and not isfinite(value):
        return {"kind": "NAN" if isnan(value) else "POS_INF" if value > 0 else "NEG_INF"}
    if isinstance(value, Mapping):
        return {key: _raw_evidence(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_raw_evidence(item) for item in value]
    return value


def _exceeds(value, boundary):
    return value > boundary if _number(value) else None


def _any_verified(left, right):
    if left is True or right is True:
        return True
    if left is False and right is False:
        return False
    return None


def evaluate_is_ladder(
    metrics, *, weight_bands=None, sharpe_min=None, fitness_min=None, self_corr_max=0.70,
    subuniverse_rule=None, correlation_equivalent=False, source=None,
):
    """Return summary and payload for a verified IS metric bundle.

    Threshold tables are keyed by verified integer delays. Weight bands supply
    pass_max, is_max, pass_comparator and is_comparator. The sub-universe rule
    supplies threshold, comparator and the verified platform verdict. Both rules
    can carry their own source and version alongside the metric bundle source.
    """
    weight_bands = {} if weight_bands is None else dict(weight_bands)
    subuniverse_rule = {} if subuniverse_rule is None else dict(subuniverse_rule)
    sharpe_min = {} if sharpe_min is None else dict(sharpe_min)
    fitness_min = {} if fitness_min is None else dict(fitness_min)
    delay = metrics.get("delay")
    verified_delay = type(delay) is int and delay >= 0
    minimum_sharpe = sharpe_min.get(delay) if verified_delay else None
    if not _number(minimum_sharpe) or minimum_sharpe <= 0:
        minimum_sharpe = None
    turnover = metrics.get("turnover")
    correlation = metrics.get("correlation")
    if correlation is None and correlation_equivalent is True:
        correlation = metrics.get("self_corr")
    illiquid = metrics.get("universe_illiquid")
    first_failure = None
    steps = []

    def add_step(key, activation, observed, threshold, comparator, remedy, *, evidence_rule=None):
        nonlocal first_failure
        number = len(steps) + 1
        condition = {True: "ACTIVE", False: "INACTIVE", None: "UNKNOWN"}[activation]
        if first_failure is not None:
            condition = "MASKED"
        row = {"step": number, "key": key, "condition": condition, "observed": _raw_evidence(observed),
               "threshold": threshold if _number(threshold) else None, "comparator": comparator,
               "margin": None, "weight_band": None, "remedy": None,
               "source": (evidence_rule or {}).get("source", source)}
        steps.append(row)

        def verdict(status, code, reason):
            row.update(verdict=status, reason_code=code, reason=reason)

        if condition == "MASKED":
            verdict("NOT_EVALUATED", "MASKED_AFTER_FAILURE", f"masked by step {first_failure}")
            return
        if condition == "INACTIVE":
            verdict("CONDITION_INACTIVE", "CONDITION_FALSE", "The activation condition is false.")
            return
        if condition == "UNKNOWN":
            verdict("NOT_EVALUATED", "CONDITION_UNKNOWN", "The activation condition lacks verified evidence.")
            return
        if not _number(observed):
            verdict("NOT_EVALUATED", "MISSING_METRIC", "A finite verified measurement is required.")
            return
        if not _number(threshold) or comparator not in _COMPARATORS or (
            evidence_rule and (evidence_rule.get("verified") is False or evidence_rule.get("conflicting"))
        ):
            reason = ("A verified threshold for this delay is unavailable." if number in (3, 4, 5, 6)
                      else "The applicable context-specific requirement is unavailable.")
            verdict("NOT_EVALUATED", "MISSING_REQUIREMENT", reason)
            return

        clears = _COMPARATORS[comparator](observed, threshold)
        band = None
        if key == "max_weight":
            pass_max = evidence_rule.get("pass_max")
            pass_comparator = evidence_rule.get("pass_comparator")
            if (not _number(pass_max) or comparator not in {"<=", "<"} or pass_comparator not in {"<=", "<"}
                    or pass_max > threshold or (pass_max == threshold and pass_comparator == "<=" and comparator == "<")):
                verdict("NOT_EVALUATED", "UNVERIFIED_WEIGHT_BANDS", "Verified, consistent weight bands are required.")
                return
            band = "FAIL_IS"
            if clears:
                band = "PASS" if _COMPARATORS[pass_comparator](observed, pass_max) else "WARN_OS"
        if key == "subuniverse_sharpe":
            platform_verdict = evidence_rule.get("verdict")
            if platform_verdict not in ("PASS", "FAIL"):
                verdict("NOT_EVALUATED", "MISSING_PLATFORM_VERDICT", "A verified sub-universe verdict is required.")
                return
            if clears != (platform_verdict == "PASS"):
                verdict("NOT_EVALUATED", "CONFLICTING_PLATFORM_VERDICT",
                        "The sub-universe comparison conflicts with the platform verdict.")
                return

        row["weight_band"] = band
        if clears:
            if band == "WARN_OS":
                verdict("PASS", "WARN_OS", "The IS weight requirement clears with an OS concentration warning.")
            else:
                verdict("PASS", "REQUIREMENT_CLEARED", "The measurement clears the requirement.")
            return
        margin = threshold - observed if comparator in {"<=", "<"} else observed - threshold
        row.update(margin=margin, remedy=remedy)
        verdict("FAIL", "REQUIREMENT_FAILED", "The measurement fails the requirement.")
        first_failure = number

    add_step("max_weight", True, metrics.get("max_weight"), weight_bands.get("is_max"),
             weight_bands.get("is_comparator"), "Reduce weight concentration across instruments.",
             evidence_rule=weight_bands)
    add_step("self_corr", True, metrics.get("self_corr"), self_corr_max, "<=",
             "Reduce similarity to the comparator alpha.")
    sharpe = metrics.get("sharpe")
    sharpe_steps = (
        ("sharpe_075", True, 0.75, "Review the signal to close the measured Sharpe shortfall."),
        ("sharpe_085", _exceeds(turnover, 0.10), 0.85, "Review the signal or reduce the turnover activating this rung."),
        ("sharpe_100", _any_verified(_exceeds(turnover, 0.30), _exceeds(correlation, 0.30)), 1.00,
         "Review the signal or reduce the turnover or correlation activating this rung."),
    )
    for key, activation, multiplier, remedy in sharpe_steps:
        requirement = None if minimum_sharpe is None else multiplier * minimum_sharpe
        add_step(key, activation, sharpe, requirement, ">=", remedy)
    add_step("fitness", True, metrics.get("fitness"), fitness_min.get(delay) if verified_delay else None,
             ">=", "Review signal efficiency and turnover to improve Fitness.")
    add_step("delay1_sharpe", delay == 0 if verified_delay else None, metrics.get("delay1_sharpe"),
             sharpe, "<=", "Try Delay-1, which has the higher measured Sharpe.")
    add_step("subuniverse_sharpe", True, metrics.get("subuniverse_sharpe"), subuniverse_rule.get("threshold"),
             subuniverse_rule.get("comparator"), "Check sub-universe coverage and signal robustness.",
             evidence_rule=subuniverse_rule)
    add_step("illiquid_after_cost_sharpe", illiquid if type(illiquid) is bool else None,
             metrics.get("illiquid_after_cost_sharpe"), 0.0, ">",
             "Reduce trading costs or retest signal robustness in the illiquid universe.")

    highest = max((step["step"] for step in steps if step["step"] in _GRADES and step["verdict"] == "PASS"), default=0)
    grade = _GRADES.get(highest)
    next_step = steps[first_failure - 1] if first_failure else next(
        (step for step in steps[highest:] if step["verdict"] == "NOT_EVALUATED"), None,
    )
    if next_step is None:
        next_requirement = {"step": None, "status": "COMPLETE", "margin": None, "reason": None}
    else:
        next_requirement = {"step": next_step["step"], "status": next_step["verdict"],
                            "margin": next_step["margin"], "reason": next_step["reason"]}
    return {
        "summary": {"first_failed_step": first_failure, "first_failure_step": first_failure,
                    "highest_sharpe_grade": grade, "clears_at": grade, "next_requirement": next_requirement},
        "payload": {"steps": steps, "rule_version": RULE_VERSION, "evidence": _raw_evidence({
            "metrics": metrics, "weight_bands": weight_bands, "sharpe_min": sharpe_min, "fitness_min": fitness_min,
            "self_corr_max": self_corr_max, "subuniverse_rule": subuniverse_rule, "source": source,
            "correlation_equivalent": correlation_equivalent, "effective_correlation": correlation,
        })},
    }
