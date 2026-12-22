import json
import os
from pathlib import Path

import pytest

from .test_us1_contract import API, FORM, campaign, command, open_preview


from .us6_fixture import saved_catalog


def source(kind, **details):
    return {"kind": kind, "universe": "TOP500", "delay": 1, "instrument": "EQUITY", **details}


def inputs(profile, *parts, **opts):
    return {"catalog_version": profile["version"], "sources": list(parts), **opts}


def post_sources(client, base, revision, proposal):
    return client.post(base + "/proposals", json=command(revision, **proposal))


def test_twn_sources_fold_and_replay_locally(campaign):
    client, src, transport = campaign
    profile = saved_catalog(src)
    base, row = open_preview(client)
    data = inputs(profile,
        source("DATA", fields=["close", "zero_field", "unknown_field", "private_field"]),
        source("ALPHA_LAB", expressions=["rank( close )", "rank(news_vec)", "vec_avg(close)"]),
        source("TEMPLATE", expressions=["rank(vec_avg(news_vec))", "ts_mean(open, 22)"]),
        source("AUTOPILOT", method="LOCAL", fields=["close"]),
        source("STRATEGY", hypotheses=[{"idea": "Level", "fields": ["close"], "sign": "+", "horizon": 22}]),
    )
    payload = command(row["revision"], **data)
    saved = client.post(base + "/proposals", json=payload)
    assert saved.status_code == 200, saved.text
    row = saved.json()
    assert row["state"] == "DRAFT" and row["preview"] is None
    report = row["draft"]["proposal_pool"]
    assert report["candidates"][0]["expression"] == "rank(close)"
    assert [item["kind"] for item in report["candidates"][0]["origins"]] == ["DATA", "ALPHA_LAB", "AUTOPILOT", "STRATEGY"]
    codes = {entry["reason"] for entry in report["rejected"]}
    assert {"COVERAGE_ZERO", "COVERAGE_UNKNOWN", "FIELD_NOT_AVAILABLE", "VECTOR_NO_REDUCE", "MATRIX_VEC"} <= codes
    assert saved.json() == client.post(base + "/proposals", json=payload).json()
    restored = client.get(base + "?region=TWN").json()
    assert restored["draft"]["proposal_pool"] == report
    assert not transport.sends
    preview = client.post(base + "/preview", json=command(row["revision"])).json()
    assert preview["preview"]["candidate_count"] == len(report["candidates"])
    assert preview["preview"]["proposal_pool"]["digest"] == report["digest"]
    done = client.post(base + "/start", json=command(preview["revision"], digest=preview["preview"]["digest"], mode="OFFLINE"))
    assert done.status_code == 202, done.text
    posts = [trial for step, trial in transport.sends if step == "pilot"]
    assert len(set(posts)) == len(posts)
    assert len(posts) == len(report["candidates"])
    assert post_sources(client, base, done.json()["revision"], data).status_code == 409
    if os.getenv("CAMPAIGN029_EVIDENCE"):
        out = Path(os.environ["CAMPAIGN029_EVIDENCE"]) / "twn-sources.json"
        out.write_text(json.dumps({"pool": report, "pilot_received": len(posts)}, indent=2), encoding="utf-8")


def test_filters_caps_and_version_changes(campaign):
    client, src, transport = campaign
    profile = saved_catalog(src)
    base, row = open_preview(client)
    spec = inputs(profile, source("DATA"),
                  source("TEMPLATE", expressions=["ts_mean(close, 22)", "ts_mean(close, 44)"]),
                  source("LIBRARY", expressions=["ts_mean(close,22)"]),
                  datasets=["pv1"], pyramid="TOP", per_field=1)
    saved = post_sources(client, base, row["revision"], spec)
    assert saved.status_code == 200, saved.text
    row = saved.json()
    report = row["draft"]["proposal_pool"]
    assert [r["expression"] for r in report["candidates"]] == ["rank(close)", "rank(open)"]
    assert [r["reason"] for r in report["reserves"]] == ["FIELD_CAP", "FIELD_CAP"]
    assert [o["kind"] for o in report["reserves"][0]["origins"]] == ["TEMPLATE", "LIBRARY"]
    profile["proposal_catalog"]["fields"]["close"]["permitted"] = False
    preview = client.post(base + "/preview", json=command(row["revision"]))
    assert preview.status_code == 409
    assert not transport.sends


def test_unsupported_dispatch_and_external_never_send(campaign):
    client, src, transport = campaign
    profile = saved_catalog(src)
    base, row = open_preview(client)
    query = inputs(profile, source("AUTOPILOT", method="RUNNER", fields=["close"]),
                   source("ALPHA_LAB", method="EXTERNAL", saved_ref="missing"))
    resp = post_sources(client, base, row["revision"], query)
    assert resp.status_code == 200, resp.text
    row = resp.json()
    assert [entry["reason"] for entry in row["draft"]["proposal_pool"]["rejected"]] == [
        "SOURCE_DISPATCH_UNSEPARABLE", "EXTERNAL_APPROVAL_REQUIRED",
    ]
    preview = client.post(base + "/preview", json=command(row["revision"])).json()
    assert preview["preview"]["blocked"] == ["EMPTY_POOL"]
    assert not transport.sends

def test_transfer_create_restart_and_scope(campaign):
    client, src, transport = campaign
    profile = saved_catalog(src)
    body = command(0, **FORM, proposal_plan=inputs(profile, source("TEMPLATE", expressions=["rank(close)"])))
    saved = client.post(API + "/drafts", json=body)
    assert saved.status_code == 201, saved.text
    row = saved.json()
    assert client.post(API + "/drafts", json=body).json() == row
    assert client.get(API + "/" + row["id"] + "?region=TWN").json() == row
    payload = command(row["revision"], **FORM)
    edit = client.post(API + "/" + row["id"] + "/draft", json=payload)
    assert edit.json()["draft"]["proposal_pool"] == row["draft"]["proposal_pool"]
    reselect = post_sources(client, API + "/" + row["id"], edit.json()["revision"], body["proposal_plan"])
    assert reselect.json()["draft"]["proposal_pool"]["digest"] == row["draft"]["proposal_pool"]["digest"]
    assert client.get(API + "/" + row["id"] + "?region=EUR").status_code == 403
    assert not transport.sends


def test_external_saved_record_remains_separate_and_uncertain(campaign):
    client, src, transport = campaign
    profile = saved_catalog(src)
    src.generation_records["saved-ai"] = {
        "owner": profile["owner"], "region": "TWN", "catalog_version": profile["version"], "origin": "ALPHA_LAB",
        "status": "UNCERTAIN", "started_at": "2026-12-18T07:55:00Z", "charged": "0.20",
        "grant": {"provider": "fixture", "allowed_fields": ["close"], "unit": "USD", "cap": "1",
                  "approved_until": "2026-12-18T07:59:00Z", "confirmation_id": "synthetic-approval"},
    }
    base, row = open_preview(client)
    query = inputs(profile, source("ALPHA_LAB", method="EXTERNAL", saved_ref="saved-ai"))
    raw = post_sources(client, base, row["revision"], query)
    assert raw.status_code == 200, raw.text
    row = raw.json()
    snapshot = row["draft"]["proposal_pool"]
    reason, = snapshot["rejected"]
    assert reason["reason"] == "EXTERNAL_RESULT_UNCERTAIN"
    assert reason["external"]["charged"] == "0.20"
    assert snapshot["external_costs"] == [reason["external"]]
    assert snapshot["candidates"] == []
    # Completion at the provider can be imported only by making a new source selection.
    src.generation_records["saved-ai"].update(status="COMPLETED", expressions=["rank(close)", "rank(open)"])
    frozen = client.get(base + "?region=TWN").json()
    assert frozen["draft"]["proposal_pool"] == snapshot
    result = post_sources(client, base, row["revision"], query).json()["draft"]["proposal_pool"]
    assert result["candidates"][0]["expression"] == "rank(close)"
    assert result["candidates"][0]["origins"][0]["external"]["unit"] == "USD"
    assert [r["reason"] for r in result["rejected"]] == ["EXTERNAL_FIELD_OUTSIDE_GRANT"]
    assert not transport.sends
