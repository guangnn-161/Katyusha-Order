"""Spec 027 T030 offline history, correction and export acceptance."""

import codecs
import csv
import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from sqlalchemy.exc import IntegrityError

from app.db import models as M
from app.ops_center.history import record_link_eligibility
from app.osmosis.service import OsmosisService
from test_ops_center_027 import A, ACTOR, B, EUR, NOW, USA, cmd, iso, migrated_db, offline, osm_snapshot, scenario
from test_osmosis_023 import FakeOsmosisGateway

HISTORY = "/history"
EXPORT = "/exports/history"
ACCOUNT = {"view": "account"}
REGIONAL = {"region": USA}
SCOPE_KEY = f"{USA}/D1"
COLUMNS = (
    "id", "ingest_seq", "occurred_at", "region", "actor_id", "channel", "event_type", "status", "reason",
    "alpha_id", "job_id", "queue_id", "overfit_id", "knowledge_id", "spc_id", "corrected_event_id", "tool_name",
    "latency_ms", "evidence", "dossier_url", "osmosis_url", "osmosis_scope_key", "link_reasons",
)


def append_event(s, reason, *, when=NOW, status="VALID", evidence=None, **subjects):
    # Inject saved evidence at ingestion so event time can vary independently of arrival order.
    with s.sessions.begin() as db:
        scope = s.scope()
        saved = dict(evidence or {})
        if subjects:
            saved["link_eligibility"] = record_link_eligibility(
                db, scope.account_id, scope.region, **subjects,
            )
        row = s.service._audit(db, scope, when.replace(tzinfo=None), "OSMOSIS_ORDER_PREVIEW", status, reason,
                               evidence=saved, **subjects)
        return row.id


def ids(items):
    return [item["id"] for item in items]


def download(s, filters, watermark, format_):
    return s.request("GET", EXPORT, params=filters | {"format": format_, "watermark": watermark})


def test_history_cas_replay_partitions_and_immutable_correction(scenario):
    s = scenario
    regional_id = append_event(s, "USA job")
    contenders = [cmd(reason="First policy edit", changes={"pbo_threshold": 0.21}),
                  cmd(reason="Second policy edit", changes={"pbo_threshold": 0.22})]
    barrier = Barrier(2, timeout=10)

    def patch(body):
        with s.http() as client:
            barrier.wait()
            return client.patch("/api/ops-center/policy", json=body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(patch, contenders))
    assert sorted(result.status_code for result in responses) == [200, 409]
    winner = next(i for i, result in enumerate(responses) if result.status_code == 200)
    conflict = responses[1 - winner].json()["error"]
    assert (conflict["code"], conflict["details"]["current_revision"]) == ("REVISION_CONFLICT", 1)
    committed = responses[winner].json()
    assert committed["revision"] == 1
    assert s.request("PATCH", "/policy", json=contenders[winner]).json() == committed
    s.request("PATCH", "/policy", json=contenders[winner] | {"reason": "Changed replay"},
              status=409, code="HASH_MISMATCH")

    events = s.get(HISTORY, params=ACCOUNT)["items"]
    assert [(e["event_type"], e["status"]) for e in events] == [
        ("COMMAND_CALL", "CONFLICT"), ("COMMAND_CALL", "REPLAY"),
        ("COMMAND_CALL", "CONFLICT"), ("POLICY_CHANGED", "OK"),
    ]
    assert all(e["region"] is None and e["actor_id"] == ACTOR and e["channel"] == "UI" for e in events)
    original_id = events[-1]["id"]
    original = s.get(f"{HISTORY}/{original_id}", params=ACCOUNT)
    assert original == events[-1] | {"brain_calls": 0}
    assert original["evidence"]["after"] == committed
    assert original["reason"] == contenders[winner]["reason"]
    assert ids(s.get(HISTORY)["items"]) == [regional_id]
    s.get(f"{HISTORY}/{original_id}", status=404, code="NOT_FOUND")
    s.get(f"{HISTORY}/{regional_id}", params=ACCOUNT, status=404, code="NOT_FOUND")

    correction_path = f"{HISTORY}/{original_id}/corrections"
    correction = cmd(1, view="account", reason="Correct interpretation",
                     correction={"verified": True, "score": -2.5, "missing": None})
    result = s.post(correction_path, correction)
    assert (result["event_type"], result["corrected_event_id"], result["actor_id"]) == (
        "CORRECTION", original_id, ACTOR,
    )
    assert result["id"] != original_id and result["ingest_seq"] > original["ingest_seq"]
    assert result["reason"] == correction["reason"]
    assert result["evidence"] == {"correction": correction["correction"], "source_refs": []}
    assert s.post(correction_path, correction, status=200) == result
    assert s.get(f"{HISTORY}/{result['id']}", params=ACCOUNT) == result
    assert s.get(f"{HISTORY}/{original_id}", params=ACCOUNT) == original
    assert ids(s.get(HISTORY, params=ACCOUNT | {"event_type": "CORRECTION"})["items"]) == [result["id"]]
    with pytest.raises(IntegrityError), s.engine.begin() as db:
        db.exec_driver_sql("UPDATE ops_center_audit_events SET reason = 'rewritten' WHERE id = ?", (original_id,))
    assert s.get(f"{HISTORY}/{original_id}", params=ACCOUNT) == original

    s.state.region = EUR
    eu_id = append_event(s, "EUR job")
    assert ids(s.get(HISTORY)["items"]) == [eu_id]
    assert original_id in ids(s.get(HISTORY, params=ACCOUNT)["items"])
    s.get(f"{HISTORY}/{regional_id}", status=404, code="NOT_FOUND")
    s.state.account, s.state.region = B, USA
    other_id = append_event(s, "Other account")
    assert ids(s.get(HISTORY)["items"]) == [other_id]
    assert s.get(HISTORY, params=ACCOUNT)["items"] == []
    s.get(f"{HISTORY}/{regional_id}", status=404, code="NOT_FOUND")
    s.post(correction_path, cmd(1, view="account", reason="Foreign event", correction={}),
           status=404, code="NOT_FOUND")


def test_frozen_history_pagination_and_typed_exports(scenario):
    s = scenario
    start, end = NOW - timedelta(hours=2), NOW + timedelta(hours=2)
    filters = REGIONAL | {"event_type": "OSMOSIS_ORDER_PREVIEW", "status": "VALID", "from": iso(start), "to": iso(end)}
    unsafe = ["=SUM(A1:A2)", "+text", "-text", "@text", "\tindented", "\rcarriage",
              " \u200b=hidden", "\u00a0\x01+hidden", " \u200b\tindented"]
    text = 'Tiếng Việt "ghi chú", dòng đầu\r\ndòng sau'
    evidence = {"count": -7, "weight": -1.25, "verified": True, "missing": None,
                "nested": [{"available": False, "labels": ["Tiếng Việt", None]}]}
    selected = {append_event(s, reason, evidence=evidence): reason for reason in [*unsafe, text]}
    at_start = append_event(s, "inclusive UTC start", when=start, evidence=evidence)
    selected[at_start] = "inclusive UTC start"
    append_event(s, "excluded UTC end", when=end)
    append_event(s, "excluded status", status="INVALID")
    account_policy = s.request("PATCH", "/policy",
                               json=cmd(reason="Account-only event", changes={"pbo_threshold": 0.2})).json()
    assert account_policy["revision"] == 1
    s.state.region = EUR
    append_event(s, "other region")
    s.state.account, s.state.region = B, USA
    append_event(s, "other account")
    s.state.account = A

    expected = list(reversed(selected))
    page = s.get(HISTORY, params=filters | {"limit": 2})
    assert ids(page["items"]) == expected[:2]
    assert page["items"][0]["occurred_at"] < page["items"][1]["occurred_at"]
    assert page["brain_calls"] == 0 and page["next_cursor"]
    watermark = page["watermark"]
    late = append_event(s, "backdated arrival", when=NOW - timedelta(hours=1))
    current = append_event(s, "same event time as existing rows")
    correction = s.post(f"{HISTORY}/{at_start}/corrections",
                        cmd(1, region=USA, reason="Later correction", correction={"count": 0}))
    items = page["items"][:]
    while page["next_cursor"]:
        page = s.get(HISTORY, params=filters | {"limit": 3, "cursor": page["next_cursor"]})
        assert page["watermark"] == watermark and page["items"]
        items.extend(page["items"])
    assert ids(items) == expected
    assert [e["ingest_seq"] for e in items] == sorted({e["ingest_seq"] for e in items}, reverse=True)
    assert ids(s.get(HISTORY, params=filters)["items"]) == [current, late, *expected]
    assert correction["id"] in ids(s.get(HISTORY)["items"])

    json_response, csv_response = [download(s, filters, watermark, fmt) for fmt in ("json", "csv")]
    for response, fmt in ((json_response, "json"), (csv_response, "csv")):
        assert response.headers["content-disposition"] == f'attachment; filename="ops-center-history.{fmt}"'
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-katyusha-brain-calls"] == "0"
    assert json_response.headers["content-type"] == "application/json"

    def reject_constant(value):
        pytest.fail(f"Nonfinite JSON constant: {value}")

    exported = json.loads(json_response.content, parse_constant=reject_constant)
    assert exported == {"items": items}
    typed = exported["items"][0]
    assert set(typed) == set(COLUMNS)
    assert type(typed["ingest_seq"]) is int
    assert typed["corrected_event_id"] is None and typed["latency_ms"] is None
    assert typed["evidence"] == evidence
    assert type(typed["evidence"]["count"]) is int and type(typed["evidence"]["weight"]) is float
    assert typed["evidence"]["verified"] is True and typed["evidence"]["nested"][0]["available"] is False

    assert csv_response.headers["content-type"] == "text/csv; charset=utf-8"
    content = csv_response.content
    assert content.startswith(codecs.BOM_UTF8) and content.endswith(b"\r\n")
    assert content.count(b"\n") == content.count(b"\r\n") == len(items) + 2  # Header and quoted multiline cell.
    reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig"), newline=""))
    assert tuple(reader.fieldnames) == COLUMNS
    csv_items = list(reader)
    assert ids(csv_items) == expected
    for row, event in zip(csv_items, items, strict=True):
        reason = selected[event["id"]]
        assert row["reason"] == ("'" + reason if reason in unsafe else reason)
        assert row["ingest_seq"] == str(event["ingest_seq"])
        assert row["corrected_event_id"] == row["latency_ms"] == ""
        assert json.loads(row["evidence"]) == evidence


def test_signed_bookmarks_reject_tampering_wrong_purpose_binding_and_expiry(scenario):
    s = scenario
    filters = REGIONAL | {"event_type": "OSMOSIS_ORDER_PREVIEW", "status": "VALID", "from": iso(NOW)}
    append_event(s, "first")
    append_event(s, "second")
    first = s.get(HISTORY, params=filters | {"limit": 1})
    cursor, watermark = first["next_cursor"], first["watermark"]

    def reject(cursor_, watermark_, query=filters):
        s.get(HISTORY, params=query | {"cursor": cursor_}, status=400, code="INVALID_INPUT")
        s.request("GET", EXPORT, params=query | {"format": "json", "watermark": watermark_},
                  status=400, code="INVALID_INPUT")

    def tamper(token):
        index = len(token) - 8  # Change bytes within the MAC without altering canonical base64url framing.
        return token[:index] + ("B" if token[index] == "A" else "A") + token[index + 1:]

    reject(tamper(cursor), tamper(watermark))
    reject(cursor + "=", watermark + "=")
    reject(watermark, cursor)
    reject(cursor, watermark, filters | {"status": "INVALID"})
    s.state.region = EUR
    reject(cursor, watermark, filters | {"region": EUR})
    s.state.region, s.state.account = USA, B
    reject(cursor, watermark)
    s.state.account = A
    s.state.now += timedelta(hours=24) - timedelta(microseconds=1)
    remaining = s.get(HISTORY, params=filters | {"cursor": cursor, "limit": 5})
    assert remaining["watermark"] == watermark and len(remaining["items"]) == 1
    assert download(s, filters, watermark, "csv").status_code == 200
    s.state.now += timedelta(microseconds=1)
    reject(cursor, watermark)


def test_history_links_require_verified_sources_at_recording_and_projection(scenario):
    s = scenario
    alpha = "Exact-Alpha_022"
    gateway = FakeOsmosisGateway()
    gateway.account = B
    gateway.rows[B] = {False: {}, True: {}}
    gateway.rules[B] = gateway.default_rules()
    gateway.add(alpha, 12)
    native = OsmosisService(s.sessions, gateway=gateway, clock=lambda: s.state.now)
    snap = native.capture_snapshot(B, SCOPE_KEY, include_pnl=False, include_correlations=False)
    plan = native.preview_clear_plan(B, snap["id"])
    M.SimResult.__table__.create(s.engine, checkfirst=True)
    with s.sessions.begin() as db:
        proof = M.SimResult(alpha_id=alpha, alpha_owner=B, region=USA, expression="rank(close)")
        db.add(proof)
    subjects = {"alpha_id": alpha, "osmosis_scope_key": SCOPE_KEY, "osmosis_plan_ref": plan["id"]}
    unverified_id = append_event(s, "Only the other account owns both sources", **subjects)
    unverified = s.get(f"{HISTORY}/{unverified_id}")
    assert (unverified["dossier_url"], unverified["osmosis_url"], unverified["osmosis_scope_key"]) == (
        None, None, None,
    )
    assert unverified["link_reasons"] == {
        "dossier": "ALPHA_NOT_VERIFIED_AT_RECORDING", "osmosis": "TARGET_NOT_VERIFIED_AT_RECORDING",
    }

    # Transfer fixture provenance between scopes, keeping the 023 snapshot FK valid.
    with s.engine.begin() as db:
        snapshot_a = osm_snapshot(db.connection.driver_connection, A, USA)
        db.exec_driver_sql("UPDATE sim_results SET alpha_owner=? WHERE alpha_id=?", (A, alpha))
        db.exec_driver_sql("UPDATE osmosis_plans SET account_id=?, snapshot_id=? WHERE id=?",
                           (A, snapshot_a, plan["id"]))

    verified_id = append_event(s, "Both sources now verified", **subjects)
    assert s.get(f"{HISTORY}/{unverified_id}") == unverified
    verified = s.get(f"{HISTORY}/{verified_id}")
    assert verified["alpha_id"] == alpha
    assert verified["dossier_url"] == "/results?source=all&alpha=Exact-Alpha_022"
    assert verified["osmosis_url"] == "/osmosis" and verified["osmosis_scope_key"] == SCOPE_KEY
    assert verified["link_reasons"] == {}
    unsafe_id = append_event(s, "An injected query is not an exact Alpha ID", alpha_id=f"{alpha}&source=other")
    assert s.get(f"{HISTORY}/{unsafe_id}")["link_reasons"]["dossier"] == "ALPHA_NOT_VERIFIED_AT_RECORDING"

    anchor = append_event(s, "Original event with no subjects")
    evidence = s.save("AUDIT_EVIDENCE", "verified-handoff", **subjects, source="local", as_of=iso(NOW))
    correction_path = f"{HISTORY}/{anchor}/corrections"
    correction = s.post(
        correction_path, cmd(1, region=USA, reason="Attach verified subjects", correction={}, evidence_refs=[evidence]),
    )
    assert correction["corrected_event_id"] == anchor
    assert correction["dossier_url"] == verified["dossier_url"]
    assert correction["osmosis_scope_key"] == SCOPE_KEY
    frozen = s.get(HISTORY)

    with s.engine.begin() as db:
        snapshot_eu = osm_snapshot(db.connection.driver_connection, A, EUR)
        db.exec_driver_sql("UPDATE sim_results SET region=? WHERE alpha_id=?", (EUR, alpha))
        db.exec_driver_sql("UPDATE osmosis_plans SET scope_key=?, snapshot_id=? WHERE id=?",
                           (f"{EUR}/D1", snapshot_eu, plan["id"]))
    exported = download(s, REGIONAL, frozen["watermark"], "json").json()["items"]
    assert ids(exported) == ids(frozen["items"])
    for before in (verified, correction):
        projected = s.get(f"{HISTORY}/{before['id']}")
        assert projected == (before | {
            "dossier_url": None, "osmosis_url": None, "osmosis_scope_key": None,
            "link_reasons": {"dossier": "ALPHA_UNAUTHORIZED_OR_UNVERIFIED",
                             "osmosis": "TARGET_UNAUTHORIZED_OR_UNVERIFIED"},
        })
        assert next(e for e in exported if e["id"] == before["id"]) == {
            key: value for key, value in projected.items() if key != "brain_calls"
        }
    s.post(correction_path, cmd(1, region=USA, reason="Stale link", correction={}, evidence_refs=[evidence]),
           status=404, code="NOT_FOUND")
