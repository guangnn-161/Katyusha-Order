from copy import deepcopy

import pytest
from sqlalchemy import select

from app.regular_campaigns import dossier, handoffs
from app.regular_campaigns.errors import CampaignError
from app.regular_campaigns.models import Campaign, Handoff
from app.regular_campaigns.repository import Repository
from .fixtures import NOW, test_identity as identity_provider


def setup(sessions):
    repo = Repository(sessions, identity_provider(), verify_schema=lambda db: None)
    profile = {"settings": {"region": "TWN", "universe": "TOP500", "delay": 1},
               "periods": {"train": ["2022-01-01", "2022-01-02"],
                           "validation": ["2023-01-01"], "final": ["2024-01-01"]}}
    with repo.write() as db:
        view = repo.create(db, identity_provider()(), "TWN", {})
        campaign = db.get(Campaign, view["id"])
        campaign.preview = {"digest": "6"*64, "schedule": profile["periods"]}
        a = dossier.ensure(db, campaign, {"candidate_id": "root", "expression": "rank(close)",
                                          **profile}, NOW, role="PRIMARY", source="pool")
    return repo, view["id"], a.id, profile


def test_handoff_replay_and_version(sessions):
    repo, cid, aid, _ = setup(sessions)
    with repo.write() as db:
        root = dossier.find(db, db.get(Campaign, cid), aid)
        def submit(version, state, reason, previous=None):
            return handoffs.resolve(
                db, root, sender="LADDER", receiver="RESCUE", purpose="DECAY", version=version,
                state=state, reason=reason, now=NOW, previous=previous,
            )
        first = submit("v1", "WAITING", "WAIT_FOR_TRAIN")
        assert submit("v1", "WAITING", "WAIT_FOR_TRAIN").id == first.id
        with pytest.raises(CampaignError, match="changed"):
            submit("v1", "REJECTED", "DIFFERENT")
        next_row = submit("v2", "ACCEPTED", "TRAIN_READY", previous=first.id)
        assert next_row.previous == first.id and next_row.work_id
        handoffs.complete(db, next_row, "observed-repair", NOW)
        rejected = submit("v3", "REJECTED", "NO_VARIANT", previous=next_row.id)
        assert rejected.work_id is None
        assert len(list(db.scalars(select(Handoff)))) == 3
        assert first.state == "WAITING"


def test_dossier_sources_scope_and_late_alpha_binding(sessions):
    repo, cid, aid, profile = setup(sessions)
    with repo.write() as db:
        campaign = db.get(Campaign, cid)
        root = dossier.find(db, campaign, aid)
        dossier.ensure(db, campaign, {"candidate_id": "root", "expression": root.expression, **profile},
                       NOW, role="PRIMARY", source="cache")
        assert dossier.view(db, campaign, root)["overview"]["alpha_id"] is None
        dossier.bind(db, campaign, root, {"account": campaign.owner, "trial": root.trial,
                     "alpha_id": "native29", "verified": True}, NOW)
        read = dossier.view(db, campaign, root)
        assert read["dossier_key"] == aid and read["overview"]["alpha_id"] == "native29"
        assert set(read["overview"]["sources"]) == {"brain", "cache", "pool"}
        assert read["overview"]["brain_url"].endswith("/native29")
        other = dossier.ensure(db, campaign, {"candidate_id": "other", "expression": "rank(volume)",
                                             **profile}, NOW, role="PRIMARY", source="pool")
        dossier.bind(db, campaign, other, {"account": campaign.owner, "trial": other.trial,
                     "alpha_id": "native29", "verified": True}, NOW)
        for row in (root, other):
            assert dossier.view(db, campaign, row)["overview"]["alpha_id"] is None
            assert dossier.view(db, campaign, row)["overview"]["simulation_phase"] == "RECONCILE_REQUIRED"
        # Saved candidate identity resolves only through a verified campaign owner.
        from app.heuristics.dossier import DossierNotFoundError, get_alpha_dossier
        with pytest.raises(DossierNotFoundError):
            get_alpha_dossier(db, "second-account", "campaign:" + aid)


def test_dossier_filters_final_and_comparison_by_common_days(sessions):
    repo, cid, aid, profile = setup(sessions)
    with repo.write() as db:
        campaign = db.get(Campaign, cid)
        root = dossier.find(db, campaign, aid)
        child = dossier.ensure(db, campaign, {"candidate_id": "child", "parent": "root",
                               "expression": root.expression, **profile}, NOW, role="REPAIR", source="repair")
        days = profile["periods"]["train"]
        raw = dict(source="FIXTURE", phase="TRAIN", dates=days, period=[days[0], days[-1]],
                   metrics={"fitness": 0.0}, pnl_points=[[days[0], 0.1], [days[1], 0.2]])
        for row in (root, child):
            dossier.observe_measurement(db, campaign, row, raw, phase="TRAIN", sources={"FIXTURE"}, now=NOW)
            leaked = deepcopy(raw)
            leaked["dates"], leaked["period"] = [days[0], "2024-01-01"], [days[0], "2024-01-01"]
            assert not dossier.observe_measurement(db, campaign, row, leaked, phase="TRAIN",
                                                   sources={"FIXTURE"}, now=NOW)
            final = dict(raw, phase="FINAL", dates=["2024-01-01"], period=["2024-01-01", "2024-01-01"])
            assert not dossier.observe_measurement(db, campaign, row, final, phase="FINAL",
                                                   sources={"FIXTURE"}, now=NOW)
        panel = dossier.view(db, campaign, child, compare_to=root)
        assert panel["comparison"]["phases"]["train"]["overlap_days"] == 2
        assert panel["pnl_performance"]["train"]["metrics"]["fitness"]["value"] == 0
        assert "final_is" not in panel["pnl_performance"]


from .test_us1_contract import campaign  # noqa: E402,F401


def test_twn_dossiers_and_recipients_through_rest(campaign, monkeypatch):
    import json
    import os
    from pathlib import Path

    from app.analytics.alpha_library import library_rows
    from app.heuristics import service as h22
    from app.modules.ops_center.campaign_routes import get_campaign_service
    from .test_us1_pipeline import run

    client, _, transport = campaign
    result = run(client)
    scope = "/api/ops-center/campaigns/" + result["id"]
    original_sends = list(transport.sends)
    root, child = result["result"]["shortlist"]
    reply = client.get(f'{scope}/candidates/{child["dossier_id"]}?region=TWN')
    assert reply.status_code == 200, reply.text
    panel = reply.json()
    assert panel["lineage"]["parent_refs"]
    assert panel["lineage"]["diffs"] == [{"setting": "decay", "before": 4, "after": 12}]
    assert panel["overview"]["brain_url"] is None
    assert panel["comparison"]["phases"]["train"]["overlap_days"] == 3
    assert panel["checks"][0]["source"] == "synthetic_fixture"
    assert client.get(f'{scope}/candidates/{root["dossier_id"]}?region=USA').status_code == 404
    draft_payloads = {}
    for item in result["result"]["probe_drafts"]:
        target = item["receiver"]
        route = f'{scope}/probe-drafts/{item["work_id"]}?region=TWN&target='
        assert client.get(route + ("HEURISTICS" if target == "EVOLUTION" else "EVOLUTION")).status_code == 404
        resp = client.get(route + target)
        assert resp.status_code == 200, resp.text
        draft = resp.json()
        assert draft["candidate_id"] == item["candidate_id"]
        assert draft["fields"] == [["pv1", "close"]] and draft["source"] == "probe"
        assert len(draft["terms"]) == 1 and "pnl" not in draft["terms"][0]
        draft_payloads[target] = draft
    assert set(draft_payloads) == {"EVOLUTION", "HEURISTICS"}
    assert {item["reason"] for item in result["result"]["probe_rejections"]} == {"GEN1_REQUIRED"}
    draft = draft_payloads["HEURISTICS"]
    with client.app.dependency_overrides[get_campaign_service]().repo.sessions() as db:
        rows = library_rows(db, "fixture-account", [], source="campaign")
        assert any(r.get("campaign_dossier", {}).get("candidate_id") == child["dossier_id"] for r in rows)
        assert all(r["alpha_url"] is None for r in rows)
        assert library_rows(db, "second-account", [], source="campaign") == []
        schedule = {}
        for p, name in (("train", "train"), ("validation", "validation"), ("final", "final_is")):
            days = draft["schedule"][p]
            schedule[name] = {"start": days[0], "end": days[-1]}
            schedule[p + "_dates"] = days
        schedule["send_batches"] = []
        request = dict(study_type="single", execution="offline", profile=draft["profile"], schedule=schedule,
                       arms=[{"arm_id": "active", "mode": "vns", "seed": 42}], min_pnl_days=2,
                       selection_rule="validation", catalog_snapshot_id=draft["catalog_ref"],
                       term_snapshot_id=draft["id"], campaign_probe_draft=draft["id"],
                       term_ids=draft["parent_ids"], dataset="pv1",
                       local_eval_cap=5, brain_sim_cap=0, shared_probe_cap=0, shortlist_cap=2)
        preview = h22.create_preview(db, "fixture-account", request)
        assert preview["source_terms"][0]["term_id"] == draft["parent_ids"][0]
        assert preview["budget"]["brain_sim_cap"] == 0
        for patch in [{"campaign_probe_draft": draft_payloads["EVOLUTION"]["id"]},
                      {"execution": "live"}, {"term_ids": ["not-gen1"]}]:
            with pytest.raises(h22.ValidationError):
                h22.create_preview(db, "fixture-account", request | patch)
    assert transport.sends == original_sends
    out = os.getenv("CAMPAIGN029_EVIDENCE")
    if out:
        data = dict(campaign=result, dossier=panel, drafts=draft_payloads)
        (Path(out) / "handoffs.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
