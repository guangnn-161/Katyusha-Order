"""Spec 027 T016 offline overfit reports through the public REST API."""

import math
import random
from collections import Counter
from datetime import date, timedelta
from itertools import combinations
from statistics import NormalDist, mean, stdev

import pytest

from test_ops_center_027 import (
    A, B, EUR, NOW, USA, cmd, iso, migrated_db, offline, scenario,
)

EVALUATE = "/overfit/evaluate"
REPORTS = "/overfit/reports"
PERIOD = {"from": "2026-01-01T00:00:00.000000Z", "to": iso(NOW)}
TOLERANCE = 0.000001
RETURNS = [-2, 3, 1, -1, 5, 2, 7, 1]
CONFIGURATIONS = {
    "a": [-5, -6, 3, 2, 2, 3, 1, 9, -9, -1, 1, 3],
    "b": [-8, -8, -2, -2, 9, -3, -5, -5, 1, -9, -7, -1],
    "c": [-9, 0, -5, 4, -7, -3, -8, 1, 9, -6, -9, 1],
}
BASIS = "daily-unannualized"


def approx(value):
    return pytest.approx(value, rel=0, abs=TOLERANCE)


def sessions(count, preceding=date(2026, 1, 1)):
    days = []
    day = preceding
    while len(days) < count:
        day += timedelta(days=1)
        if day.weekday() < 5:
            days.append(day.isoformat())
    return days


def set_policy(s, revision=0, **changes):
    s.request("PATCH", "/policy", json=cmd(revision, reason="Offline oracle fixture", changes=changes))


def seed_campaign(s, days, *, configurations=None, **facts):
    return s.save("CAMPAIGN", "campaign", **({
        "as_of": iso(NOW),
        "calendar": {"verified": True, "sessions": days, "preceding_session": "2026-01-01"},
        "configurations": CONFIGURATIONS if configurations is None else configurations,
        "trials_complete": True,
        "trials": [trial("winner", 0.8), trial("loser-a", -0.25), trial("loser-b", 0.2)],
        "source_refs": ["campaign-trial-ledger"],
    } | facts))


def trial(identifier, score, basis=BASIS):
    return {"id": identifier, "sr": score, "basis": basis, "verified": True}


def seed_candidate(s, identifier="alpha", **facts):
    return s.save("CANDIDATE", identifier, **({
        "alpha_id": identifier, "campaign_ref": "campaign", "returns": RETURNS,
        "returns_verified": True, "basis": BASIS,
    } | facts))


def evaluate(s, campaign, candidate, **fields):
    report = s.post(EVALUATE, cmd(region=s.state.region, campaign_ref=campaign,
                                  candidate_ref=candidate, period=PERIOD, **fields))
    assert report["brain_calls"] == 0
    return report


def dsr_reference(returns, trial_sharpes):
    normal = NormalDist()
    center = mean(returns)
    m2, m3, m4 = (mean((x - center) ** order for x in returns) for order in (2, 3, 4))
    sr = center / stdev(returns)
    skew, kurtosis = m3 / m2**1.5, m4 / m2**2
    n = len(trial_sharpes)
    dispersion = stdev(trial_sharpes) if n > 1 else None
    gamma = 0.5772156649015329
    expected = 0 if dispersion is None else dispersion * (
        (1 - gamma) * normal.inv_cdf(1 - 1 / n)
        + gamma * normal.inv_cdf(1 - 1 / (n * math.e))
    )
    standard_error = math.sqrt((1 - skew * sr + (kurtosis - 1) * sr**2 / 4) / (len(returns) - 1))
    return dict(value=normal.cdf((sr - expected) / standard_error), sr=sr, t=len(returns),
                skewness=skew, kurtosis=kurtosis, n=n, trial_sr_sd=dispersion, expected_max_sr=expected)


def cscv_reference(configurations, blocks, seed):
    combinations_by_rank = list(combinations(range(blocks), blocks // 2))
    if len(combinations_by_rank) > 4096:
        canonical = [side for side in combinations_by_rank if 0 in side]
        chosen = set(random.Random(seed).sample(canonical, 2048))
        chosen.update(tuple(sorted(set(range(blocks)) - set(side))) for side in tuple(chosen))
    else:
        chosen = set(combinations_by_rank)

    length = len(next(iter(configurations.values())))
    width, dropped = divmod(length, blocks)

    def scores(side):
        indices = [index for block in side for index in range(dropped + block * width, dropped + (block + 1) * width)]
        vectors = {key: [series[index] for index in indices] for key, series in configurations.items()}
        return {key: mean(vector) / stdev(vector) for key, vector in vectors.items()}

    results = []
    for rank_id, train in enumerate(combinations_by_rank):
        if train not in chosen:
            continue
        test = tuple(sorted(set(range(blocks)) - set(train)))
        ins, oos = scores(train), scores(test)
        winner = min(ins, key=lambda key: (-ins[key], key))
        tied_positions = [rank for rank, score in enumerate(sorted(oos.values()), 1) if score == oos[winner]]
        rank = mean(tied_positions)
        percentile = rank / (len(oos) + 1)
        results.append((rank_id, train, test, ins, oos, winner, rank, percentile,
                        math.log(percentile / (1 - percentile))))
    return results


def test_dsr_independent_oracle_deduplicates_verified_trials_and_includes_losers(scenario):
    campaign = seed_campaign(scenario, sessions(12), trials=[
        trial("loser-b", 0.2), trial("winner", 0.8), trial("loser-a", -0.25), trial("winner", 0.8),
    ])
    result = evaluate(scenario, campaign, seed_candidate(scenario))["results"]["dsr"]
    for key, expected in dsr_reference(RETURNS, [0.8, -0.25, 0.2]).items():
        assert result[key] == approx(expected), key
    assert result["trial_refs"] == ["loser-a", "loser-b", "winner"]
    assert result["source_refs"] == ["campaign-trial-ledger"]
    assert result["threshold"] == 0.95
    assert result["assumption"] == "INDEPENDENT_TRIAL_NORMAL_EXTREME"
    assert result["verdict"] == ("PASS" if result["value"] >= 0.95 else "FAIL")
    assert result["reason"] is None


def test_dsr_single_trial_passes_at_exact_default_threshold(scenario):
    # A symmetric pair has zero skew, ordinary kurtosis 1 and T-1 = 1.
    # The shift places Phi(SR) at 0.95 in binary64.
    shift = 2.326174307353347
    returns = [shift - 1, shift + 1]
    campaign = seed_campaign(scenario, sessions(12), trials=[trial("only", 0)])
    candidate = seed_candidate(scenario, returns=returns)
    at_boundary = evaluate(scenario, campaign, candidate)["results"]["dsr"]
    assert at_boundary["value"] == approx(dsr_reference(returns, [0])["value"])
    assert at_boundary["value"] == at_boundary["threshold"] == 0.95
    assert (at_boundary["verdict"], at_boundary["n"], at_boundary["expected_max_sr"]) == ("PASS", 1, 0)
    assert at_boundary["trial_sr_sd"] is None

    set_policy(scenario, dsr_threshold=math.nextafter(0.95, 1))
    stricter = evaluate(scenario, campaign, candidate)["results"]["dsr"]
    assert stricter["value"] == at_boundary["value"] < stricter["threshold"]
    assert stricter["verdict"] == "FAIL"


@pytest.mark.parametrize(("candidate_facts", "campaign_facts", "reason"), [
    ({"returns_verified": False}, {}, "MISSING_SERIES"),
    ({"returns": [1]}, {}, "INSUFFICIENT_OBSERVATIONS"),
    ({"returns": [0.2, 0.2]}, {}, "FLAT_SERIES"),
    ({"returns": [1, None]}, {}, "MISSING_OBSERVATION"),
    ({}, {"trials_complete": False}, "TRIAL_COMPLETENESS_UNVERIFIED"),
    ({}, {"trials": [trial("wrong-period", 0.9, "annualized")]}, "TRIAL_MEASUREMENT_BASIS_MISMATCH"),
    ({}, {"trials": [trial("missing", None)]}, "TRIAL_SHARPE_MISSING_OR_UNDEFINED"),
])
def test_dsr_unavailable_is_typed_null(scenario, candidate_facts, campaign_facts, reason):
    campaign = seed_campaign(scenario, sessions(12), **campaign_facts)
    report = evaluate(scenario, campaign, seed_candidate(scenario, **candidate_facts))
    result = report["results"]["dsr"]
    assert (result["value"], result["verdict"], result["reason"]) == (None, "INCOMPLETE", reason)
    assert report["status"] == "INCOMPLETE"


@pytest.mark.parametrize("blocks", [6, 14, 16], ids=["exact-default-boundary", "largest-exact", "seeded-estimate"])
def test_cscv_matches_independent_split_oracle(scenario, blocks):
    seed = 20261217
    if blocks == 6:
        vectors = CONFIGURATIONS
    else:
        rng = random.Random(1907)
        vectors = {key: [rng.randrange(-30, 31) for _ in range(blocks * 2 + 1)] for key in ("b", "a")}
        # Exact same vector exercises IS ID tie-break and OOS average ties.
        vectors["c"] = vectors["a"][:]
    days = sessions(len(vectors["a"]))
    # Exercise both date-keyed and already aligned data on the same grid.
    campaign = seed_campaign(scenario, days, configurations={**vectors, "a": dict(zip(days, vectors["a"]))})
    set_policy(scenario, cscv_blocks=blocks)
    report = evaluate(scenario, campaign, seed_candidate(scenario), cscv_seed=seed)
    result = report["results"]["pbo"]
    expected = cscv_reference(vectors, blocks, seed)
    possible = math.comb(blocks, blocks // 2)
    sampled = possible > 4096
    assert result["reason"] is None
    assert (result["configuration_count"], result["blocks"], result["seed"]) == (3, blocks, seed)
    assert report["inputs"]["cscv_seed"] == seed
    assert (result["mode"], result["estimate"], result["sampled_pairs"]) == (
        "SAMPLED" if sampled else "EXACT", sampled, 2048 if sampled else None,
    )
    assert result["possible_splits"] == possible
    assert result["dropped_observations"] == len(days) % blocks
    assert result["evaluated_splits"] == len(expected) == (4096 if sampled else possible)
    seen = {tuple(split["is_blocks"]) for split in result["splits"]}
    assert len(seen) == len(expected)
    assert all(tuple(split["oos_blocks"]) in seen for split in result["splits"])
    for actual, wanted in zip(result["splits"], expected, strict=True):
        rank_id, train, test, ins, oos, winner, rank, percentile, logit = wanted
        assert (actual["rank_id"], actual["is_blocks"], actual["oos_blocks"]) == (rank_id, list(train), list(test))
        assert actual["is_scores"] == approx(ins)
        assert actual["oos_scores"] == approx(oos)
        assert (actual["winner_id"], actual["oos_rank"], actual["reason"]) == (winner, rank, None)
        assert actual["percentile"] == approx(percentile)
        assert actual["logit"] == approx(logit)
    nonpositive = sum(row[-1] <= 0 for row in expected)
    assert result["nonpositive_logits"] == nonpositive
    assert result["value"] == approx(nonpositive / len(expected))

    if blocks == 6:
        assert result["value"] == result["threshold"] == 0.30
        assert result["verdict"] == "PASS"
        set_policy(scenario, 1, pbo_threshold=math.nextafter(0.30, 0))
        stricter = evaluate(scenario, campaign, seed_candidate(scenario))["results"]["pbo"]
        assert stricter["value"] == result["value"] > stricter["threshold"]
        assert stricter["verdict"] == "FAIL"
    else:
        assert any(row[5] == "a" and row[6] == 1.5 for row in expected)


@pytest.mark.parametrize(("blocks", "configurations", "reason", "evaluated"), [
    (4, {"a": list(range(8))}, "INSUFFICIENT_VERIFIED_CONFIGURATIONS", 0),
    (14, {"a": list(range(8)), "b": list(range(8))}, "INSUFFICIENT_OBSERVATIONS_PER_SIDE", 0),
    (4, {"a": [0, 1, None, 3, 4, 5, 6, 7], "b": list(range(8))}, "MISSING_OBSERVATION", 0),
    (4, {"a": [1] * 4 + [2, 3, 4, 5], "b": list(range(8))}, "UNDEFINED_SPLIT_SHARPE", 6),
])
def test_cscv_unavailable_preserves_split_diagnostics(scenario, blocks, configurations, reason, evaluated):
    set_policy(scenario, cscv_blocks=blocks)
    campaign = seed_campaign(scenario, sessions(8), configurations=configurations)
    pbo = evaluate(scenario, campaign, seed_candidate(scenario))["results"]["pbo"]
    assert (pbo["value"], pbo["verdict"], pbo["reason"]) == (None, "INCOMPLETE", reason)
    assert pbo["evaluated_splits"] == len(pbo["splits"]) == evaluated
    if evaluated:
        undefined = [split for split in pbo["splits"] if split["reason"] is not None]
        assert [split["is_blocks"] for split in undefined] == [[0, 1], [2, 3]]
        assert all((split["reason"], split["winner_id"], split["oos_rank"], split["logit"])
                   == (reason, None, None, None) for split in undefined)
        assert all(split["logit"] is not None for split in pbo["splits"] if split not in undefined)


def observations(count):
    return [dict(id=f"obs-{i}", index=10 * i, verified=True, data_interval=[10 * i, 10 * i + 1],
                 label_interval=[10 * i + 2, 10 * i + 3], **{"return": (i - 3) / 100})
            for i in range(count)]


def test_kfold_closed_influence_intervals_and_index_buffers(scenario):
    rows = observations(11)
    rows[1]["data_interval"] = [11, 40]  # Touches the first test data interval at its closed endpoint.
    rows[3]["label_interval"] = [32, 42]  # Label/label overlap and within the preceding buffer.
    rows[9]["label_interval"] = [72, 73]  # Label/label overlap outside either index buffer.
    set_policy(scenario, n_splits=3, purge=1, embargo=1)
    campaign = seed_campaign(scenario, sessions(12))
    candidate = seed_candidate(scenario, observations=rows)
    result = evaluate(scenario, campaign, candidate)["results"]["kfold"]
    assert (result["verdict"], result["reason"]) == ("PASS", None)
    assert (result["n_splits"], result["purge"], result["embargo"]) == (3, 1, 1)
    expected_tests = [list(range(4)), list(range(4, 8)), list(range(8, 11))]
    assert [fold["test_indices"] for fold in result["folds"]] == expected_tests
    assert Counter(i for fold in result["folds"] for i in fold["test_indices"]) == dict.fromkeys(range(11), 1)

    for fold, test in zip(result["folds"], expected_tests, strict=True):
        expected_exclusions, expected_train = {}, []
        for i, row in enumerate(rows):
            if i in test:
                continue
            overlap = any(max(row[a][0], rows[j][b][0]) <= min(row[a][1], rows[j][b][1])
                          for j in test for a in ("data_interval", "label_interval")
                          for b in ("data_interval", "label_interval"))
            reasons = {"INFLUENCE_OVERLAP"} if overlap else set()
            if i == test[0] - 1:
                reasons.add("PURGE")
            if i == test[-1] + 1:
                reasons.add("EMBARGO")
            if reasons:
                expected_exclusions[i] = reasons
            else:
                expected_train.append(i)
        assert fold["train_indices"] == expected_train
        assert {entry["index"]: set(entry["reasons"]) for entry in fold["excluded"]} == expected_exclusions
        assert fold["violations"] == {"indices": 0, "influence": 0, "buffer": 0}
        assert (fold["verdict"], fold["reason"]) == ("PASS", None)
        assert fold["coverage"] == dict(train=len(expected_train), test=len(test), excluded=len(expected_exclusions))
        for side, indices in (("train", expected_train), ("test", test)):
            returns = [rows[i]["return"] for i in indices]
            assert fold[f"{side}_ids"] == [rows[i]["id"] for i in indices]
            assert fold[f"{side}_metrics"] == dict(sample_size=len(returns), mean_return=approx(mean(returns)),
                                                  sharpe=approx(mean(returns) / stdev(returns)), reason=None)
    assert result["folds"][1]["train_indices"] == [0, 2, 10]

    rows[9].pop("label_interval")
    bad_candidate = seed_candidate(scenario, "missing-label", observations=rows)
    invalid = evaluate(scenario, campaign, bad_candidate)["results"]["kfold"]
    assert (invalid["verdict"], invalid["reason"], invalid["folds"]) == (
        "INCOMPLETE", "INFLUENCE_OR_INDEX_UNVERIFIED", [],
    )


def test_regime_frozen_windows_reconcile_signed_pnl_and_warn_strictly_above_70_percent(scenario):
    days = sessions(65)
    closes = [100] + [100 + 5 * i / 21 for i in range(1, 22)]
    closes += [105 - 5.25 * i / 21 for i in range(1, 22)]
    closes += [103 if i % 2 else 97 for i in range(1, 21)] + [100, 101, 102]
    source = {"id": "frozen-close-v1", "source": "verified adjusted close", "calendar": "US-session-fixture"}
    benchmark = scenario.save("BENCHMARK", source["id"], source=source,
                              closes=dict(zip(["2026-01-01", *days], closes, strict=True)))
    campaign = seed_campaign(scenario, days, benchmark_ref=benchmark)
    outcomes = []
    for bull_gain, bear_gain in [(7, 3), (8, 2), (0, 0)]:
        pnl = {days[i]: units / 1024 for i, units in {
            0: bull_gain, 1: -2, 2: 0, 21: bear_gain, 22: -1, 42: -3, 63: 4, 64: -1,
        }.items()}
        candidate = seed_candidate(scenario, f"alpha-{bull_gain}", pnl=pnl, pnl_verified=True)
        report = evaluate(scenario, campaign, candidate)
        regime = report["results"]["regime"]
        assert regime["reason"] is None
        assert report["inputs"]["benchmark"]["source"] == source
        assert regime["benchmark"] == source
        assert regime["coverage"] == dict(expected=65, observed=8, nonzero=7 if bull_gain else 5,
                                          missing=57, unlabelled=2, unlabelled_sessions=2)
        assert len(regime["windows"]) == 4
        expected_labels = [("bull", "low-volatility"), ("bear", "low-volatility"), ("sideways", "high-volatility")]
        for i, (window, label) in enumerate(zip(regime["windows"][:3], expected_labels, strict=True)):
            start, end = 21 * i, 21 * (i + 1)
            daily = [b / a - 1 for a, b in zip(closes[start:end], closes[start + 1:end + 1], strict=True)]
            assert (window["start"], window["end"], window["reason"]) == (days[start], days[end - 1], None)
            assert (window["direction"], window["volatility"]) == label
            assert window["cumulative_return"] == approx(closes[end] / closes[start] - 1)
            assert window["annualized_volatility"] == approx(stdev(daily) * math.sqrt(252))
        assert [w["cumulative_return"] for w in regime["windows"][:2]] == [0.05, -0.05]
        assert regime["windows"][3] == dict(start=days[63], end=days[64], benchmark=source,
                                           cumulative_return=None, annualized_volatility=None, direction=None,
                                           volatility=None, reason="INCOMPLETE_WINDOW")
        groups = {(g["direction"], g["volatility"]): g for g in regime["groups"]}
        assert set(groups) == set(expected_labels)
        signed = []
        for i, label in enumerate(expected_labels):
            observed = [pnl[day] for day in days[21 * i:21 * (i + 1)] if day in pnl]
            group = groups[label]
            assert (group["observed"], group["nonzero"], group["missing"]) == (
                len(observed), sum(x != 0 for x in observed), 21 - len(observed),
            )
            signed.append(group["signed_contribution"]["value"])
            assert signed[-1] == sum(observed)
            sharpe = group["annualized_sharpe"]
            if len(observed) > 1:
                assert sharpe["value"] == approx(mean(observed) / stdev(observed) * math.sqrt(252))
                assert (sharpe["status"], sharpe["reason"]) == ("OK", None)
            else:
                # One verified observation cannot supply an annualized Sharpe.
                assert (sharpe["value"], sharpe["reason"]) == (None, "SHARPE_UNDEFINED")
        unlabelled = regime["unlabelled"]
        assert (unlabelled["observed"], unlabelled["nonzero"], unlabelled["missing"]) == (2, 2, 0)
        assert unlabelled["signed_contribution"]["value"] == 3 / 1024
        assert regime["signed_total"] == sum(pnl.values()) == sum(signed) + 3 / 1024
        denominator = (bull_gain + bear_gain) / 1024
        assert regime["positive_labelled_total"] == denominator
        share = groups[expected_labels[0]]["positive_share"]
        assert (share["numerator"], share["denominator"]) == (bull_gain / 1024, denominator)
        assert (share["value"], share["reason"]) == (
            (bull_gain / (bull_gain + bear_gain), None) if denominator else (None, "NO_LABELLED_POSITIVE_RETURN")
        )
        assert regime["dominance_warnings"] == ([dict(direction="bull", volatility="low-volatility", share=0.8,
                                                      numerator=8 / 1024, denominator=10 / 1024)]
                                                if bull_gain == 8 else [])
        outcomes.append(regime)
    assert outcomes[0]["windows"] == outcomes[1]["windows"] == outcomes[2]["windows"]


@pytest.mark.parametrize(("base", "last_close", "limit", "expected"), [
    (100, 103.46410161513775, 0.12, "low-volatility"),
    (100, 103.46410161513776, 0.12, "normal-volatility"),
    (1.07, 1.1626647182049348, 0.30, "normal-volatility"),
    (1.07, 1.162664718204935, 0.30, "high-volatility"),
])
def test_regime_classifies_unrounded_volatility_near_policy_boundaries(scenario, base, last_close, limit, expected):
    days = sessions(21)
    closes = dict.fromkeys(["2026-01-01", *days], base)
    closes[days[-1]] = last_close
    benchmark = scenario.save("BENCHMARK", "close", closes=closes)
    campaign = seed_campaign(scenario, days)
    candidate = seed_candidate(scenario, pnl={days[0]: 0}, pnl_verified=True)
    window, = evaluate(scenario, campaign, candidate, benchmark_ref=benchmark)["results"]["regime"]["windows"]
    volatility = window["annualized_volatility"]
    assert volatility == approx(abs(last_close - base) / base * math.sqrt(12))
    assert window["volatility"] == expected
    if expected == "high-volatility":
        assert volatility == limit
    else:
        assert (volatility < limit) == (expected == "low-volatility" or limit == 0.30)


def test_saved_report_is_frozen_scoped_research_evidence(scenario):
    s = scenario
    days = sessions(24)
    set_policy(s, n_splits=3, purge=1, embargo=1, dsr_threshold=1)
    benchmark = s.save("BENCHMARK", "close", closes=dict.fromkeys(["2026-01-01", *days], 100))
    campaign = seed_campaign(s, days, configurations={key: vector * 2 for key, vector in CONFIGURATIONS.items()},
                             benchmark_ref=benchmark)
    candidate = seed_candidate(s, observations=observations(24), pnl={days[0]: 0.02}, pnl_verified=True,
                               native_gate_verdict="PASS")
    body = cmd(region=USA, campaign_ref=campaign, candidate_ref=candidate, period=PERIOD)
    saved = s.post(EVALUATE, body)
    assert (saved["status"], saved["revision"], saved["policy_revision"], saved["brain_calls"]) == ("COMPLETE", 1, 1, 0)
    assert saved["results"]["dsr"]["verdict"] == "FAIL"
    assert saved["inputs"]["candidate"]["native_gate_verdict"] == "PASS"

    set_policy(s, 1, dsr_threshold=0)
    key = (A, USA, candidate["kind"], candidate["id"])
    s.sources[key]["returns"] = [-5, -5]
    s.sources[key]["pnl"] = {}
    assert s.sources[key]["native_gate_verdict"] == "PASS"
    assert s.post(EVALUATE, body, status=200) == saved
    assert s.get(f"{REPORTS}/{saved['id']}") == saved
    page = s.get(REPORTS, params=dict(region=USA, campaign_ref=campaign["id"], status="COMPLETE", limit=1))
    summary = {k: value for k, value in saved.items() if k != "inputs"}
    assert page == {"items": [summary], "next_offset": None, "brain_calls": 0}
    assert s.get(REPORTS, params={"region": USA, "status": "INCOMPLETE"})["items"] == []
    assert s.get("/jobs")["items"] == []
    audit = s.get("/history", params={"region": USA, "event_type": "OVERFIT_EVALUATED"})["items"]
    assert [(row["overfit_id"], row["reason"]) for row in audit] == [(saved["id"], "RESEARCH_EVALUATION")]

    for account, region in [(A, EUR), (B, USA)]:
        s.state.account, s.state.region = account, region
        assert s.get(REPORTS) == {"items": [], "next_offset": None, "brain_calls": 0}
        s.get(f"{REPORTS}/{saved['id']}", status=404, code="NOT_FOUND")
        s.post(EVALUATE, cmd(region=region, campaign_ref=campaign, candidate_ref=candidate, period=PERIOD),
               status=404, code="NOT_FOUND")
