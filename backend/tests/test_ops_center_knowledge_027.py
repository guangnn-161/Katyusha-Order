"""Spec 027 T020 offline distillation, Playbook and Cost/ROI acceptance."""

import socket
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from urllib import request

import pytest

from test_ops_center_027 import (
    API, B, EUR, NOW, USA, cmd, iso, migrated_db, offline, scenario,
)

ACCOUNT = "@ACCOUNT"
DISTILL = "/knowledge/distill"
PLAYBOOK = "/knowledge/playbook"
ROI = "/knowledge/cost-roi"
SNAPSHOTS = "/knowledge/snapshots"
BRANCHES = ("memetic", "evolution", "heuristics", "osmosis", "submission_hub", "rescue_tuner")
PERIOD = {"from": "2026-12-01T00:00:00.000000Z", "to": "2026-12-02T00:00:00.000000Z"}
BEFORE = "2026-11-30T23:59:59.999999Z"
AT_START = "2026-11-30T19:00:00-05:00"
INSIDE = "2026-12-01T12:00:00.000000Z"
AT_END = "2026-12-01T19:00:00-05:00"
COVERED = dict(simulator=True, usage=True, outcomes=True, currency="USD")
FIELDS = {
    "close": dict(dataset="prices", category="market", verified=True),
    "volume": dict(dataset="prices", category="market", verified=True),
    "fundamental_x": dict(dataset="fundamentals", category="company", verified=True),
    "unverified_x": dict(dataset="unverified", category="unverified", verified=False),
}
EXPRESSION = "rank(ts_mean(close, 5) + ts_mean(close, 8))"
VARIANT = "rank( (ts_mean(volume, 12.0)) + ts_mean(fundamental_x, 20) )"


@pytest.fixture(autouse=True)
def block_external_ai(monkeypatch):
    # The shared offline fixture already guards requests, HTTPX and BRAIN.
    # Guard stdlib client connections too, without affecting in-process ASGI.
    attempts = []

    def forbidden(*args, **kwargs):
        attempts.append("external connection")
        pytest.fail(attempts[-1])

    monkeypatch.setattr(request, "urlopen", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    yield
    assert attempts == []


def alpha(identifier, source_id=None, **fields):
    return {
        "alpha_id": identifier, "source_id": source_id or identifier,
        "region": USA, "as_of": INSIDE, "expression": EXPRESSION, "context": {"delay": 1},
        "verified": True, "verdict": "PASS", "verdict_verified": True, "gates_complete": True,
        "sharpe": 0.8, "campaign": "offline-research",
    } | fields


def save_account(s, kind, name, **facts):
    original_region = s.state.region
    s.state.region = ACCOUNT
    try:
        return s.save(kind, name, **facts)
    finally:
        s.state.region = original_region


def save_distill(s, rows, pairs=()):
    return s.save("DISTILL_COHORT", "region-cohort", rows=list(rows), before_after=list(pairs),
                  field_metadata=FIELDS, complete=True, as_of=iso(NOW), source_refs=["regional-cohort"])


def save_playbook(s, rows):
    return save_account(s, "PLAYBOOK_COHORT", "current", rows=list(rows), field_metadata=FIELDS,
                        complete=True, as_of=iso(NOW), source_refs=["verified-account-cohort"])


def distill_request(s, cohort, **kwargs):
    result = s.post(DISTILL, cmd(region=s.state.region, cohort_ref=cohort), **kwargs)
    assert result["brain_calls"] == 0
    return result


def snapshot(s, item, **params):
    return s.get(f"{SNAPSHOTS}/{item['id']}", params={"kind": item["kind"], **params})


def group_counts(group):
    return tuple(group[key] for key in ("pass_count", "fail_count", "unknown_count", "excluded_count",
                                        "denominator", "rate", "reason"))


def test_distill_groups_ast_variants_and_freezes_verified_gate_evidence(scenario):
    s = scenario
    failures = [
        {"code": code, "verified": True} for code in
        ("HIGH_TURNOVER", "LOW_TURNOVER", "LOW_FITNESS", "CONCENTRATION", "FUTURE_GATE")
    ] + [{"code": "WEIGHT_CONCENTRATION", "verified": False}]
    rows = [
        alpha("pass", "pass-old", as_of=BEFORE, verdict="FAIL", failures=failures),
        alpha("pass", "pass-current"),
        alpha("pass", "pass-tie-z", verdict="FAIL"),
        alpha("pass", "pass-unverified-later", as_of=PERIOD["to"], verdict="FAIL", verdict_verified=False),
        alpha("pass", "pass-other-context", context={"delay": 0}, expression=VARIANT),
        alpha("fail", "fail-old", as_of=BEFORE),
        alpha("fail", "fail-current", expression=VARIANT, verdict="FAIL", failures=failures),
        alpha("unknown", verdict="PASS", verdict_verified=False),
        alpha("different-shape", expression="ts_mean(rank(close), 5)", verdict=None),
        alpha("unresolved", expression="abs(unverified_x)", verdict=None),
        alpha("outside-cutoff", as_of="2026-12-18T00:00:00Z"),
        alpha("no-source", verified=False),
        alpha("invalid-expression", expression="rank("),
    ]
    tested_key = ["dataset", "rank", "prices"]
    valid = dict(gate_code="HIGH_TURNOVER", group_key=tested_key, before="FAIL", after="PASS",
                 verified=True, comparable=True)
    pairs = [
        valid | {"id": "improved"}, valid | {"id": "improved"},
        valid | {"id": "failed-rerun", "after": "FAIL"},
        valid | {"id": "unverified", "verified": False},
        valid | {"id": "different-context", "comparable": False},
        valid | {"id": "bad-baseline", "before": "PASS"},
        valid | {"id": "conflicting"}, valid | {"id": "conflicting", "after": "FAIL"},
        valid | {"id": "different-group", "group_key": ["dataset", "rank", "elsewhere"]},
    ]
    cohort = save_distill(s, rows, pairs)
    result = distill_request(s, cohort)
    assert result["status"] == "INCOMPLETE"
    assert result["coverage"] == dict(
        as_of=iso(NOW), verified=7, excluded=2, unresolved_fields=["unverified_x"],
        exclusions=[
            dict(alpha_id="invalid-expression", source_id="invalid-expression", reason="EXPRESSION_UNPARSEABLE"),
            dict(alpha_id="no-source", source_id="no-source", reason="SOURCE_EVIDENCE_UNVERIFIED"),
        ],
    )
    groups = result["skeleton_groups"]
    assert len(groups) == 3
    main, = [g for g in groups if g["denominator"] == 2]
    assert group_counts(main) == (1, 1, 1, 0, 2, 0.5, None)
    assert main["source_refs"] == ["fail-current", "pass-current", "pass-other-context", "unknown"]
    assert {(p["alpha_id"], p["source_id"], p["verdict"], p["expression"]) for p in main["provenance"]} == {
        ("pass", "pass-current", "PASS", EXPRESSION),
        ("pass", "pass-other-context", "PASS", VARIANT),
        ("fail", "fail-current", "FAIL", VARIANT),
        ("unknown", "unknown", "UNKNOWN", EXPRESSION),
    }
    assert all(p["skeleton"] == main["provenance"][0]["skeleton"] for p in main["provenance"])
    assert all(group_counts(g) == (0, 0, 1, 0, 0, None, "NO_VERIFIED_PASS_OR_FAIL") for g in groups if g != main)

    for output, primary, secondary in (("operator_dataset_groups", "prices", "fundamentals"),
                                       ("operator_category_groups", "market", "company")):
        mapping = {tuple(g["key"]): g for g in result[output]}
        assert set(mapping) == {(operator, label) for operator in ("rank", "+", "ts_mean")
                                for label in (primary, secondary)}
        for operator in ("rank", "+", "ts_mean"):
            group = mapping[operator, primary]
            # Repeated operators, repeated fields and a second context never
            # multiply the same alpha within one group.
            assert group_counts(group) == (1, 1, 1 + (operator != "+"), 0, 2, 0.5, None)
            secondary_group = mapping[operator, secondary]
            assert group_counts(secondary_group) == (1, 1, 0, 0, 2, 0.5, None)
            assert secondary_group["source_refs"] == ["fail-current", "pass-other-context"]

    proposals = {(p["gate_code"], tuple(p["group_key"])): p for p in result["failure_patterns"]}
    expected_messages = {
        "HIGH_TURNOVER": "position variability", "LOW_TURNOVER": "smoothing",
        "LOW_FITNESS": "Sharpe, returns and turnover", "CONCENTRATION": "weight dispersion",
    }
    fail_groups = {("skeleton", main["key"])} | {
        (kind, operator, label) for kind, labels in [
            ("dataset", ("prices", "fundamentals")), ("category", ("market", "company")),
        ] for operator in ("rank", "+", "ts_mean") for label in labels
    }
    assert set(proposals) == {(gate, key) for gate in (*expected_messages, "FUTURE_GATE") for key in fail_groups}
    for (gate, key), proposal in proposals.items():
        assert (proposal["count"], proposal["rules_version"], proposal["source_refs"]) == (
            1, result["rules_version"], ["fail-current"],
        )
        assert [p["source_id"] for p in proposal["evidence"]] == ["fail-current"]
        if gate in expected_messages:
            assert proposal["status"] == "RESEARCH_PROPOSAL"
            assert expected_messages[gate] in proposal["suggestion"]
        else:
            assert (proposal["status"], proposal["suggestion"]) == ("UNMAPPED", None)
            assert proposal["reason"] == "NO_VERSIONED_GATE_RULE"
        if (gate, key) == ("HIGH_TURNOVER", tuple(tested_key)):
            assert proposal["effectiveness"] == dict(value=0.5, status="OK", reason=None, numerator=1,
                                                    denominator=2, unit="fraction", source_refs=[])
        else:
            assert proposal["effectiveness"] is None
    assert result["rules_version"] == "027-gate-fixes-v1"

    saved = {key: value for key, value in result.items() if key != "playbook_publication"}
    assert snapshot(s, result, region=USA) == saved
    assert s.get(SNAPSHOTS, params={"kind": "DISTILL", "region": USA, "status": "INCOMPLETE"}) == {
        "items": [saved], "next_offset": None, "brain_calls": 0,
    }
    save_distill(s, reversed(rows), reversed(pairs))
    assert distill_request(s, cohort) == result
    s.state.region = EUR
    s.get(
        f"{SNAPSHOTS}/{result['id']}", params={"kind": "DISTILL", "region": EUR}, status=404, code="NOT_FOUND",
    )


def test_playbook_account_publication_selects_exemplars_and_serializes_versions(scenario):
    s = scenario
    account_rows = [
        alpha("exact", sharpe=0.50), alpha("below", sharpe=0.499999),
        alpha("missing-verdict", sharpe=2, verdict=None),
        alpha("unverified-pass", sharpe=3, verdict_verified=False),
        alpha("incomplete-gates", sharpe=4, gates_complete=False),
        alpha("failed", sharpe=5, verdict="FAIL"),
        alpha("eu", region=EUR, expression=VARIANT),
    ]
    assert s.get(PLAYBOOK, params={}) == {
        "version": None, "publication_status": "EMPTY", "items": [], "next_offset": None, "brain_calls": 0,
    }
    s.get(PLAYBOOK, params={"version": 1}, status=404, code="NOT_FOUND")
    save_playbook(s, account_rows)
    # Regional rows are intentionally unrelated to the account publication cohort.
    region_cohort = save_distill(s, [alpha("region-only")])
    distillation = distill_request(s, region_cohort)
    publication = distillation["playbook_publication"]
    first = s.get(PLAYBOOK, params={})
    assert publication == dict(status="PUBLISHED", id=first["id"], version=1)
    assert (first["version"], first["previous_id"], first["previous_version"], first["brain_calls"]) == (1, None, None, 0)
    assert [(x["region"], x["alpha_id"], x["sharpe"]) for x in first["items"]] == [
        (EUR, "eu", 0.8), (USA, "exact", 0.50),
    ]
    for item in first["items"]:
        assert (item["verdict"], item["observation_date"], item["campaign"], item["source_id"], item["rule_version"]) == (
            "PASS", INSIDE, "offline-research", item["alpha_id"], first["rules_version"],
        )
        assert item["skeleton"]
    assert distill_request(s, region_cohort)["playbook_publication"] == (publication | {"status": "REUSED"})
    save_playbook(s, reversed(account_rows))
    assert s.post(PLAYBOOK, cmd(), status=200) == first

    save_playbook(s, [*account_rows, alpha("new")])
    ready = Barrier(2)
    bodies = [cmd(), cmd()]

    def publish(body):
        with s.http() as client:
            ready.wait(timeout=10)
            response = client.post(API + PLAYBOOK, json=body)
            assert response.headers["Cache-Control"] == "no-store"
            assert response.status_code in (200, 201), response.text
            return response.status_code, response.json()

    with ThreadPoolExecutor(max_workers=2) as workers:
        responses = list(workers.map(publish, bodies))
    assert sorted(status for status, _ in responses) == [200, 201]
    second = responses[0][1]
    assert responses[1][1] == second
    assert (second["version"], second["previous_id"], second["previous_version"]) == (2, first["id"], 1)
    assert second["input_hash"] != first["input_hash"]
    assert [x["alpha_id"] for x in second["items"]] == ["eu", "exact", "new"]
    assert s.post(PLAYBOOK, bodies[0], status=200) == second
    assert s.get(PLAYBOOK, params={"version": 1}) == first
    assert s.get(PLAYBOOK, params={}) == second
    page = s.get(SNAPSHOTS, params={"kind": "PLAYBOOK"})
    assert {item["id"]: item for item in page["items"]} == {first["id"]: first, second["id"]: second}
    assert (page["next_offset"], page["brain_calls"]) == (None, 0)
    assert snapshot(s, second) == second


def test_playbook_account_write_and_regional_projection_permissions_are_independent(scenario, monkeypatch):
    s = scenario
    blocked = {(ACCOUNT, "playbook.publish")}
    monkeypatch.setattr(s.service, "_permission", lambda _db, scope, action: (scope.region, action) not in blocked)
    save_playbook(s, [alpha("us"), alpha("eu", region=EUR)])
    region_cohort = save_distill(s, [alpha("regional-only")])
    denied = distill_request(s, region_cohort)
    assert denied["playbook_publication"] == dict(status="DENIED", id=None, version=None)
    s.post(PLAYBOOK, cmd(), status=403, code="POLICY_DENIED")
    assert s.get(PLAYBOOK)["items"] == []

    blocked.clear()
    blocked.update({(ACCOUNT, "playbook.read"), (EUR, "playbook.read")})
    published = s.post(PLAYBOOK, cmd())
    assert published["version"] == 1
    assert [x["alpha_id"] for x in published["items"]] == ["us"]
    s.get(PLAYBOOK, params={}, status=403, code="POLICY_DENIED")
    s.get(SNAPSHOTS, params={"kind": "PLAYBOOK"}, status=403, code="POLICY_DENIED")
    regional = s.get(PLAYBOOK)
    assert [x["alpha_id"] for x in regional["items"]] == ["us"]
    assert regional["source_refs"] == []
    assert snapshot(s, published, region=USA) == regional
    assert distill_request(s, region_cohort)["playbook_publication"] == dict(status="REUSED", id=None, version=None)

    s.state.region = EUR
    s.get(PLAYBOOK, status=403, code="POLICY_DENIED")
    blocked.remove((EUR, "playbook.read"))
    assert [x["alpha_id"] for x in s.get(PLAYBOOK)["items"]] == ["eu"]
    blocked.clear()
    assert {x["alpha_id"] for x in s.get(PLAYBOOK, params={})["items"]} == {"us", "eu"}
    s.state.account = B
    assert s.get(PLAYBOOK, params={})["publication_status"] == "EMPTY"
    s.get(f"{SNAPSHOTS}/{published['id']}", params={"kind": "PLAYBOOK"}, status=404, code="NOT_FOUND")


def attempt(branch, identifier, when=INSIDE, **fields):
    return dict(branch=branch, source="simulator", id=identifier, region=USA, verified=True,
                accepted_at=when, accepted=True, status="ACCEPTED") | fields


def usage(branch, identifier, when=INSIDE, **fields):
    return dict(branch=branch, source="usage-ledger", id=identifier, region=USA, verified=True,
                occurred_at=when, tokens=10, cost="0.10", currency="USD") | fields


def outcome(branch, identifier, kind, when=INSIDE, **fields):
    return dict(branch=branch, source="verified-outcomes", id=identifier, region=USA, verified=True,
                verified_at=when, kind=kind, alpha_id="shared-alpha", verdict="PASS", verdict_verified=True,
                gates_complete=True, success=True) | fields


def save_ledger(s, *, attempts=(), events=(), outcomes=(), coverage=None, fx=None, region=None):
    facts = dict(attempts=list(attempts), usage_events=list(events), outcomes=list(outcomes), fx=fx,
                 coverage={branch: COVERED.copy() for branch in BRANCHES} if coverage is None else coverage,
                 as_of=iso(NOW), source_refs=["offline-ledger"])
    if region is None:
        save_account(s, "COST_ROI", "ledger", **facts)
    else:
        assert s.state.region == region
        s.save("COST_ROI", "ledger", **facts)


def test_roi_six_branches_deduplicate_sources_and_use_half_open_utc_period(scenario):
    s = scenario
    attempts, events, outcomes = [], [], []
    for i, branch in enumerate(BRANCHES, 1):
        prefix = f"{branch}:"
        sim = attempt(branch, prefix + "same-id", AT_START)
        event = usage(branch, prefix + "same-id", AT_START, tokens=i)
        attempts.extend([sim, sim.copy(), sim | {"source": "reconciled-import"},
                         attempt(branch, prefix + "before", BEFORE), attempt(branch, prefix + "end", AT_END),
                         attempt(branch, prefix + "rejected", accepted=False, status="REJECTED")])
        events.extend([event, event.copy(), event | {"source": "invoice", "tokens": i * 10,
                                                    "cost_minor": 20, "currency_scale": 2, "cost": None},
                       usage(branch, prefix + "before", BEFORE), usage(branch, prefix + "end", AT_END)])
        for kind in ("SURVIVOR", "SUBMITTED", "ACCEPTED"):
            first = outcome(branch, prefix + kind, kind, AT_START)
            outcomes.extend([first, first.copy(), first | {"id": prefix + kind + "-later", "verified_at": INSIDE},
                             outcome(branch, prefix + kind + "-end", kind, AT_END, alpha_id="end-alpha")])
        outcomes.extend([
            outcome(branch, prefix + "prior", "SURVIVOR", BEFORE, alpha_id="prior-survivor"),
            outcome(branch, prefix + "prior-again", "SURVIVOR", INSIDE, alpha_id="prior-survivor"),
            outcome(branch, prefix + "submitted-before", "SUBMITTED", BEFORE, alpha_id="earlier-submission"),
            outcome(branch, prefix + "accepted-before", "ACCEPTED", BEFORE, alpha_id="earlier-acceptance"),
            outcome(branch, prefix + "incomplete", "SURVIVOR", INSIDE, alpha_id="incomplete", gates_complete=False),
            outcome(branch, prefix + "rejected-alpha", "ACCEPTED", INSIDE, alpha_id="rejected", success=False),
        ])
    save_ledger(s, attempts=attempts, events=events, outcomes=outcomes)
    result = s.get(ROI, params=PERIOD)
    assert (result["period"], result["brain_calls"], result["unattributed"]) == (PERIOD, 0, {"count": 0, "records": []})
    assert set(result["branches"]) == set(BRANCHES)
    assert result["coverage"] == dict(simulator=True, usage=True, outcomes=True)
    for i, branch in enumerate(BRANCHES, 1):
        row = result["branches"][branch]
        assert (row["simulation_count"], row["observed_simulation_count"], row["usage_event_count"],
                row["tokens"], row["observed_tokens"], row["events_missing_tokens"], row["events_missing_cost"],
                row["pending_count"], row["unreconciled_count"]) == (2, 2, 2, i * 11, i * 11, 0, 0, 0, 0)
        assert (row["survivor_count"], row["submitted_alpha_count"], row["accepted_alpha_count"]) == (1, 1, 1)
        assert row["monetary_totals"] == [{"currency": "USD", "amount": "0.3"}]
        assert row["observed_cost_subtotals"] == [{"currency": "USD", "amount": "0.3", "status": "OK"}]
        assert row["reasons"] == []
        for name, expected, unit in (
            ("sims_per_survivor", 2, "simulations"), ("sims_per_submitted_alpha", 2, "simulations"),
            ("cost_per_survivor", "0.3", "USD"), ("cost_per_accepted_alpha", "0.3", "USD"),
        ):
            assert row["metrics"][name] == dict(value=expected, status="OK", reason=None, numerator=expected,
                                                denominator=1, unit=unit, source_refs=[])

    assert s.get(SNAPSHOTS, params={"kind": "COST_ROI"})["items"] == []
    payload = cmd(**PERIOD)
    saved = s.post(ROI, payload)
    assert saved["status"] == "COMPLETE"
    assert {key: saved[key] for key in result} == result
    assert s.post(ROI, payload, status=200) == saved
    assert s.get(SNAPSHOTS, params={"kind": "COST_ROI"}) == {
        "items": [saved], "next_offset": None, "brain_calls": 0,
    }
    save_ledger(s)
    assert s.get(ROI, params=PERIOD)["branches"]["osmosis"]["simulation_count"] == 0
    assert snapshot(s, saved) == saved
    s.get(f"{SNAPSHOTS}/{saved['id']}", params={"kind": "COST_ROI", "region": USA}, status=403, code="POLICY_DENIED")
    s.state.account = B
    assert s.get(SNAPSHOTS, params={"kind": "COST_ROI"})["items"] == []
    s.get(f"{SNAPSHOTS}/{saved['id']}", params={"kind": "COST_ROI"}, status=404, code="NOT_FOUND")


@pytest.mark.parametrize("verified_fx", [False, True], ids=["incompatible-currencies", "verified-fx"])
def test_roi_keeps_exact_currency_subtotals_and_requires_verified_fx(scenario, verified_fx):
    events = [
        usage("memetic", "dollar", cost_minor=101, currency_scale=2),
        usage("memetic", "euro", cost="0.20", currency="EUR"),
        usage("memetic", "distinct-code", cost="0.03", currency="usd"),
    ]
    outcomes = [outcome("memetic", "survivor", "SURVIVOR"), outcome("memetic", "accepted", "ACCEPTED")]
    save_ledger(scenario, events=events, outcomes=outcomes, region=USA,
                fx=dict(verified=verified_fx, currency="USD", rates={"EUR": "1.25", "usd": "2"}))
    row = scenario.get(ROI, params={**PERIOD, "region": USA})["branches"]["memetic"]
    assert row["monetary_totals"] == [
        {"currency": "EUR", "amount": "0.2"}, {"currency": "USD", "amount": "1.01"},
        {"currency": "usd", "amount": "0.03"},
    ]
    assert (row["events_missing_tokens"], row["events_missing_cost"]) == (0, 0)
    for name in ("cost_per_survivor", "cost_per_accepted_alpha"):
        metric = row["metrics"][name]
        if verified_fx:
            assert metric == dict(value="1.32", numerator="1.32", denominator=1, unit="USD",
                                  status="OK", reason=None, source_refs=[])
        else:
            assert metric == dict(value=None, numerator=None, denominator=1, unit=None, status="INCOMPLETE",
                                  reason="CURRENCIES_INCOMPATIBLE", source_refs=[])


def test_roi_explicit_nulls_for_distinct_missing_amounts_incomplete_inputs_and_zero_denominators(scenario):
    branch = "heuristics"
    coverage = {name: COVERED.copy() for name in BRANCHES}
    coverage[branch]["expected_usage_ids"] = [["usage-ledger", "expected-but-absent"]]
    coverage["evolution"]["outcomes"] = False
    events = [
        usage(branch, "no-tokens", tokens=None, cost="0.10"),
        usage(branch, "no-cost", tokens=7, cost=None),
        usage(branch, "invalid-minor-scale", tokens=5, cost_minor=10, currency_scale=None),
        usage(branch, "complete", tokens=11, cost="0.20"),
    ]
    attempts = [attempt(branch, "recorded"), attempt(branch, "pending", accepted=None, status="RECONCILE_REQUIRED")]
    outcomes = [outcome(branch, "pass", "SURVIVOR"), outcome("evolution", "observed-but-incomplete", "SUBMITTED")]
    save_ledger(scenario, attempts=attempts, events=events, outcomes=outcomes, coverage=coverage)
    result = scenario.post(ROI, cmd(**PERIOD))
    assert (result["status"], result["brain_calls"]) == ("INCOMPLETE", 0)
    row = result["branches"][branch]
    assert (row["usage_event_count"], row["expected_usage_ids_missing"], row["tokens"], row["observed_tokens"],
            row["events_missing_tokens"], row["events_missing_cost"]) == (4, 1, None, 23, 2, 3)
    assert (row["simulation_count"], row["observed_simulation_count"], row["unreconciled_count"]) == (None, 1, 1)
    assert row["monetary_totals"] is None
    assert row["observed_cost_subtotals"] == [{"currency": "USD", "amount": "0.3", "status": "INCOMPLETE"}]
    assert set(row["reasons"]) == {"SIMULATOR_COVERAGE_INCOMPLETE", "TOKEN_EVIDENCE_INCOMPLETE", "COST_EVIDENCE_INCOMPLETE"}
    for name, denominator, reason in (
        ("sims_per_survivor", 1, "INCOMPLETE_INPUTS"), ("sims_per_submitted_alpha", 0, "INCOMPLETE_INPUTS"),
        ("cost_per_survivor", 1, "COST_EVIDENCE_INCOMPLETE"), ("cost_per_accepted_alpha", 0, "COST_EVIDENCE_INCOMPLETE"),
    ):
        metric = row["metrics"][name]
        assert (metric["value"], metric["numerator"], metric["denominator"], metric["status"], metric["reason"]) == (
            None, None, denominator, "INCOMPLETE", reason,
        )

    incomplete = result["branches"]["evolution"]
    assert incomplete["submitted_alpha_count"] is None
    assert incomplete["observed_outcomes"]["submitted_alpha_count"] == 1
    assert incomplete["metrics"]["sims_per_submitted_alpha"]["reason"] == "INCOMPLETE_INPUTS"
    full_zero = result["branches"]["rescue_tuner"]
    assert full_zero["monetary_totals"] == [{"currency": "USD", "amount": "0"}]
    assert (full_zero["simulation_count"], full_zero["tokens"]) == (0, 0)
    for name, metric in full_zero["metrics"].items():
        assert (metric["value"], metric["numerator"], metric["denominator"], metric["status"], metric["reason"]) == (
            None, "0" if name.startswith("cost_") else 0, 0, "UNDEFINED", "ZERO_DENOMINATOR",
        )


def test_roi_conflicting_and_unattributed_sources_are_not_double_counted(scenario):
    sim = attempt("memetic", "ambiguous-attempt")
    save_ledger(scenario, attempts=[sim, sim | {"branch": "evolution"}],
                events=[usage("unknown-branch", "cannot-attribute")])
    result = scenario.get(ROI, params=PERIOD)
    assert result["coverage"] == dict(simulator=False, usage=False, outcomes=True)
    records = result["unattributed"]["records"]
    assert result["unattributed"]["count"] == len(records) == 2
    assert {(r["kind"], r["id"], r["reason"]) for r in records} == {
        ("simulator", "ambiguous-attempt", "CONFLICTING_SOURCE_EVIDENCE"),
        ("usage", "cannot-attribute", "SOURCE_BRANCH_UNATTRIBUTED"),
    }
    assert all(row["observed_simulation_count"] == row["usage_event_count"] == 0 for row in result["branches"].values())


def test_roi_preserves_legacy_forge_snapshots_when_new_ledgers_use_osmosis(scenario):
    coverage = {"forge" if branch == "osmosis" else branch: COVERED.copy() for branch in BRANCHES}
    save_ledger(scenario, attempts=[attempt("forge", "legacy-simulator")], coverage=coverage)
    legacy = scenario.post(ROI, cmd(**PERIOD))
    assert legacy["status"] == "COMPLETE"
    assert set(legacy["branches"]) == set(coverage)
    assert legacy["branches"]["forge"]["simulation_count"] == 1

    save_ledger(scenario, attempts=[attempt("osmosis", "current-simulator")])
    current = scenario.get(ROI, params=PERIOD)
    assert set(current["branches"]) == set(BRANCHES)
    assert current["branches"]["osmosis"]["simulation_count"] == 1
    assert snapshot(scenario, legacy) == legacy
