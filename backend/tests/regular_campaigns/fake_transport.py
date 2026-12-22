"""Synthetic responses for the TWN acceptance scenario."""
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from itertools import accumulate

from app.quality_guards.ast_dedup import core_hash, parse_fastexpr
from app.regular_campaigns.pool import SavedSources
from app.rescue_tuner.robustness import variant_hash
from .fixtures import DEMO


def days(year, count):
    start = date(year, 1, 1)
    return [(start + timedelta(days=x)).isoformat() for x in range(count)]


def provider():
    profile = deepcopy(DEMO["profile"])
    profile.update(label="TWN · TOP500 · D1 · INDUSTRY", periods=deepcopy(DEMO["periods"]),
                   thresholds={"sharpe": 1.25, "fitness": 1.0},
                   weight_bands={"pass_max": 0.1, "is_max": 0.2, "pass_comparator": "<=", "is_comparator": "<="})
    profile["periods"]["final"] = ["2023-12-29", *days(2024, 126), *days(2025, 126)]
    levels = {"decay": [3, 4, 5, 10, 12, 13, 15], "neutralization": ["INDUSTRY", "MARKET"],
              "truncation": [0.07, 0.08, 0.09], "maxTrade": ["OFF", "ON"]}
    profile["domains"] = {key: {"verified": True, "levels": vals} for key, vals in levels.items()}
    profile["settings_levels"] = {"verified": True, "levels": levels}
    profile["field_metadata"] = {key: {"verified": True, "triples": [["TWN", 1, "TOP500"]]}
                                 for key in profile["fields"]}
    profile["rationales"] = {
        "setting:" + key: "Kiểm tra độ nhạy của alpha với thay đổi nhỏ quanh thông số đã chọn."
        for key in levels
    }
    profile["synthetic"] = True
    profile["probe_min_train_days"] = {"EVOLUTION": 2, "HEURISTICS": 2}
    profile["probe_fields"] = {field: {"type": "MATRIX", "dataset": "pv1", "verified": True} for field in profile["fields"]}
    pool = {**DEMO["pool"], "owner": profile["owner"], "region": "TWN", "label": "Pool TWN giả lập",
            "profile_ref": "twn-d1", "catalog_version": profile["version"]}
    probe = saved_gen1(profile)
    pool["memetic_gen1"] = [probe, dict(probe, term_id="not-gen1", phase="mutation")]
    return SavedSources({"twn-d1": profile}, {"twn-sample": pool})


def saved_gen1(profile):
    from app.regular_campaigns.adapters.probes import matching_profile

    dates = profile["periods"]["train"]
    return dict(account_id=profile["owner"], phase="probe", generation=1,
                term_id="memetic-twn-close-1", dataset="pv1", field="close", field_type="MATRIX",
                profile=matching_profile(profile), expression="rank(close)", pnl_source="saved_pnl",
                pnl_source_ref="fixture-pnl-Gen1", pnl_points=[[day, value] for day, value in zip(dates, [0.1, 0.0, 0.2])],
                provenance=dict(source="memetic", generation=1, label="CLEAN", verified=True,
                                source_run_id="fixture-memetic-twn", source_ref="twn-gen1-close",
                                evidence_window={"start": dates[0], "end": dates[-1]}))


class FakeTransport:
    sources = {"FIXTURE"}

    def __init__(self, *, allow_rescue=True):
        self.sends = []
        self.allow_rescue = allow_rescue

    def safety(self, profile):
        return {"cores": [{"core_hash": core_hash(parse_fastexpr(
            "rank(high)", known_fields=set(profile["fields"]))), "reason": "fixture"}]}

    def calendar(self, profile):
        return profile["periods"]["final"], [2024, 2025]

    def approves(self, kind, subject, seal):
        if not seal or len(seal) != 64:
            return False
        # The fixture grants one repair identified by the deterministic proposal. It
        # also grants exact perturbations for the first shortlist alpha, not its child.
        return (kind == "rescue" and self.allow_rescue and subject["settings"]["decay"] == 12
                or kind == "robustness" and subject["candidate"] == "root-1")

    @staticmethod
    def wire_settings(settings):
        return {key: float(v) if isinstance(v, Decimal) else v for key, v in settings.items()}

    def eval_candidate(self, row, *, is_reused=False):
        expr = row["expression"]
        is_repair = bool(row.get("parent"))
        low = expr == "rank(volume)" and not is_repair
        qualitatively_poor = expr in {"close / close", "rank(vwap)"}
        fitness = 0.8 if low else 0.6 if qualitatively_poor else 1.45 if is_repair else 1.8
        sharpe = 1.8 if low else 0.7 if qualitatively_poor else 1.7 if is_repair else 2.0
        values = {"fitness": fitness, "sharpe": sharpe, "turnover": 0.5 if low else 0.12,
                  "returns": 0.12, "max_weight": 0.07, "self_corr": 0.0}
        gates = [{"code": key.upper(), "kind": "QUALITY", "applicability": "APPLICABLE",
                  "observed": values[key], "threshold": threshold, "comparator": ">=", "verified": True,
                  "verdict": "PASS" if values[key] >= threshold else "FAIL"}
                 for key, threshold in {"fitness": 1.0, "sharpe": 1.25}.items()]
        periods = DEMO["periods"]
        evidence = {}
        for phase in ("train", "validation"):
            window = periods[phase]
            evidence[phase] = dict(source="FIXTURE", phase=phase.upper(), metrics=values,
                                   period=[window[0], window[-1]], dates=window,
                                   pnl_points=[[day, value] for day, value in zip(window, (0.12, 0.0, 0.09))],
                                   status="FAIL" if any(g["verdict"] == "FAIL" for g in gates) else "PASS",
                                   gates_complete=True, gates=gates)
        if is_reused:
            evidence["reference"] = "twn-frozen-history-v1"
        return evidence

    def reuse_saved(self, row, profile):
        if row["expression"] == "rank(vwap)" and row["settings"] == profile["settings"]:
            return self.eval_candidate(row, is_reused=True)
        return None

    def simulate(self, row, *, step, job, trial):
        self.sends.append((step, trial))
        if step == "robustness":
            variant = row["variant"]
            effect = 0.015 if variant["kind"] == "FLIP" else 0.20
            evidence = self.pnl(row["plan"], variant["variant_id"], effect)
        else:
            evidence = self.eval_candidate(row)
        return dict(job=job, trial=trial, receipt=f"SYNTH-{len(self.sends):03d}", received=True, evidence=evidence)

    def pnl(self, plan, identity, mean):
        calendar = provider().profiles["twn-d1"]["periods"]["final"]
        levels = list(accumulate([0, *[mean + (-1)**j for j in range(len(calendar) - 1)]]))
        return dict(verified=True, fingerprint=plan["fingerprint"], variant_id=identity,
                    period=plan["holdout_period"], state="COMPLETED",
                    pnl=dict(kind="cumulative", status="OK", verified=True, calendar_dates=calendar,
                             records=[[d, v] for d, v in zip(calendar, levels, strict=True)], missing_dates=[]))

    def baseline(self, row, plan):
        identity = variant_hash(plan["fingerprint"], plan["expression"], plan["base_settings"])
        return self.pnl(plan, identity, 0.20)

    def native_check(self, candidate, evidence, lock):
        assert len(lock) == 64
        return {"verdict": "PASS", "alpha_id": "FIXTURE-" + candidate["candidate_id"],
                "ac10_submit_locked": False, "checks": [
                    {"name": "SELF_CORRELATION", "result": "PASS", "value": 0.0},
                    {"name": "PROD_CORRELATION", "result": "PASS", "value": 0.25},
                ]}
