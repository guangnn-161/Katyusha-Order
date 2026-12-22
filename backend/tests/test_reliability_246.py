import json
import threading
import time

import pytest


def test_session_guard_pause_is_reported_and_keep_awake_is_released(monkeypatch):
    from app.core import jobs as J
    from app.brain import engine
    states = iter([{"ok": True, "remaining": 5000}] + [{"ok": False, "remaining": 0}] * 50)
    monkeypatch.setattr(engine, "session_status", lambda: next(states))
    monkeypatch.setattr(J.JobManager, "_persist", lambda *a, **k: None)
    manager = J.JobManager(); manager._ready = True
    done = threading.Event()

    def work(progress, should_cancel):
        assert J._keep_awake.active                      # the PC is kept awake while BRAIN work runs
        clock = [0.0]
        monkeypatch.setattr(J.time, "time", lambda: clock[0])
        for _ in range(4):
            clock[0] += 20                               # the guard re-checks the session every 15 s
            if should_cancel():
                break
        monkeypatch.undo()
        done.set()
        return {"completed_results": 3}

    jid = manager.submit("simulate", work)
    assert done.wait(5)
    for _ in range(50):
        if manager._jobs[jid]["status"] != "running":
            break
        time.sleep(.05)
    job = manager._jobs[jid]
    assert job["status"] == "cancelled" and job["result"]["stopped_reason"] == "session"
    assert job["result"]["completed_results"] == 3
    for _ in range(50):                                   # released in the worker's finally block
        if not J._keep_awake.active:
            break
        time.sleep(.05)
    assert not J._keep_awake.active


def test_options_sync_replaces_local_matrix_only_when_it_changed(monkeypatch, tmp_path):
    from app.brain import engine
    file = tmp_path / "wqb_options.json"
    monkeypatch.setattr(engine, "_OPTIONS_FILE", file)
    old = {"records": [{"instrument": "EQUITY", "region": "USA", "delay": 1, "universes": ["TOP3000"], "neutralizations": ["INDUSTRY"]}]}
    file.write_text(json.dumps(old))
    fresh = {"records": old["records"] + [{"instrument": "EQUITY", "region": "SAU", "delay": 1, "universes": ["TOP100"], "neutralizations": ["MARKET"]}]}

    def fake_get(refresh=False):
        if refresh:
            file.write_text(json.dumps(served[0])); engine._cache["options"] = served[0]
        return engine._cache["options"] or json.loads(file.read_text())
    served = [fresh]
    monkeypatch.setattr(engine, "get_options", fake_get)
    monkeypatch.setitem(engine._options_sync, "done", False)
    result = engine.sync_options_once()
    assert result["changed"] and result["regions"] == 2
    assert engine.sync_options_once()["cached"]                # only once per app start
    served[0] = fresh
    monkeypatch.setitem(engine._options_sync, "done", False)
    assert engine.sync_options_once()["changed"] is False      # same matrix: nothing replaced


def test_light_field_status_checks_only_requested_datasets(monkeypatch, tmp_path):
    from tests.test_catalog import isolated_catalog
    from app.catalog import service
    isolated_catalog(monkeypatch, tmp_path)
    monkeypatch.setattr(service.engine, "get_datasets", lambda **kw: [{"id": "a", "category_id": "x"}, {"id": "b", "category_id": "x"}])
    monkeypatch.setattr(service.engine, "fetch_dataset_fields", lambda dataset_id, **kw: {"rows": [{"id": f"{dataset_id}_1", "type": "MATRIX"}], "count": 1, "requests": 1, "throttled": 0})
    plan = service.ensure_context("EQUITY", "USA", 1, "TOP3000")
    service.execute(plan["run_id"], lambda **kw: None, lambda: False)
    assert service.fields_status("EQUITY", "USA", 1, "TOP3000", ["a"]) == {
        "key": "EQUITY|USA|1|TOP3000", "datasets_ready": True, "fields_ready": False, "missing_field_datasets": ["a"]}
    plan = service.ensure_context("EQUITY", "USA", 1, "TOP3000", ["a"])
    service.execute(plan["run_id"], lambda **kw: None, lambda: False)
    assert service.fields_status("EQUITY", "USA", 1, "TOP3000", ["a"])["fields_ready"]
    assert not service.fields_status("EQUITY", "USA", 1, "TOP3000", ["a", "b"])["fields_ready"]


def test_operator_panel_builds_valid_templates_from_picked_operators():
    from app.generation import service as g
    out = g.templates_from_operators(["ts_regression", "group_rank", "ts_decay_linear"], 4, False, 12, seed=3)
    assert len(out["templates"]) == 12
    check = g.check_templates([x["template"] for x in out["templates"]], 4, False, ["vec_avg"])
    assert check["ok"]
    assert all(any(op in x["template"] for op in ("ts_regression", "group_rank", "ts_decay_linear")) for x in out["templates"])
    assert out["templates"][0]["operators"] >= out["templates"][-1]["operators"]          # richest first
    multi = g.templates_from_operators(["ts_corr", "trade_when"], 4, True, 6, seed=1)
    assert multi["templates"] and all("{field2}" in x["template"] for x in multi["templates"])
    assert g.templates_from_operators(["not_an_operator"], 4, False)["templates"] == []


def test_template_plan_rotates_complex_cores_and_alternates_mechanisms(monkeypatch):
    from app.generation import service as g
    used = {}
    monkeypatch.setattr(g, "usage_snapshot", lambda region: {"operators": dict(used)})
    first = g._template_plan(8, seed=1)
    cores = [x["core"] for x in first]
    assert len(set(cores)) == 8 and not set(cores) & (set(g._SCALERS) | set(g._ARITHMETIC) | set(g._LOGICAL))
    assert [x["kind"] for x in first[:4]] == ["arithmetic", "logical", "arithmetic", "logical"]
    used.update({c: 5 for c in cores})                                 # next request rotates away from them
    assert not set(x["core"] for x in g._template_plan(8, seed=1)) & set(cores)
    assert [x["core"] for x in g._template_plan(3, seed=1, required=["ts_corr"])] == ["ts_corr"] * 3


def test_update_check_explains_missing_feed_access(monkeypatch):
    import urllib.error
    from app.update import service as u
    monkeypatch.setattr(u, "is_frozen", lambda: True)
    monkeypatch.setattr(u, "current_version", lambda: "2.3.4")
    monkeypatch.setattr(u.signing, "trust_status", lambda: {"configured": True})
    monkeypatch.setattr(u, "_finalize_pending", lambda: {})
    failures = []

    def missing(url, token):
        error = urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        failures.append(error)
        raise error
    monkeypatch.setattr(u, "_latest", missing)
    out = u.check()
    assert out["access"] is False and "cannot read the update feed" in out["error"]
    assert failures and all(response.closed for response in failures)
