from math import cos, sin

from .fake_transport import FakeTransport, days, provider, saved_gen1


def direction(kind, **options):
    return {"kind": kind, "origin": "GEN1" if kind.startswith("MEMETIC") else "PILOT",
            "seed": 42, "seed_count": 1, "generations": 1, "sim_cap": 1, "local_cap": 32,
            "per_line": 2, "max_workers": 1, "mixed": False, "mutation": False, "drop_term": False, **options}


def series(dates, index=0):
    return [[day, 0.18 + 0.9 * sin(i * (0.42 + index * 0.31))]
            for i, day in enumerate(dates)]


def source(*, full=False):
    src = provider()
    profile = src.profiles["twn-d1"]
    profile["periods"]["train"] = dates = days(2019, 760)
    pool = src.pools["twn-sample"]
    probe_fields = dict(close="pv1", open="pv1", vwap="pv1", volume="pv1", news_a="news1", news_b="news1")
    profile["fields"] = sorted(set(profile["fields"]) | probe_fields.keys())
    profile["probe_fields"].update({f: {"type": "MATRIX", "dataset": dataset, "verified": True}
                                    for f, dataset in probe_fields.items()})
    pool["expressions"] = ["ts_mean(close,22)", "ts_mean(open,40)"]
    terms = []
    for i, (field, dataset) in enumerate(probe_fields.items()):
        term = {**saved_gen1(profile), "term_id": "gen1-" + field, "field": field, "dataset": dataset,
                "expression": f"rank({field})", "pnl_points": series(dates, i),
                "train_metrics": {"fitness": 1.3, "sharpe": 2, "turnover": 0.18, "returns": 0.19}}
        terms.append(term)
    pool["memetic_gen1"] = [*terms, {**terms[0], "term_id": "bad-child", "mutation": True}]
    return (profile, pool, src) if full else (profile, pool)


class Fixture(FakeTransport):
    def __init__(self, profile):
        super().__init__(allow_rescue=False)
        self.profile = profile

    def eval_candidate(self, row, *, is_reused=False):
        values = super().eval_candidate(row, is_reused=is_reused)
        for phase in ("train", "validation"):
            date_list = self.profile["periods"][phase]
            evidence = values[phase]
            evidence.update(dates=date_list, period=[date_list[0], date_list[-1]], status="PASS",
                            pnl_points=series(date_list, sum(ord(c) for c in row["expression"]) % 7))
            evidence["metrics"] = {**evidence["metrics"], "fitness": 1.8, "sharpe": 2.3}
        # A proposal engine must never consume this.
        values["final"] = {"metrics": {"fitness": 999.0}, "pnl_points": []}
        return values


def combo_case():
    profile, _ = source()
    dates = profile["periods"]["train"]
    scope = {"account_id": profile["owner"], "region": profile["region"]}
    parents = []
    for role, signal in enumerate(("rank(close)", "rank(open)")):
        points = [[day, 0.20 + (sin(i * 0.65) if role == 0 else cos(i * 0.27))]
                  for i, day in enumerate(dates)]
        parents.append({"ref": f"root-{role+1}", "expression": signal, "settings": profile["settings"],
                        "train": {"period": [dates[0], dates[-1]], "dates": dates, "pnl_points": points,
                                  "metrics": {"returns": 0.2, "turnover": 0.12, "fitness": 0.4}}})
    snapshot = {**scope, "as_of": "2026-12-09T23:50:00+00:00", "ttl_hours": 1, "status": "COMPLETE",
                "coverage_json": {"pagination_complete": True}, "alphas_json": []}
    return profile, parents, scope, snapshot
