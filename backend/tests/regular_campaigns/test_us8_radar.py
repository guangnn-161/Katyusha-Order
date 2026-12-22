from math import sin, cos

from app.regular_campaigns.directions import family_key, measure_sample, radar_families
from .us7_fixture import source, Fixture


def test_family_window_sign_weight_and_decay_are_invariant():
    profile, _ = source()
    a = family_key(profile, "reversal", "3 * ts_mean(close,5)")
    assert a == family_key(profile, "reversal", "-(ts_mean(open,22))")
    assert a != family_key(profile, "new-hypothesis", "ts_mean(close,5)")
    assert a != family_key(profile, "reversal", "ts_delta(close,5)")
    assert a != family_key(profile, "reversal", "ts_mean(news_a,5)")


def test_train_corr_missing_high_and_final_or_technical_error():
    profile, _ = source()
    transport = Fixture(profile)
    days = profile["periods"]["train"][:32]
    def raw(series):
        return {"train": {"source": "FIXTURE", "phase": "TRAIN", "dates": days, "period": [days[0], days[-1]],
                          "metrics": {"sharpe": 2.3, "fitness": 1.8}, "pnl_points": [
                              [day, series(i)] for i, day in enumerate(days)
                          ], "status": "PASS"}}
    row = {"trial": "subject", "expression": "ts_mean(close,22)", "settings": profile["settings"], "generation": 1}
    comparator = {"trial": "other", "settings": profile["settings"], "train": raw(sin)["train"]}
    policy = {"corr_cap": 0.7, "min_overlap_days": 20}
    measured = measure_sample(profile, transport.sources, row, raw(sin), [comparator], policy)
    assert measured["diverse"] is False and measured["reason"] == "TRAIN_CORR_VETO"
    changed = {**raw(sin), "final": {"metrics": {"self_corr": 0}}}
    assert measure_sample(profile, transport.sources, row, changed, [comparator], policy) == measured
    good = measure_sample(profile, transport.sources, row, raw(cos), [comparator], policy)
    assert good["diverse"] is True and good["eligible"] is True
    missing = measure_sample(profile, transport.sources, row, raw(cos), [], policy)
    assert missing["eligible"] is False and missing["reason"] == "TRAIN_CORR_UNVERIFIED"
    error = measure_sample(profile, transport.sources, row, {"status": "RATE_LIMITED", **raw(sin)}, [comparator], policy)
    assert error["sharpe"] is None and error["eligible"] is False


def test_radar_keeps_two_clusters_and_small_samples_after_guards():
    def record(i, sharpe, family):
        return dict(trial=str(i), event=i, family=family, sharpe=sharpe, quality=sharpe >= 1.2,
                    diverse=True, eligible=True, expression="ts_mean(close,5)", round=1)
    samples = [record(i, value, "wide") for i, value in enumerate([-3.] * 18 + [2.] * 6)]
    samples += [record(100, -3.0, "small")]
    report = radar_families(samples, sharpe_threshold=1.25, seed=42)
    assert report["small"]["signal"] == "YELLOW"
    wide = report["wide"]
    assert any(item["code"] == "BIMODALITY" and item["status"] == "TRIGGERED" for item in wide["guards"])
    assert wide["signal"] in {"GREEN", "YELLOW"}
