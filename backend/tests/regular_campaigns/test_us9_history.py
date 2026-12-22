import pytest

from app.regular_campaigns.adapters import knowledge

from .us9_fixture import audit_case


def test_sc015_reconciles_exact_receipts_in_two_campaigns_and_independent_job(sessions, tmp_path, clock):
    case, second, other, independent = audit_case(sessions, tmp_path, clock)
    page = case.service.audit("TWN", case.id, view="report", limit=200)
    cost = page["report"]["cost"]
    assert cost["scope"]["campaigns"] == 2
    assert cost["scope"]["independent_groups_with_receipt"] == 1
    assert cost["scope"]["independent_child_counts_unknown"] == 1
    assert cost["scope"]["received"] == 2
    assert cost["campaign"]["received"] == 1
    assert cost["campaign"]["claim_counts"] == {"A": 1, "B": 1}
    assert cost["campaign"]["received"] != sum(cost["campaign"]["claim_counts"].values())
    assert cost["known_costs"] == [{"unit": "USD", "amount": "1.25"}]
    assert cost["tokens"] is None and cost["missing_count"] >= 1
    assert any(row["reason"] == "SOURCE_ID_MISSING" for row in cost["missing"])
    assert cost["campaign"]["shared_without_owner"] == 1
    linked = {row["job_id"] for row in page["items"] if row["kind"] == "RECEIPT"}
    assert independent in linked
    assert other not in str(page)
    assert second in str(page)
    assert "secret-fixture-receipt" not in str(page)
    assert "fixture-bearer-secret" not in str(page)


def test_train_pairs_and_optional_027_checks_keep_original_shortlist(sessions, tmp_path, clock):
    case, *_ = audit_case(sessions, tmp_path, clock)
    page = case.service.audit("TWN", case.id, view="report", limit=200)
    repairs = page["report"]["repairs"]
    assert repairs["denominator"] == 1 and repairs["failed"] == 1
    assert repairs["success"] == 0 and repairs["unknown"] == 1
    failed = next(row for row in repairs["pairs"] if row["status"] == "FAIL")
    assert failed["delta"]["fitness"] == pytest.approx(-0.1)
    assert failed["phase"] == "TRAIN"
    assert page["report"]["overfit"]["status"] == "INCOMPLETE"
    assert {item["name"] for item in page["report"]["overfit"]["subjects"][0]["checks"]} == {"dsr", "pbo", "kfold", "regime"}
    assert all(item["reason"] for item in page["report"]["overfit"]["subjects"][0]["checks"])
    assert case.view()["result"]["locked"] == page["report"]["overfit"]["lock"]


def test_playbook_priors_require_matching_verified_train_provenance():
    profile = {"owner": "fixture", "region": "TWN", "version": "cat1", "settings": {"universe": "TOP500"},
               "periods": {"train": ["2019-01-01", "2019-01-02"]}}
    source = {"id": "obs-1", "phase": "TRAIN", "verified": True, "catalog_version": "cat1",
              "region": "TWN", "settings": profile["settings"], "dates": profile["periods"]["train"],
              "contains_final": False, "expression": "rank(close)", "sharpe": 1.5}
    entry = {"source_id": "obs-1", "verdict": "PASS", "sharpe": 1.5, "region": "TWN",
             "observation_date": "2022-01-01T00:00:00Z", "expression": "rank(close)"}
    pool = {"expressions": [entry["expression"], "rank(open)"]}
    expected = {"rank(close)": {"source": "saved_train", "score": 1.5, "dates": source["dates"]}}
    assert knowledge.train_priors(profile, pool, [entry], [source]) == expected
    assert knowledge.train_priors(profile, pool, [entry], [{**source, "phase": "FINAL"}]) == {}
    assert knowledge.train_priors(profile, pool, [entry], [{**source, "dates": ["2019-01-02"]}]) == {}
    assert knowledge.train_priors(profile, pool, [entry], [{**source, "catalog_version": "different"}]) == {}
    assert knowledge.train_priors(profile, pool, [entry], [{**source, "contains_final": True}]) == {}


def test_verified_final_inputs_compute_dsr_with_lock_unchanged(sessions, tmp_path, clock):
    from math import sin
    from sqlalchemy import select
    from app.regular_campaigns.models import Campaign, CampaignRun, Candidate

    case, *_ = audit_case(sessions, tmp_path, clock)
    original_lock = case.view()["result"]["locked"]
    with case.repo.write() as db:
        campaign = db.get(Campaign, case.id)
        run = db.get(CampaignRun, case.id)
        subject = db.scalar(select(Candidate).filter_by(campaign_id=case.id, arm="A", local_ref="root-1"))
        days = campaign.preview["schedule"]["final"]
        sample = [0.01 + 0.2 * sin(i / 3) for i in range(len(days))]
        run.pool = {**run.pool, "overfit_evidence": {subject.trial: {
            "phase": "FINAL", "lock": original_lock, "region": "TWN", "owner": case.owner, "verified": True,
            "catalog_version": run.profile["version"], "dates": days, "calendar_verified": True,
            "returns": sample, "returns_verified": True, "trials_complete": True, "basis": "daily",
            "trials": [{"id": "local-trial", "basis": "daily", "returns": sample, "verified": True}],
        }}}
    page = case.service.audit("TWN", case.id, view="report")
    checks = {row["name"]: row for row in page["report"]["overfit"]["subjects"][0]["checks"]}
    assert 0 < checks["dsr"]["value"] < 1 and checks["dsr"]["reason"] is None
    assert checks["pbo"]["value"] is None and checks["regime"]["reason"]
    assert case.view()["result"]["locked"] == original_lock


def test_bound_playbook_uses_exact_published_version_and_preserves_a_order(sessions, tmp_path, clock):
    import json
    from uuid import uuid4
    from app.db.models import OpsPlaybookSnapshot
    from app.ops_center import jobs

    case, *_ = audit_case(sessions, tmp_path, clock)
    profile = case.sources.profiles["twn-d1"]
    pool = {**case.sources.pools["twn-sample"], "expressions": ["rank(open)", "rank(close)"],
            "comparison": {"a_order": ["rank(open)", "rank(close)"]}}
    refs = [{"id": "fixture-train-source", "verified": True, "phase": "TRAIN", "region": "TWN",
             "catalog_version": profile["version"], "settings": profile["settings"],
             "dates": profile["periods"]["train"], "contains_final": False, "expression": "rank(close)", "sharpe": 2}]
    item = {"source_id": "fixture-train-source", "verdict": "PASS", "sharpe": 2,
            "region": "TWN", "expression": "rank(close)"}
    with case.repo.write() as db:
        now = jobs._utc(clock())
        policy = jobs.materialize_policy(db, case.owner, now)
        db.add(OpsPlaybookSnapshot(id=str(uuid4()), account_id=case.owner, region="@ACCOUNT", kind="PLAYBOOK",
            created_at=now, as_of=now, policy_revision=policy.revision, rules_version="fixture", input_hash="a"*64,
            version=1, status="COMPLETE", input_json=json.dumps({"source_refs": refs}),
            results_json=json.dumps({"items": [item]})))
        db.flush()
        frozen = knowledge.bind_playbook(db, profile, pool, 1, clock())
    assert frozen["playbook"]["matches"] == 1
    assert list(frozen["playbook_priorities"]) == ["rank(close)"]
    assert frozen["comparison"]["a_order"] == ["rank(open)", "rank(close)"]
