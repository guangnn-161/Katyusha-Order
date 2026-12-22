import csv
import io
import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.analytics import alpha_library as archive
from app.db import models as M
from app.memetic.launch import Conflict
from app.modules.memetic import router

OWNER = "fixture-a"
OTHER = "fixture-b"
MARKET = dict(region="KOR", delay=1, universe="TOP600", neutralization="INDUSTRY")
EXPR = "  -rank(close)"


def memetic(aid, method):
    return dict(alpha_id=aid, method=method, measurements={"sharpe": 1.2, "fitness": 0.8},
                checks={"PROD_CORRELATION": {"result": "PASS", "value": 0.23}},
                settings=MARKET, expression=EXPR, at="2026-12-13T01:02:03+07:00",
                status="pass", submitted=False, run_id="fixture-mem",
                phase="terms", reused=False, sources=["fixture_ds"], key="fixture-key")


def search(owner, rid, kind, aid):
    run = M.SearchRun(run_id=rid, owner=owner, kind=kind, preview_id=f"p{rid}", digest="fixture",
                      protocol_json="{}", seed=42, budget=1)
    data = dict(alpha_id=aid, settings=MARKET, fitness=0.9, created_at=1797100000)
    if kind == "super-adaptive":
        data.update(selection="own", combo="1")
    else:
        data["expression"] = EXPR
    row = M.SearchTrial(owner=owner, run_id=rid, ordinal=1, fingerprint=aid, generation=1, phase="pilot",
                        group_id=1, status="done", source="brain", data_json=json.dumps(data))
    return run, row


def native(aid, owner, source):
    settings = {"decay": 4, "selection": "own", "combo": "1"} if source == "super" else {"decay": 22}
    gate = {"native_000": "WARNING", "native_001": "FAIL"}.get(aid)
    evidence = {"submission_tests": [{"name": "LOW_FITNESS", "result": gate, "value": 0}]} if gate else {}
    return M.SimResult(alpha_id=aid, alpha_owner=owner, alpha_source=source, expression=EXPR,
                       fitness=1.0, passed_gate=True, configuration_json=json.dumps(settings),
                       evidence_json=json.dumps(evidence), **MARKET)


def test_shared_export_respects_account_origin_and_full_filter(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    sessions = sessionmaker(engine)
    for model in (M.SimResult, M.SearchRun, M.SearchTrial):
        model.__table__.create(engine)
    monkeypatch.setattr(archive, "SessionLocal", sessions)
    try:
        with sessions.begin() as db:
            db.add_all([
                *[native(f"native_{i:03d}", OWNER, "simulation") for i in range(117)],
                native("native_super", OWNER, "super"),
                native("missing_owner", "", "simulation"),
                native("native_foreign", OTHER, "autopilot"),
                *search(OWNER, 1, "evolution", "shared"),
                *search(OWNER, 2, "super-adaptive", "adaptive"),
                *search(OTHER, 3, "evolution", "search_foreign"),
            ])
        app = FastAPI()
        app.include_router(router, prefix="/api/memetic")
        app.state.memetic_runtime = SimpleNamespace(scope=SimpleNamespace(account=OWNER), verify=lambda: None,
            alpha_history=lambda: [memetic("shared", "legacy"), memetic("new-order", "neworder")])
        with TestClient(app, base_url="http://127.0.0.1") as web:
            path = "/api/memetic/library"
            filters = {"region": "kor", "universe": "TOP600", "delay": "1", "limit": 1}
            first = web.get(path, params=filters)
            assert first.status_code == 200 and first.headers["cache-control"] == "no-store", first.text
            assert (first.json()["total"], first.json()["next_offset"], len(first.json()["items"])) == (121, 1, 1)
            exported = web.get(path, params={**filters, "format": "json", "offset": 120})
            report = exported.json()
            assert report["total"] == len(report["items"]) == 121
            by_id = {r["alpha_id"]: r for r in report["items"]}
            assert len(by_id) == 121
            assert not {"missing_owner", "native_foreign", "search_foreign"}.intersection(by_id)
            entry = by_id["shared"]
            assert entry["sources"] == ["evolution", "memetic_legacy"]
            assert {r["status"] for r in entry["records"]} == {"done", "pass"}
            assert entry["prod_corr"] == 0.23 and entry["expression"] == EXPR and entry["self_corr"] is None
            assert entry["alpha_url"].endswith("/alpha/shared")
            assert by_id["adaptive"]["selection"] == by_id["native_super"]["selection"] == "own"
            assert by_id["native_000"]["check_status"] == "warning"
            assert by_id["native_001"]["check_status"] == "fail"
            assert by_id["native_000"]["records"][0]["checks"][0]["value"] == 0
            sup = web.get(path, params={"kind": "SUPER", "format": "json"}).json()
            assert {r["alpha_id"] for r in sup["items"]} == {"adaptive", "native_super"}
            csv_file = web.get(path, params={**filters, "format": "csv"})
            assert "attachment" in csv_file.headers["content-disposition"]
            csv_rows = list(csv.DictReader(io.StringIO(csv_file.content.decode("utf-8-sig"))))
            assert len(csv_rows) == 121
            assert next(r for r in csv_rows if r["alpha_id"] == "shared")["expression"] == "'" + EXPR
            assert web.get(path, params={"delay": 2}).status_code == 422
            assert web.get(path, params={"date_from": "2026-12-14", "date_to": "2026-12-13"}).status_code == 422
            assert web.get(path, params={"account": OTHER}).status_code == 422
            narrowed = {**filters, "source": "memetic_legacy", "status": "pass"}
            page = web.get(path, params=narrowed).json()
            exported = web.get(path, params={**narrowed, "format": "json", "offset": 120},
                               headers={"X-ACE-Library-Account": OWNER})
            assert exported.status_code == 200
            assert page["items"] == exported.json()["items"]
            assert [row["alpha_id"] for row in page["items"]] == ["shared"]
            assert page["items"][0]["check_status"] == "pass"
            assert web.get(path, params={**narrowed, "status": "unknown"}).status_code == 422

            app.state.memetic_runtime = SimpleNamespace(scope=SimpleNamespace(account=OTHER), verify=lambda: None,
                alpha_history=lambda: [])
            second = web.get(path, params={"format": "json"}).json()
            assert {r["alpha_id"] for r in second["items"]} == {"native_foreign", "search_foreign"}
            assert web.get(path, params={"format": "csv"}, headers={"X-ACE-Library-Account": OWNER}).status_code == 403

            def expired():
                raise Conflict("session_required")

            app.state.memetic_runtime.verify = expired
            denied = web.get(path, params={"format": "json"})
            assert denied.status_code == 401 and "content-disposition" not in denied.headers
    finally:
        engine.dispose()


def test_library_check_filters_keep_native_gates_and_zero_distinct():
    required = {name: {"result": "PASS"} for name in archive.dossier._REGULAR_NON_CORRELATION_CHECKS}
    required["LOW_FITNESS"] = {"result": "WARNING"}
    corr = {"SELF_CORRELATION": {"result": "PASS", "value": 0},
            "PROD_CORRELATION": {"result": "PENDING"}}
    cases = [
        ("awaiting", "done", {**required, **corr}, "corr_only"),
        ("warning", "pass", {"LOW_FITNESS": {"result": "WARNING"}}, "warning"),
        ("failed", "pass", {"LOW_SHARPE": {"result": "FAIL"}}, "fail"),
        ("verified", "pass", {}, "pass"),
        ("pending", "done", corr, "pending"),
        ("unknown", "metric_pass", {}, "unverified"),
        ("partial", "done", {
            "LOW_FITNESS": {"result": "PASS"},
            "SELF_CORRELATION": {"result": "PASS", "value": 0},
            "PROD_CORRELATION": {"result": "PASS", "value": 0},
        }, "unverified"),
    ]
    rows = list(archive.combine(archive.observation(
        aid, "simulation", "REGULAR", settings=MARKET, metrics={"self_corr": 0},
        checks=checks, status=status,
    ) for aid, status, checks, _ in cases))
    for aid, _, _, status in cases:
        match = list(archive.filtered(rows, status=status))
        assert {row["alpha_id"] for row in match} == {item[0] for item in cases if item[3] == status}
        assert next(row["check_status"] for row in match if row["alpha_id"] == aid) == status
    assert rows[0]["self_corr"] == 0 and rows[0]["prod_corr"] is None
