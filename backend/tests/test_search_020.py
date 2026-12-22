"""Synthetic Regular evidence only. No account, session or remote requests."""

import math
import pytest
from fastapi import HTTPException
from app.evolution import service
from app.modules import evolve as api


def protocol(monkeypatch, **override):
    monkeypatch.setattr(api.engine, "valid_universes", lambda *args: ["A", "B"])
    monkeypatch.setattr(
        api.engine,
        "valid_neutralizations",
        lambda *args: ["NONE", "SECTOR", "INDUSTRY"],
    )
    values = dict(
        expressions=["rank(field_a)"],
        fields=[dict(id="field_a", type="MATRIX")],
        universes=["A", "B"],
        neutralizations=["INDUSTRY", "SECTOR"],
        decays=[2, 4],
        truncations=[0.08],
        random_seed=42,
        nan_handling="ON",
        candidate_count=16,
        max_new=22,
        robustness_budget=6,
    )
    return api._protocol(api.StudyReq(**{**values, **override}))


def measured(p, reverse=False):
    return [
        dict(
            expression=f"rank(f{i})",
            ordinal=i,
            status="done",
            alpha_id=f"a{i}",
            settings=dict(
                universe="A" if i < 4 else "B",
                decay=2 if i < 4 else 4,
                neutralization="INDUSTRY",
                truncation=0.08,
            ),
            fitness=(i if reverse else 8 - i),
        )
        for i in range(8)
    ]


def test_threshold_and_inverted_history(monkeypatch):
    p = protocol(monkeypatch)
    history = measured(p)
    invalid = [
        dict(history[0], **kw)
        for kw in [
            dict(status="error"),
            dict(fitness=None),
            dict(fitness=math.nan),
            dict(settings={}),
            dict(alpha_id=None),
            dict(status="preview"),
        ]
    ]
    draw = lambda seq: service.proposals(p, seq, 1, 5)[0]
    assert draw(history[:7] + invalid)["observations"] == 7
    assert draw(history[:7])["mode"] == "explore"
    assert draw(history)["mode"] == "exploit"
    assert draw(history)["settings"]["universe"] == "A"
    assert draw(measured(p, True))["settings"]["universe"] == "B"
    assert any(
        service.proposals(p, history, 1, seed)[0]["mode"] == "explore"
        for seed in range(30)
    )


@pytest.mark.parametrize("speed,limit", [("fast", 1), ("balanced", 2), ("deep", 16)])
def test_domain_and_rotation(monkeypatch, speed, limit):
    p = protocol(monkeypatch, speed_profile=speed)
    groups = []
    for i in range(12):
        rows = service.proposals(p, [], 16, i)
        group = [r["settings"] for r in rows]
        groups.extend(group)
        assert len({tuple(sorted(row.items())) for row in group}) <= limit
        assert all(
            row["decay"] in (2, 4) and row["truncation"] == 0.08 for row in group
        )
    assert {x["universe"] for x in groups} == {"A", "B"}
    assert sum(x["neutralization"] == "SECTOR" for x in groups) == len(groups) // 2
    p = protocol(
        monkeypatch,
        speed_profile=speed,
        universes=["B"],
        decays=[0],
        truncations=[0],
        neutralizations=["SECTOR"],
        robustness_budget=0,
    )
    assert all(
        row["settings"]
        == dict(universe="B", decay=0, truncation=0, neutralization="SECTOR")
        for row in service.proposals(p, [], 12, 3)
    )


@pytest.mark.parametrize(
    "bad",
    [
        dict(universes=[]),
        dict(universes=["A", "C"]),
        dict(decays=[]),
        dict(decays=[101]),
        dict(truncations=[-1]),
        dict(neutralizations=["NONE"]),
        dict(robustness_budget=23),
        dict(speed_profile="invalid"),
        dict(run_kind="super"),
    ],
)
def test_invalid_domains(monkeypatch, bad):
    with pytest.raises((HTTPException, ValueError)):
        protocol(monkeypatch, **bad)


def test_multifield_and_nan(monkeypatch):
    fields = [dict(id=f"field_{c}", type="MATRIX") for c in "abcd"]
    p = protocol(
        monkeypatch,
        fields=fields,
        expressions=["rank(field_a + field_b + field_c + field_d)"],
    )
    assert (
        service.validate_seeds(p)["valid"]
        and p["direction"]["max_fields_per_expression"] == 4
    )
    assert p["nan_handling"] == "ON"


def test_exact_identity_and_sparse_map(monkeypatch, record_property):
    from app.experiment_core.identity import regular_identity
    from app.evolution.maps import elite_map

    base = dict(
        owner="first",
        expression="rank(field_a)",
        grammar="v1",
        settings={"nan_handling": "ON"},
    )
    key = regular_identity(**base)
    assert key == regular_identity(**dict(base, expression=" rank( field_a ) "))
    for change in (
        dict(owner="second"),
        dict(grammar="v2"),
        dict(settings={"nan_handling": "OFF"}),
    ):
        assert key != regular_identity(**{**base, **change})
    with pytest.raises(ValueError):
        regular_identity(**dict(base, owner=""))
    rows = [
        dict(measured(None)[i], ordinal=i + 1, complexity=x, turnover=y, fitness=score)
        for i, (x, y, score) in enumerate(
            [
                (0, 0, 1),
                (9, 0.65, 1.1),
                (9, 0.65, 1.4),
                (9, 0.65, 1.4),
                (6, 0.2, None),
                (5, None, 2),
                (3, 0.5, math.inf),
            ]
        )
    ]
    out = elite_map(1, "regular_live", rows)
    assert [r["cell"] for r in out["elites"]] == [[0, 0], [6, 5]]
    assert out["elites"][-1]["trial_id"] == 3
    assert [(c["before"]["score"], c["after"]["score"]) for c in out["changes"]] == [
        (1.1, 1.4)
    ]
    full = elite_map(
        1,
        "regular_live",
        [
            dict(rows[0], complexity=x * 1.5, turnover=y / 8, ordinal=y * 8 + x)
            for y in range(8)
            for x in range(8)
        ],
    )
    assert full["occupied"] == 64
    record_property(
        "maps",
        dict(
            sparse=[r["cell"] for r in out["elites"]],
            full=full["occupied"],
            change=[out["changes"][0][k]["score"] for k in ("before", "after")],
        ),
    )
    assert all(r["cell"] == [i % 8, i // 8] for i, r in enumerate(full["elites"]))


def test_migration_twice_keeps_ownerless_history(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    file = (
        Path(__file__).resolve().parents[2]
        / "migrations/versions/020_evolution_trials.py"
    )
    spec = importlib.util.spec_from_file_location("migration", file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'old.db'}", poolclass=sa.pool.NullPool)
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE evolution_runs(id INTEGER PRIMARY KEY)"))
        conn.execute(sa.text("INSERT INTO evolution_runs VALUES (42)"))
        monkeypatch.setattr(mod, "op", Operations(MigrationContext.configure(conn)))
        mod.upgrade()
        mod.upgrade()
        assert conn.scalar(sa.text("SELECT id FROM evolution_runs")) == 42
        assert conn.scalar(sa.text("SELECT count(*) FROM search_runs")) == 0
        assert "search_trials" in sa.inspect(conn).get_table_names()


def test_regular_transport_keeps_receipt_before_get(
    tmp_path, monkeypatch, record_property
):
    from types import SimpleNamespace
    from app.memetic import identity
    from app.simulation import service as sim
    from app.evolution.study import _settings

    p = protocol(monkeypatch)
    batch = [
        dict(
            expression="rank(field_a)",
            settings=_settings(
                p,
                dict(universe="A", neutralization="INDUSTRY", decay=2, truncation=0.08),
            ),
            group_id=9,
        )
    ]
    monkeypatch.setattr(identity, "epoch", lambda _engine: 123)
    submitted = []
    from app.super import service as super_service

    def unexpected(*args, **kwargs):
        pytest.fail("Regular called SuperAlpha")

    for name in ("run_adaptive_search", "run_simulation", "vocab", "selection_preview"):
        monkeypatch.setattr(super_service, name, unexpected)

    class Session:
        def post(self, url, json, **kwargs):
            assert url.endswith("/simulations") and json["type"] == "REGULAR"
            assert json["settings"]["nanHandling"] == "ON"
            submitted.append(json)
            return SimpleNamespace(
                status_code=201,
                headers={
                    "Location": "/simulations/unit9",
                    "X-Ratelimit-Remaining": "2",
                },
            )

        def get(self, url, **kwargs):
            assert len(submitted) == 1
            payload = (
                {"alpha": "a9"}
                if url.endswith("/simulations/unit9")
                else {
                    "id": "a9",
                    "type": "REGULAR",
                    "settings": submitted[0]["settings"],
                    "regular": {"code": "rank(field_a)"},
                    "is": {"fitness": 1.3, "turnover": 0.3},
                }
            )
            return SimpleNamespace(status_code=200, headers={}, json=lambda: payload)

    adapter = sim.EvolutionTransport(
        "a", 1, tmp_path, SimpleNamespace(account="a", session_epoch=123), Session()
    )
    key = adapter.submit(batch)
    assert (
        key == "unit9" and adapter.remaining == 2 and list(tmp_path.glob("*.pending"))
    )
    assert adapter.poll(key, batch)[0]["fitness"] == 1.3
    adapter.settled(batch)
    record_property(
        "g_regular",
        dict(
            super_calls=sum(p["type"] == "SUPER" for p in submitted),
            regular_calls=len(submitted),
        ),
    )
    assert not list(tmp_path.glob("*.pending"))


# G · Katyusha SuperAlpha only. Use a disposable database and synthetic ACE transport.
@pytest.fixture
def super020(tmp_path, monkeypatch):
    import time
    import pandas as pd
    from types import SimpleNamespace
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.db import base, models as M
    from app.modules import super as api_super
    from app.super import service as ss
    from app.core.jobs import JobManager

    db = create_engine(
        f"sqlite:///{tmp_path}/super.sqlite", connect_args={"check_same_thread": False}
    )
    base.Base.metadata.create_all(db)
    local = sessionmaker(bind=db, expire_on_commit=False)
    jobs = JobManager()
    monkeypatch.setattr(jobs, "_db_ready", lambda: None)
    monkeypatch.setattr(base, "SessionLocal", local)
    monkeypatch.setattr(api_super, "jobs", jobs)
    state = SimpleNamespace(
        owner="alice",
        enabled=True,
        posts=[],
        loss="",
        stop=False,
        clock=1800,
        jobs=jobs,
        local=local,
        M=M,
        allowed=True,
    )

    def response(data, **headers):
        return SimpleNamespace(status_code=200, headers=headers, json=lambda: data)

    def post(url, json, **kwargs):
        assert url.endswith("/simulations") and json["type"] == "SUPER"
        state.posts.append(json)
        if state.loss == "unknown":
            raise TimeoutError()
        return response(
            {},
            Location=f"https://api.worldquantbrain.com/simulations/{len(state.posts)}",
        )

    def get(url, **kwargs):
        if state.loss == "poll":
            raise TimeoutError()
        if state.loss == "wait":
            state.wait.wait(8)
        if state.loss == "logout":
            state.owner = ""
        return response({"status": "COMPLETE", "alpha": "x" + url.split("/")[-1]})

    session = SimpleNamespace(post=post, get=get)

    def auth():
        if not state.owner or state.clock < 600:
            raise PermissionError
        return SimpleNamespace(account=state.owner, session_epoch=7), session

    def stats(s, aid, cfg, **opts):
        n = int(aid[1:])
        data = dict(fitness=float(n), sharpe=2.0, turnover=0.85 if n % 2 else 0.2)
        if state.loss == "empty":
            data["fitness"] = math.nan
        return dict(
            alpha_id=aid,
            simulate_data=cfg,
            is_stats=pd.DataFrame([data]),
            is_tests=None,
        )

    monkeypatch.setattr(api_super, "verified_session", auth)
    monkeypatch.setattr(api_super, "grand_root", lambda: tmp_path / "lock")
    monkeypatch.setattr(
        api_super,
        "get_settings",
        lambda: SimpleNamespace(adaptive_search_enabled=state.enabled),
    )
    monkeypatch.setattr(ss.engine, "require_session", lambda: session)
    monkeypatch.setattr(
        ss.engine,
        "session_status",
        lambda: dict(ok=bool(state.owner), remaining=state.clock),
    )
    monkeypatch.setattr(
        ss.engine,
        "operators_df",
        lambda: pd.DataFrame(
            {
                "scope": ["SELECTION", "COMBO"]
                if state.allowed
                else ["REGULAR", "REGULAR"],
                "name": ["in", "ts_ir"],
            }
        ),
    )
    monkeypatch.setattr(
        ss.engine,
        "get_options",
        lambda: dict(
            records=[
                dict(
                    instrument="EQUITY",
                    region="USA",
                    delay=1,
                    universes=["TOP3000"],
                    neutralizations=["INDUSTRY"],
                )
            ]
        ),
    )

    monkeypatch.setattr(ss.ace, "get_specified_alpha_stats", stats)
    monkeypatch.setattr(
        ss.ace, "get_simulation_result_json", lambda s, aid, **kw: {"id": aid}
    )
    app = FastAPI()
    app.include_router(api_super.router, prefix="/api/super")
    with TestClient(app) as client:
        state.post = lambda path, data={}: client.post("/api/super/" + path, json=data)
        state.get = lambda path: client.get("/api/super/" + path)
        state.req = dict(
            selections=["own", "own && turnover < 0.2"],
            own_only=True,
            combos=["1"],
            universes=["TOP3000"],
            neutralizations=["INDUSTRY"],
            budget=6,
            decays=[1, 2, 3],
            truncations=[0.08],
            random_seed=11,
        )

        def preview(**kwargs):
            return state.post("adaptive-search/preview", {**state.req, **kwargs})

        def launch(**kwargs):
            p = preview(**kwargs)
            assert p.status_code == 200, p.text
            seal = {k: p.json()[k] for k in ("digest", "preview_id")}
            start = state.post("adaptive-search", seal)
            assert start.status_code == 200, start.text
            state.seal = seal
            return start.json()

        def finish(job):
            deadline = time.monotonic() + 90
            while jobs.is_active(job["job_id"]) and time.monotonic() < deadline:
                time.sleep(0.025)
            assert not jobs.is_active(job["job_id"])
            if "optimizer_id" in job:
                return state.get("adaptive-search/" + str(job["optimizer_id"])).json()
            return state.get("jobs/" + job["job_id"]).json()

        state.preview, state.launch, state.finish = preview, launch, finish
        yield state
    db.dispose()


def test_super020_preview_identity_and_scope(super020):
    t = super020
    for invalid in [
        dict(budget=0),
        dict(budget=501),
        dict(budget=True),
        dict(budget=1.2),
        dict(decays=[-1]),
        dict(truncations=[1.2]),
        dict(max_turnover=-1),
        dict(test_period="wrong"),
        dict(selection_limit=0),
        dict(selection_handling="x"),
        dict(selections=["own", "unknown_op(own)"]),
        dict(combos=["invalid(alpha)"]),
        dict(universes=[]),
    ]:
        assert t.preview(**invalid).status_code == 422
    t.allowed = False
    assert t.preview().status_code == 403
    t.allowed = True
    t.enabled = False
    p = t.preview(
        budget=1, decays=[1, 1], selections=["turnover < 0.2 || favorite"]
    ).json()
    assert (p["combinations"], p["duplicates"], p["new_cap"], p["enabled"]) == (
        1,
        1,
        1,
        False,
    )
    assert p["protocol"]["selections"] == ["own && (turnover < 0.2 || favorite)"]
    seal = dict(preview_id=p["preview_id"], digest=p["digest"])
    assert t.post("adaptive-search", seal).status_code == 403
    t.enabled = True
    assert t.post("adaptive-search", dict(seal, digest="0" * 64)).status_code == 409
    assert t.post("adaptive-search", dict(seal, budget=500)).status_code == 422
    t.owner = "bob"
    assert t.post("adaptive-search", seal).status_code in (404, 409)
    assert not t.posts


def test_super020_matrix(super020, record_property):
    t = super020
    warm = t.launch(budget=2, decays=[1])
    assert t.finish(warm)["fresh_calls"] == 2
    for changes in [
        dict(selection_limit=500),
        dict(selection_handling="NON_ZERO"),
        dict(combos=["2"]),
        dict(test_period="P1Y"),
        dict(truncations=[0.05]),
    ]:
        assert t.preview(**changes).json()["reusable"] == 0
    t.owner = "bob"
    assert t.preview().json()["reusable"] == 0
    assert t.get("adaptive-search/" + str(warm["optimizer_id"])).status_code == 404
    assert t.get("jobs/" + warm["job_id"]).status_code == 404
    t.owner = "alice"
    assert t.preview().json()["reusable"] == 2
    job = t.launch()
    assert t.post("adaptive-search", t.seal).json() == job
    report = t.finish(job)
    assert len(t.posts) == 6
    counts = {k: report[k] for k in ("evaluated", "fresh_calls", "cache_hits")}
    assert counts == dict(evaluated=6, fresh_calls=4, cache_hits=2)
    assert report["status"] == "done"
    assert report["map"]["map_kind"] == "super_adaptive"
    rows = report["history"]
    assert [r["observations"] for r in rows] == list(range(6))
    assert len({r["fingerprint"] for r in rows}) == 6
    for row in rows:
        assert row["search_score"] == pytest.approx(
            row["fitness"] - max(0, row["turnover"] - 0.70)
        )
    ranked = sorted(rows, key=lambda r: (-r["passed"], -r["fitness"]))
    assert [r["rank"] for r in ranked] == list(range(1, 7))
    cells = report["map"]["elites"]
    assert {tuple(c["cell"]) for c in cells} == {(1, 0), (2, 0)}
    for elite in cells:
        same = [r for r in rows if r["selection"] == elite["details"]["selection"]]
        assert elite["score"] == max(r["search_score"] for r in same)
    assert report["map"]["changes"]
    assert not t.jobs.get(job["job_id"]) and not t.jobs.cancel(job["job_id"])
    with t.local() as db:
        assert db.query(t.M.SimResult).count() == db.query(t.M.Trial).count() == 0
        assert {r.phase for r in db.query(t.M.SearchTrial)} == {"super-adaptive"}
        memetic_rows = sum(
            db.query(table).count() for table in (t.M.MemeticPreview, t.M.MemeticDraft)
        )
        assert memetic_rows == 0
    record_property(
        "g_counts",
        dict(
            **counts, occupied=len(cells), ranked=len(ranked), memetic_rows=memetic_rows
        ),
    )
    small = t.finish(t.launch(budget=500, decays=[1]))
    assert (small["reason"], small["cache_hits"], len(t.posts)) == ("exhausted", 2, 6)


@pytest.mark.parametrize("loss", ["unknown", "poll", "empty", "logout"])
def test_super020_failure(super020, loss):
    t = super020
    t.loss = loss
    job = t.launch()
    if loss == "logout":
        t.finish(job)
        t.owner = "alice"
    report = t.finish(job)
    assert report["status"] in {"blocked", "cancelled", "done"}
    if loss == "logout":
        assert len(t.posts) == 1
        return
    assert not report["map"]["elites"] and report["observations"] == 0
    assert all(
        r["search_score"] is None and r["rank"] is None for r in report["history"]
    )
    assert t.preview().json()["reusable"] == 0
    if loss == "empty":
        assert report["fresh_calls"] == 6 and report["missing"] == 6
        return
    assert report["fresh_calls"] == int(loss == "poll") and report["pending"] == 1
    assert t.finish(t.launch())["status"] == "blocked"
    assert len(t.posts) == 1


def test_super020_stop_and_simulate(super020, record_property):
    from threading import Event
    import time

    t = super020
    sim = t.post(
        "simulate",
        dict(
            selections=["own"],
            combos=["1"],
            universes=["TOP3000"],
            neutralizations=["INDUSTRY"],
        ),
    ).json()
    completed = t.finish(sim)
    assert completed["kind"] == "super" and completed["result"]["simulated"] == 1
    t.loss = "wait"
    t.wait = Event()
    job = t.launch()
    url = "jobs/" + job["job_id"]
    try:
        for _ in range(160):
            if len(t.posts) > 1:
                break
            time.sleep(0.02)
        assert len(t.posts) == 2 and job["job_id"] != sim["job_id"]
        assert t.get(url).json()["optimizer_id"] == job["optimizer_id"]
        assert (
            t.get("adaptive-search/" + str(job["optimizer_id"])).json()["fresh_calls"]
            == 1
        )
        stop = url + "/cancel"
        assert t.post(stop).status_code in (409, 422)
        assert t.post(stop + "?optimizer_id=999").status_code in (404, 409)
        t.owner = "bob"
        assert (
            t.post(stop + "?optimizer_id=" + str(job["optimizer_id"])).status_code
            == 404
        )
        assert t.get("jobs/" + sim["job_id"]).status_code == 404
        t.owner = "alice"
        assert t.post(stop + "?optimizer_id=" + str(job["optimizer_id"])).json()[
            "cancelled"
        ]
    finally:
        t.wait.set()
    result = t.finish(job)
    assert (
        len(t.posts) == 2
        and result["status"] == "cancelled"
        and result["fresh_calls"] == 1
    )
    record_property(
        "g_stop",
        dict(
            normal_simulations=1,
            issued_before_stop=1,
            issued_after_stop=len(t.posts) - 2,
        ),
    )


def test_super020_history_500(super020, record_property):
    t = super020
    job = t.launch(
        decays=list(range(25)), truncations=[i / 100 for i in range(1, 11)], budget=500
    )
    report = t.finish(job)
    assert report["evaluated"] == len(t.posts) == report["observations"] == 500
    t.jobs._jobs.clear()
    history = []
    for page in range(1, 12):
        data = t.get(
            f"adaptive-search/{job['optimizer_id']}?size=47&page={page}"
        ).json()
        assert data["total"] == 500 and 0 < len(data["history"]) <= 47
        history.extend(data["history"])
    assert [r["ordinal"] for r in history] == list(range(1, 501))
    assert len({r["fingerprint"] for r in history}) == 500
    assert sorted(r["rank"] for r in history) == list(range(1, 501))
    record_property(
        "g_history",
        dict(
            pages=11,
            read=len(history),
            first=history[0]["ordinal"],
            last=history[-1]["ordinal"],
        ),
    )


def test_super020_native_post_has_no_automatic_replay(monkeypatch):
    import requests
    from app.super import service as ss
    from requests.adapters import HTTPAdapter

    calls = []
    with requests.Session() as live:
        live.mount("https://", HTTPAdapter(max_retries=6))

        def inspect(conn, request, **kwargs):
            calls.append(request.method)
            assert conn is not live and not kwargs["allow_redirects"]
            assert conn.get_adapter(request.url).max_retries.total == 0
            raise TimeoutError

        monkeypatch.setattr(requests.Session, "send", inspect)
        with pytest.raises(TimeoutError):
            ss._post_once(live, dict(type="SUPER"))
        assert calls == ["POST"] and live.get_adapter("https://").max_retries.total == 6


def test_super020_lease_session_and_late_evidence(super020, monkeypatch):
    from app.core import jobs as core
    from app.modules import session as session_api
    from app.memetic import runtime
    from threading import Event
    import time

    t = super020
    t.loss = "wait"
    t.wait = Event()
    start = t.launch()
    try:
        for _ in range(200):
            if t.posts:
                break
            time.sleep(0.02)
        assert len(t.posts) == 1
        assert t.preview().json()["pending"] == 1
        monkeypatch.setattr(core, "jobs", t.jobs)
        monkeypatch.setattr(runtime, "expire_regular", lambda: None)
        monkeypatch.setattr(
            session_api.engine,
            "ui_session_status",
            lambda: dict(ok=True, remaining=500),
        )
        monkeypatch.setattr(session_api.engine, "cached_user_profile", lambda: {})
        state = session_api.status()
        assert state["cancelled_jobs"] == [start["job_id"]]
    finally:
        t.wait.set()
    report = t.finish(start)
    assert report["status"] == "cancelled" and len(t.posts) == 1
    assert report["observations"] == report["fresh_calls"] == 1
    assert t.preview().json()["reusable"] == 1


def test_super020_map_axes_and_ties():
    from app.super.service import adaptive_map

    data = dict(
        selection="own && favorite",
        combo="ts_ir(generate_stats(alpha).returns, 500)",
        settings={},
        fitness=2.0,
        turnover=0.8,
        alpha_id="fake",
        method="tpe",
        created_at=0,
        source="brain",
        search_score=1.9,
        trial_id=1,
    )
    full = adaptive_map(
        8,
        [
            data,
            dict(data, trial_id=2),
            dict(data, trial_id=3, search_score=math.nan),
            dict(
                data,
                trial_id=4,
                selection="own && " * 8 + "favorite",
                combo="a(" * 9 + "1" + ")" * 9,
            ),
        ],
    )
    assert [(e["cell"], e["trial_id"]) for e in full["elites"]] == [
        ([2, 2], 1),
        ([7, 7], 4),
    ]
    assert not full["changes"]


def test_super020_canonical_cache_and_approved_cap(super020):
    t = super020
    t.finish(t.launch(budget=1, decays=[1], selections=["own && turnover < 0.2"]))
    estimate = t.preview(
        decays=[1], selections=["own && turnover<0.2", "own && turnover < 0.2"]
    ).json()
    assert (estimate["duplicates"], estimate["reusable"], estimate["new_cap"]) == (
        1,
        1,
        0,
    )
    with t.local.begin() as db:
        db.query(t.M.SearchTrial).one().receipt = ""
    seal = {k: estimate[k] for k in ("digest", "preview_id")}
    run = t.post("adaptive-search", seal).json()
    assert t.finish(run)["reason"] == "estimate_changed" and len(t.posts) == 1
