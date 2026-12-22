"""Feature 020. Read-only reference produced by the pre-integration Grand Order worker."""
import json
from dataclasses import asdict, replace

import pytest

from fixtures_020 import ACCOUNT, OTHER, REFERENCE, SOURCES, FakeBrain, available, offline, replay, seed_store, settings
from wqtool import notebook_app, run_service, worker


@pytest.mark.parametrize("mode", ["legacy", "neworder"])
@pytest.mark.parametrize("repeat", [1, 2])
def test_unmodified_grand_order_round(tmp_path, mode, repeat):
    expected = json.loads(REFERENCE.read_text(encoding="utf-8"))[mode]
    current = replay(tmp_path, mode)
    # Empty field selection is backward-compatible with whole-dataset settings.
    if current["settings"].get("field_scope") == []:
        del current["settings"]["field_scope"]
    assert current == expected
    report = current["summary"]
    assert (report["probes"], report["candidates"], report["groups"]) == (100, 20, [10] * 12)
    assert len({(p["expr"], p["decay"]) for p in report["shortlist"]}) == 20
    assert all(("fixture_b_" in p["expr"]) == (mode == "neworder") for p in report["shortlist"])



def _new_run(root, clock, config, *, owner=ACCOUNT, run_kind="regular", bridge=None):
    state = run_service.RunStore(root, clock=clock)
    kwargs = {}
    if bridge:
        manifest = json.dumps({"settings": asdict(config), "datasets": available()}, sort_keys=True)
        kwargs["katyusha_binding"] = dict(owner=owner, preview_id="test", config_digest=run_service.fingerprint(manifest))
    run_id = state.enqueue(owner, asdict(config), available(), run_kind=run_kind, **kwargs)
    if bridge:
        bridge.katyusha_regular, bridge.run_id = True, run_id
    state.status(run_id, "RUNNING")
    return state, state.get(run_id)


def test_owner_lock_and_foreign_checkpoint_stop_before_post(tmp_path):
    from wqtool.simulation_queue import SimulationPaused
    config, client = settings("legacy"), FakeBrain()
    with offline(tmp_path) as clock:
        seed_store(tmp_path, config, client, pending=True)
        state, row = _new_run(tmp_path, clock, config)
        with run_service.account_lock(tmp_path, ACCOUNT), run_service.account_lock(tmp_path, OTHER):
            with pytest.raises(SimulationPaused) as exc:
                run_service.worker_step(state, row, client, sleep=clock.sleep)
            assert exc.value.reason == "ACCOUNT_BUSY"
        with pytest.raises(SimulationPaused, match="checkpoint"):
            run_service.worker_step(state, row, client, sleep=clock.sleep)
        assert not client.posts


def test_snapshot_is_readonly_and_regular_owner_only(tmp_path):
    import sqlite3
    from contextlib import closing
    with offline(tmp_path) as clock:
        file = tmp_path / "telegram_runs.sqlite"
        assert run_service.katyusha_snapshot(tmp_path, ACCOUNT) is None
        assert not file.exists()
        state, row = _new_run(tmp_path, clock, settings("legacy"))
        state.enqueue(OTHER, {"planned_cycles": 1, "budget_total": 10}, [], run_kind="superalpha")
        with closing(sqlite3.connect(file)) as db:
            db.execute("UPDATE runs SET account='' WHERE account=?", (OTHER,))
            db.commit()
        before = file.read_bytes()
        assert run_service.katyusha_snapshot(tmp_path, ACCOUNT)["run_id"] == row["id"]
        assert run_service.katyusha_snapshot(tmp_path, OTHER, row["id"]) is None
        assert run_service.katyusha_snapshot(tmp_path, "") is None
        assert before == file.read_bytes()


def test_no_super_or_other_owner_at_worker_boundary(tmp_path):
    with offline(tmp_path) as clock:
        client = FakeBrain()
        state, row = _new_run(tmp_path, clock, settings("legacy"), owner=OTHER)
        super_id = state.enqueue(ACCOUNT, {"planned_cycles": 1}, [], run_kind="superalpha")
        assert run_service.katyusha_snapshot(tmp_path, ACCOUNT, super_id) is None
        with pytest.raises(RuntimeError, match="mismatch"):
            run_service.worker_step(state, row, client, sleep=clock.sleep)
        with pytest.raises(PermissionError, match="Unauthorized"):
            run_service.worker_step(state, state.get(super_id), client, sleep=clock.sleep)
        assert not client.posts


@pytest.mark.parametrize("shared", [753, 754])
def test_mixed_alignment_and_source_cap(shared):
    from collections import Counter
    series = {str(i): i for i in range(shared)}
    pools = [[(f"{ds}{i}", {"alpha_id": f"{ds}{i}", "field": f"{ds}{i}", "dataset": ds}, series)
              for i in range(54)] for ds in SOURCES]
    plan = worker.Worker._aligned_plan(pools)
    if shared < 754:
        assert plan is None
    else:
        assert len(plan["dates"]) == 754
        assert Counter(row["dataset"] for row in plan["terms"].values()) == dict.fromkeys(SOURCES, 50)


def _instance(config, client):
    return notebook_app.make_worker(client, config, available(), operator_names=client.regular_operators())


def test_scope_is_canonical_and_legacy_identity_survives():
    cfg = settings("legacy")
    raw = asdict(cfg)
    raw.pop("field_scope", None)
    legacy = notebook_app.Settings.from_saved(raw)
    assert legacy.field_scope == ()
    assert notebook_app.worker_profile(ACCOUNT, legacy, available())[0] == "USA_950c2ea62019f69c"
    pair_a, pair_b = ("fixture_a", "fixture_a_001"), ("fixture_b", "fixture_b_002")
    scoped = replace(cfg, field_scope=[list(pair_b), list(pair_a), list(pair_b)])
    assert scoped.field_scope == (pair_a, pair_b)
    assert notebook_app.worker_profile(ACCOUNT, scoped, available())[0] != "USA_950c2ea62019f69c"
    for invalid in [[("not_a_dataset", "x")], [("fixture_a", "ts_mean(field, 6)")], [None], ["fo"]]:
        with pytest.raises(ValueError):
            replace(cfg, field_scope=invalid).validate()


@pytest.mark.parametrize("template", ["legacy", "numeric_v1", "dune"])
def test_empty_store_only_selected_vector_in_probe(tmp_path, template):
    config = replace(settings("legacy"), template_set=template, seeds=6, windows=(5, 22),
                     field_scope=[["fixture_a", "fixture_a_007"]])
    client = FakeBrain()
    with offline(tmp_path):
        profile = seed_store(tmp_path, config, client, empty=True)
        assert not list(profile.iterdir())
        instance = _instance(config, client)
        instance._write("fields_fixture_a.json", client.fields("fixture_a", "USA", "TOP3000", 1))
        fields = instance._fields("fixture_a")
        assert [f["id"] for f in fields] == ["fixture_a_007"]
        terms = (instance._numeric_term_plan(fields, {}, 6)[0] if instance.numeric_templates
                 else instance._new_terms(fields, {}, 6))
        assert terms and all("vec_avg(fixture_a_007)" in body for body, _, _ in terms)
        assert not instance._fields("fixture_b")
        assert not client.posts


@pytest.mark.parametrize("template", ["numeric_v1", "dune"])
def test_scoped_vector_cold_start_and_explicit_one_source_fallback(tmp_path, template):
    scope = [("fixture_a", f"fixture_a_{i:03d}") for i in range(7, 128, 8)]
    scope.append(("fixture_b", "fixture_b_007"))
    config = replace(settings("neworder"), template_set=template, seeds=20, windows=(5, 22),
                     field_scope=scope, search_seeds=1, search_budget_per_seed=1000)
    client = FakeBrain()
    with offline(tmp_path) as clock:
        profile = seed_store(tmp_path, config, client, empty=True)
        state, row = _new_run(tmp_path, clock, config, bridge=client)
        run_service.worker_step(state, row, client, sleep=clock.sleep)
        assert state.get(row["id"])["status"] == "COMPLETED"
        pending = json.loads((profile / "round_pending.json").read_text())
        assert pending["search_stats"]["evals"] == 1000
        assert pending["search_context"]["search_mode"] == "fallback"
        assert pending["search_context"]["fallback_reason"]
        assert pending["candidates"] and len(pending["terms"]) == 20
        allowed = {field for ds, field in scope if ds == SOURCES[0]}
        for group in client.posts:
            for payload in group:
                expr = payload["regular"]
                assert "vec_avg(" in expr
                assert set(worker.TERM_INPUT.findall(expr)) - worker.TERM_KEYWORDS <= allowed


def test_missing_scope_and_injected_checkpoint_blocked(tmp_path):
    config, client = settings("legacy"), FakeBrain()
    with offline(tmp_path) as clock:
        cfg = replace(config, field_scope=[["fixture_a", "missing"]])
        instance = _instance(cfg, client)
        with pytest.raises(ValueError, match="field"):
            instance._fields("fixture_a", refresh=True)
        scoped = replace(config, field_scope=[["fixture_a", "fixture_a_000"]])
        profile = seed_store(tmp_path, scoped, client, pending=True)
        state, row = _new_run(tmp_path, clock, scoped)
        path = profile / "round_pending.json"
        checkpoint = json.loads(path.read_text())
        checkpoint.update(id=state.round_id(row["id"], 1, "fixture_a"), field_scope=scoped.field_scope,
                          terms=[["rank(fixture_b_001)", "fixture_a_000", 22]],
                          fields={"fixture_a_000": {"type": "MATRIX"}})
        path.write_text(json.dumps(checkpoint))
        with pytest.raises(ValueError, match="field"):
            run_service.worker_step(state, row, client, sleep=clock.sleep)
        assert not client.posts


def test_legacy_and_mixed_pool_exclude_stale_and_ownerless_scoped_cache(tmp_path):
    with offline(tmp_path):
        config, client = settings("neworder"), FakeBrain()
        cfg = replace(config, field_scope=[("fixture_b", f"fixture_b_{i:03d}") for i in range(10)])
        seed_store(tmp_path, cfg, client)
        instance = _instance(cfg, client)
        pool = instance._read("terms_fixture_b.json", {})
        first, second, third = list(pool)[:3]
        del pool[first]["account_key"]
        pool[second]["account_key"] = "foreign"
        pool[third.replace("fixture_b_002", "fixture_b_100")] = pool.pop(third)
        instance._write("terms_fixture_b.json", pool)
        expected = {f"fixture_b_{i:03d}" for i in range(3, 10)}
        assert {row["field"] for _, row, _ in instance._mixed_source("fixture_b", set())} == expected
        assert {term.field for term in instance._single_pool("fixture_b")[0]} == expected


def test_no_eligible_parent_has_no_extra_budget_use(tmp_path):
    with offline(tmp_path):
        instance = _instance(settings("legacy"), FakeBrain())
        assert instance._pruning_plan([], [], []) == []
        plan = instance._mutation_plan([], [], [], SOURCES[0], {})
        assert not plan["attempts"] and plan["reason"]


@pytest.mark.parametrize("deny_children", [False, True])
def test_seven_candidates_pruning_and_mutation_are_separate(tmp_path, monkeypatch, deny_children):
    from wqtool import memetic
    from wqtool.simulation_queue import PRUNING
    # Pin only the search output here to guarantee a 4-term parent. The reference tests run the real optimizer.
    scope = [(ds, f"{ds}_{i:03d}") for ds in SOURCES for i in range(12)]
    config = replace(settings("legacy"), seeds=10, mutations_enabled=True, mutation_probability=1.0,
                     pruning_enabled=True, field_scope=scope)
    client = FakeBrain()
    original = client.check

    def checks(aid):
        rows = original(aid)
        for check in rows:
            if check["name"] == "PROD_CORRELATION" and aid.startswith("sim-2-"):
                check.update(result="ERROR" if deny_children else "PASS",
                             value=[.42, .32, .21, .34][int(aid[-1])])
        return rows

    def seven(instance, ds, terms, book, simmed):
        return [memetic.Rec(memetic.Ens(tuple((term.key, 1) for term in terms[i:i+4]), 2), 3, None)
                for i in range(7)], {}

    client.check = checks
    monkeypatch.setattr(worker.Worker, "_search", seven)
    with offline(tmp_path) as clock:
        profile = seed_store(tmp_path, config, client, empty=True)
        state, row = _new_run(tmp_path, clock, config, bridge=client)
        run_service.worker_step(state, row, client, sleep=clock.sleep)
        assert state.get(row["id"])["status"] == "COMPLETED"
        assert [len(group) for group in client.posts] == [10, 7, 4, 10]
        allowed = {field for ds, field in scope}
        for group in client.posts:
            for payload in group:
                assert set(worker.TERM_INPUT.findall(payload["regular"])) - worker.TERM_KEYWORDS <= allowed
        rows = [json.loads(line) for line in (profile / "sims.jsonl").read_text().splitlines()]
        children = [r for r in rows if r.get("role") == PRUNING]
        assert len(children) == 4 and all(len(r["terms"]) == 3 for r in children)
        assert {r["parent_alpha_id"] for r in children} == {"sim-1-0"}
        edits = [r["edit"] for r in rows if r.get("role") == "mutation"]
        assert len(edits) == 10 and all(edit["kind"] in {"data", "operator"} for edit in edits)
        assert any(edit["kind"] == "data" for edit in edits)
        report = json.loads((profile / "rounds.jsonl").read_text())["pruning"]
        assert report["selected_alpha_id"] == ("sim-1-0" if deny_children else "sim-2-2")



@pytest.mark.parametrize("fault", ["owner", "type", "language", "formula", "settings", "valid"])
def test_reuse_requires_complete_regular_identity(tmp_path, fault):
    from wqtool.simulation_queue import SimulationQueue, SimulationPaused, digest
    with offline(tmp_path) as clock:
        client = FakeBrain()
        client.katyusha_regular = True
        payload = client.simulation_payload("rank(fixture_a_000)", "USA", "TOP3000", 1, "INDUSTRY")
        q = SimulationQueue(tmp_path, client, "synthetic", clock=clock, sleep=clock.sleep, reuse=True)
        try:
            key = digest(payload)
            alpha = q.execute("prior:terms", [payload], 1)[0]
            if fault == "owner":
                alpha["author"] = OTHER
            if fault == "type":
                alpha["type"] = "SUPER"
            if fault == "formula":
                alpha["regular"]["code"] = "rank(fixture_b_001)"
            if fault == "language":
                alpha["settings"]["language"] = "INVALID"
            if fault == "settings":
                alpha["settings"]["decay"] = 17
            with q.db:
                q.db.execute("UPDATE children SET result=? WHERE fingerprint=?", (json.dumps(alpha),key))
            if fault == "valid":
                assert q.plan("next:terms", [payload], 1) == {key: alpha}
                with q.db:
                    q.db.execute("UPDATE phases SET reused=? WHERE phase='next:terms'",
                                 (json.dumps({key: dict(alpha, author=OTHER)}),))
                with pytest.raises(SimulationPaused):
                    q.plan("next:terms", [payload], 1)
            else:
                with pytest.raises(SimulationPaused):
                    q.plan("next:terms", [payload], 1)
            assert len(client.posts) == 1
        finally:
            q.close()
