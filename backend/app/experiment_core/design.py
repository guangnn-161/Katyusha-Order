from __future__ import annotations

import re
from typing import Any


def _days(value: Any, default: int = 20) -> int:
    m = re.search(r"\d+", str(value or ""))
    return max(1, int(m.group(0))) if m else default


def experiment_design(hypothesis: dict, *, region: str = "", delay: int = 1,
                      universe: str = "", instrument: str = "EQUITY") -> dict:
    """Create an explicit, machine-readable experiment protocol for a research thesis.

    This intentionally does not invent platform results. It turns the thesis into tests that
    downstream search/simulation can execute and records what would falsify/promote it.
    """
    horizon = _days(hypothesis.get("horizon"), 20)
    baseline = str(hypothesis.get("baseline") or "simple one-field rank/zscore baseline").strip()
    falsification = str(hypothesis.get("falsification") or hypothesis.get("falsification_rule") or
                         "abandon if the effect is unstable under simple perturbations and holdouts").strip()
    alternative = str(hypothesis.get("alternative_explanation") or "the result is a proxy for a common risk/style exposure").strip()
    transformation = str(hypothesis.get("transformation") or "minimal transformation consistent with the data nature").strip()
    neutralization = str(hypothesis.get("neutralization_rationale") or "compare raw and economically justified neutralized variants").strip()
    sign = str(hypothesis.get("sign") or "unknown").strip()
    return {
        "version": "experiment-design-v1",
        "context": {"instrument": instrument, "region": region, "delay": int(delay), "universe": universe},
        "primary_hypothesis": str(hypothesis.get("idea") or hypothesis.get("name") or "").strip(),
        "mechanism": str(hypothesis.get("mechanism") or hypothesis.get("thesis") or "").strip(),
        "expected_sign": sign,
        "expected_horizon_days": horizon,
        "baseline": baseline,
        "treatment": {
            "transformation": transformation,
            "neutralization": neutralization,
            "principle": "change one economically meaningful component at a time before adding interactions",
        },
        "ablations": [
            "remove the newest transformation/operator and re-run identical settings",
            "replace the selected field/mechanism component with the simplest valid baseline",
            "remove conditional/gating logic while preserving the core signal",
        ],
        "controls": [
            "matched settings and universe",
            "same delay and test period for paired comparisons",
            "complexity-matched simple alternative where feasible",
            f"explicit alternative explanation: {alternative}",
        ],
        "robustness": {
            "temporal_holdout": True,
            "parameter_sensitivity": True,
            "neutralization_sensitivity": True,
            "cross_context_transfer": True,
            "correlation_evidence": True,
            "paired_parent_ablation": True,
        },
        "falsification": falsification,
        "promotion_rule": (
            "promote only when baseline performance is accompanied by stability evidence and no single "
            "fragile parameter/operator accounts for the result"
        ),
        "stopping_rule": (
            "stop or redesign when repeated independent perturbations fail, the effect reverses without an "
            "economic explanation, or additional evaluations have low expected information value"
        ),
        "decision_states": ["continue", "revise", "invert", "combine", "abandon"],
    }
