
"""Deterministic TWN 40/40 experiment with receipt-backed synthetic transport."""
from app.regular_campaigns import dossier
from .fake_transport import FakeTransport, provider
from .us3_fixture import Case

COMMON = ["rank(close)", *[f"rank(ts_delta(close,{i}))" for i in range(6, 15)]]
A_ONLY = ["rank(open)", *[f"rank(ts_delta(vwap,{i}))" for i in range(21, 42)]]
B_ONLY = ["rank(volume)", *[f"rank(ts_delta(volume,{i}))" for i in range(21, 42)]]


def comparison_sources():
    available = provider()
    profile = available.profiles["twn-d1"]
    pool = available.pools["twn-sample"]
    pool.update(expressions=A_ONLY + COMMON + B_ONLY, corpus=[], label="TWN · fixture A/B 40/40")
    pool["comparison"] = {
        "a_order": A_ONLY + COMMON + B_ONLY,
        "train_priorities": {expression: {"score": 2 if expression in B_ONLY else 1, "source": "saved_train",
                                        "dates": profile["periods"]["train"]} for expression in B_ONLY + COMMON},
    }
    return available


def synthetic_case(sessions, directory, clock, *, multiplier=1):
    sources = comparison_sources()
    return Case(sessions, directory, clock, auto=True, sources=sources, fixture=ABFixture(sources, multiplier),
                draft_override={"mode": "AB", "budget": 40, "pilot": 32, "rescue": 0, "robustness": 8})


class ABFixture(FakeTransport):
    def __init__(self, sources, multiplier):
        super().__init__()
        self.profile = sources.profiles["twn-d1"]
        self.multiplier = multiplier

    def eval_candidate(self, row, *, is_reused=False):
        evidence = super().eval_candidate(row, is_reused=is_reused)
        expression = row["expression"]
        rank = 2.9 if expression in {A_ONLY[0], B_ONLY[0]} else 2.6 if expression == COMMON[0] else 0.6
        for phase in ("train", "validation"):
            evidence[phase]["metrics"].update(fitness=rank, sharpe=rank + 0.1)
            evidence[phase]["status"] = "PASS" if rank >= 1.25 else "FAIL"
            for gate in evidence[phase]["gates"]:
                metric = evidence[phase]["metrics"][gate["code"].lower()]
                gate.update(observed=metric, verdict="PASS" if metric >= gate["threshold"] else "FAIL")
        dates = self.profile["periods"]["final"]
        family = 1 if "volume" in expression else 0
        daily = [self.multiplier * (0.02 + (i % (5 + family) - 2) * 0.03) for i, _ in enumerate(dates)]
        evidence["final"] = dict(source="FIXTURE", phase="FINAL", dates=dates, period=[dates[0], dates[-1]],
                                 metrics={}, pnl_points=list(map(list, zip(dates, daily))), status="PASS")
        evidence["whole_is"] = {"fitness": self.multiplier * -900}
        return evidence

    def native_check(self, candidate, evidence, lock):
        result = super().native_check(candidate, evidence, lock)
        pass_id = "root-" + str(len(A_ONLY) + 1)
        if candidate["candidate_id"] != pass_id:
            result["verdict"] = "FAIL"
            result["checks"][1].update(result="FAIL", value=0.85)
        return result


def run_pilot(case, *, notify=None, max_sweeps=100):
    for cycle in range(max_sweeps):
        case.worker.sweep()
        if case.view()["state"] == "COMPLETED":
            return case.view()["result"]["comparison"]
        for work in case.jobs():
            if work["status"] == "QUEUED" and work["approval"] is None:
                case.approve("DISPATCH", job=work)
            elif work["status"] in {"POLLING", "RECEIPT_KNOWN"} and (
                        not work["approval"] or "TRACK_RECEIPT" not in work["approval"]["allowed_operations"]):
                case.approve("TRACK_RECEIPT", job=work)
        if notify:
            notify(case, cycle)
    raise AssertionError(case.jobs())
