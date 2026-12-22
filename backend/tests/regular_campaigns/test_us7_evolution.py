import json

from .us7_fixture import Fixture, direction, source


def test_durable_search_restart_receipts_and_lineage(sessions, tmp_path, clock):
    from sqlalchemy import select
    from app.regular_campaigns.models import Candidate, SearchRound
    from .us3_fixture import Case

    profile, pool, provider = source(full=True)
    targets = [direction("EVOLUTION", generations=2, sim_cap=2, per_line=2),
               direction("VNS", sim_cap=1), direction("PATH", sim_cap=1),
               direction("MEMETIC_LEGACY", sim_cap=1), direction("MEMETIC_NEWORDER", sim_cap=1, mixed=True)]
    case = Case(sessions, tmp_path, clock, auto=True, sources=provider, fixture=Fixture(profile),
                draft_override={"budget": 8, "pilot": 2, "rescue": 0, "robustness": 0,
                                "direction_plan": {"sim_cap": 6, "local_cap": 160, "directions": targets}})
    saved = None
    restarted = set()

    def restart(current, cycle):
        nonlocal saved
        with sessions() as db:
            rows = list(db.scalars(select(SearchRound).filter_by(campaign_id=case.id)))
            stamp = [(row.direction, row.generation, row.snapshot) for row in rows]
        if stamp and not restarted:
            import copy
            saved = copy.deepcopy(stamp[0])
            restarted.add(cycle)
            current.restart()
        if saved and stamp:
            assert stamp[0] == saved

    for cycle in range(100):
        case.worker.sweep()
        if case.view()["state"] == "COMPLETED":
            break
        for job in case.jobs():
            if job["status"] == "QUEUED":
                case.approve("DISPATCH", job=job)
            elif job["status"] in {"RECEIPT_KNOWN", "POLLING"}:
                case.approve("TRACK_RECEIPT", job=job)
        restart(case, cycle)
    else:
        raise AssertionError(case.jobs())
    assert restarted
    stats = case.view()["result"]
    assert stats["budget"]["received"] <= 8 and stats["budget"]["held"] == 0
    developments = stats["directions"]
    evolution = next(item for item in developments if item["kind"] == "EVOLUTION")
    assert evolution["received"] == 2 and evolution["generations"] == 2
    assert sum(item["received"] for item in developments) == stats["budget"]["steps"]["search"]
    assert sum(item["evaluations"] for item in developments) <= 160
    posted = [payload["trial"] for job in case.jobs()
              for payload in (case.posted_payload(job["id"]) or ())]
    assert len(posted) == len(set(posted)) == stats["budget"]["received"]
    with sessions() as db:
        rows = list(db.scalars(select(SearchRound).filter_by(campaign_id=case.id)))
        assert all(row.snapshot["rng"] for row in rows)
        child = next(c for c in evolution["children"] if c["generation"] == 2)
        measured = db.get(Candidate, child["candidate_id"])
        assert measured.role != "PROBE"
    dossier = case.service.dossier("TWN", case.id, child["candidate_id"])
    assert dossier["lineage"]["parent_refs"]
    assert dossier["lineage"]["development"][0]["generation"] == 2
    assert case.count("SUBMIT") == 0

    import os
    from pathlib import Path
    if output := os.getenv("CAMPAIGN029_EVIDENCE"):
        (Path(output) / "twn-directions.json").write_text(json.dumps({
            "budget": stats["budget"], "directions": developments, "posts": case.count("POST"),
            "checks": case.count("CHECK"), "duplicate_trials": len(posted)-len(set(posted)),
            "restart": True, "submit": 0,
        }, indent=2), encoding="utf-8")


def test_evolution_saved_gen1_never_accepts_a_mutated_term():
    from random import Random
    from app.regular_campaigns.adapters import evolution
    profile, pool = source()
    seeds, issues = evolution.gen1(profile, pool["memetic_gen1"])
    assert len(seeds) == 4 and "GEN1_REQUIRED" in issues
    result, count, _ = evolution.propose(direction("EVOLUTION"), profile, seeds, Random(3), 5)
    assert result and 0 < count <= 5
    assert result[0]["parents"][0]["role"] == "GEN1"


def test_verified_campaign_gen1_reference_is_bound_to_snapshot(sessions, tmp_path, clock):
    from app.regular_campaigns.adapters import probes
    from app.regular_campaigns.models import Campaign, CampaignRun
    from .us3_fixture import Case

    profile, pool, provider = source(full=True)
    first = Case(sessions, tmp_path, clock, auto=True, sources=provider, fixture=Fixture(profile))
    with first.repo.write() as db:
        original = db.get(Campaign, first.id)
        probes.prepare(db, original, profile, pool, clock())
        draft = next(row for row in probes.list_for_campaign(db, original) if row["receiver"] == "EVOLUTION")
    cfg = direction("EVOLUTION", origin="GEN1", source_campaign=first.id, gen1_draft=draft["work_id"])
    second = Case(sessions, tmp_path, clock, auto=True, sources=provider, fixture=Fixture(profile),
                  draft_override={"robustness": 0, "direction_plan": {"sim_cap": 2, "local_cap": 8, "directions": [cfg]}})
    with sessions() as db:
        frozen = db.get(CampaignRun, second.id)
        terms = frozen.pool["direction_gen1"]["0"]
        assert len(terms) == 4 and all(row["term_id"].startswith("handoff-") for row in terms)
        assert all(row["provenance"]["verified"] for row in terms)
        assert frozen.profile["periods"]["train"] == profile["periods"]["train"]
    assert first.count("POST") == second.count("POST") == 0

def test_phase_projection_does_not_offer_final_or_aggregated_evidence():
    from app.regular_campaigns.search import _train

    profile, _ = source()
    transport = Fixture(profile)
    parent = {"candidate_id": "accepted-root", "expression": "ts_mean(close,22)", "settings": profile["settings"]}
    evidence = transport.eval_candidate(parent)
    baseline = _train(parent, evidence, profile, transport)
    changed = {**evidence, "final": {"metrics": {"fitness": -9999}}, "validation": {}}
    assert baseline == _train(parent, changed, profile, transport)
    assert _train(parent, {**evidence, "train": {**evidence["train"], "aggregate": True}}, profile, transport) is None


def test_expired_unsent_search_group_releases_the_shared_slot(sessions, tmp_path, clock):
    from datetime import timedelta
    from .us3_fixture import Case

    profile, _, provider = source(full=True)
    cfg = direction("EVOLUTION")
    case = Case(sessions, tmp_path, clock, auto=True, sources=provider, fixture=Fixture(profile),
                draft_override={"budget": 3, "pilot": 2, "rescue": 0, "robustness": 0,
                                "direction_plan": {"sim_cap": 1, "local_cap": 4, "minutes": 1, "directions": [cfg]}})
    for _ in range(12):
        case.worker.sweep()
        jobs = case.jobs()
        if pending := next((row for row in jobs if row["stage"] == "search"), None):
            break
        for item in jobs:
            if item["status"] == "QUEUED":
                case.approve("DISPATCH", job=item)
            elif item["status"] in {"RECEIPT_KNOWN", "POLLING"}:
                case.approve("TRACK_RECEIPT", job=item)
    else:
        raise AssertionError("Expected an unsent development group")
    posts = case.count("POST")
    case.approve("DISPATCH", job=pending)
    clock.now += timedelta(minutes=2)
    case.worker.tick("TWN", case.id, pending["id"])
    stopped = next(row for row in case.jobs() if row["id"] == pending["id"])
    assert stopped["status"] == "CANCELLED" and stopped["members"][0]["state"] == "RELEASED"
    assert stopped["reason"] == "DIRECTION_EXPIRED_UNSENT"
    assert case.count("POST") == posts
