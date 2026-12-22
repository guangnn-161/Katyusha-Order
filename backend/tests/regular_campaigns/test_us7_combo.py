from datetime import datetime, timezone

from .us7_fixture import combo_case


def test_combo_requires_matching_dates_and_os_with_corr_veto():
    from app.regular_campaigns.adapters import combo

    profile, parents, scope, os_snapshot = combo_case()
    now = datetime(2026, 12, 10, tzinfo=timezone.utc)
    okay, reasons = combo.propose(profile, *parents, os_snapshot, now)
    assert okay and not reasons and okay["forecast"]["fitness_delta"] > 0
    assert [p["role"] for p in okay["parents"]] == ["LEADING", "COMPANION"]
    blocked, reasons = combo.propose(profile, *parents, None, now)
    assert blocked is None and "OS_POOL_MISSING" in reasons
    shifted = {**parents[1], "train": {**parents[1]["train"], "period": [parents[1]["train"]["dates"][1], parents[1]["train"]["dates"][-1]]}}
    assert combo.propose(profile, parents[0], shifted, os_snapshot, now)[1] == ["TRAIN_WINDOW_MISMATCH"]
    bad = {**os_snapshot, "alphas_json": [{"alpha_id": "os-x", "stage": "OS", "account_id": scope["account_id"],
                                            "region": scope["region"]}],
           "pnl_json": {"os-x": okay["comparator_curve"]}}
    rejected, veto = combo.propose(profile, *parents, bad, now)
    assert rejected is None and "CORRELATION_VETO" in veto


def test_duplicate_and_ancestor_filters_prefer_existing_trials():
    from app.regular_campaigns.search import duplicate_reason
    assert duplicate_reason("old", {"old"}, {"old": "RECEIVED"}) == "ANCESTOR_TRIAL"
    assert duplicate_reason("shared", {"old"}, {"shared": "RECEIVED"}) == "DUPLICATE_TRIAL"
    assert duplicate_reason("new", {"old"}, {}) is None


def test_combo_orchestrator_shares_one_slot_and_source_job(sessions, tmp_path, clock):
    from app.db.models import OpsDurableJob
    from .us3_fixture import Case
    from .us7_fixture import Fixture, direction, source

    profile, pool, provider = source(full=True)
    _, _, _, snapshot = combo_case()
    pool["os_pool"] = snapshot
    cfg = direction("COMBO")
    case = Case(sessions, tmp_path, clock, auto=True, sources=provider, fixture=Fixture(profile),
                draft_override={"budget": 3, "pilot": 2, "rescue": 0, "robustness": 0,
                                "direction_plan": {"sim_cap": 1, "local_cap": 4, "directions": [cfg, direction("VNS")]}})
    for _ in range(50):
        case.worker.sweep()
        state = case.view()
        if state["state"] == "COMPLETED":
            break
        for item in case.jobs():
            if item["status"] == "QUEUED":
                case.approve("DISPATCH", job=item)
            elif item["status"] in {"RECEIPT_KNOWN", "POLLING"}:
                case.approve("TRACK_RECEIPT", job=item)
    assert state["state"] == "COMPLETED"
    assert state["result"]["budget"]["received"] == 3
    assert state["result"]["directions"][0]["received"] == 1
    unspent = state["result"]["directions"][1]
    assert unspent["issues"] == ["SHARED_SIM_CAP"] and unspent["evaluations"] == 0
    search_job = next(row for row in case.jobs() if row["stage"] == "search")
    with sessions() as db:
        assert db.get(OpsDurableJob, search_job["id"]).source_branch == "RESCUE_TUNER"
    assert case.count("SUBMIT") == 0
