"""Offline acceptance F and G for the two native Katyusha searches."""

import os
import time


def verify_f(lab, k, include_g=False):
    import pytest

    start = time.monotonic()
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    path = k / "backend/tests"
    evidence = {
        "phase": "p2",
        "milestone": "m7" if include_g else "m6",
        "offline": True,
        "cases": [],
        "resume": [],
    }

    class Tracker:
        def pytest_runtest_logreport(self, report):
            if report.skipped or hasattr(report, "wasxfail"):
                evidence.setdefault("skipped", []).append(report.nodeid)
            if report.when == "call" and report.passed:
                evidence["cases"].append(report.nodeid.split("::")[-1])
                for name, item in report.user_properties:
                    if name == "resume":
                        evidence["resume"].append(item)
                    if include_g and name.startswith("g_"):
                        evidence.setdefault("G", {})[name[2:]] = item
                    if name == "maps":
                        evidence["maps"] = item

    result = pytest.main(
        [
            "-p",
            "no:cacheprovider",
            "-q",
            "--tb=short",
            *([] if include_g else ["-k", "not super020"]),
            "--basetemp",
            str(lab / "tests"),
            *[
                str(path / name)
                for name in (
                    "test_search_020.py",
                    "test_evolution.py",
                    "test_new_intelligence.py",
                    *(["test_session_login_responsiveness.py"] if include_g else []),
                )
            ],
        ],
        plugins=[Tracker()],
    )
    assert result == 0 and not evidence.get("skipped")
    assert {x["cut"] for x in evidence["resume"]} == {
        "sent_pilot",
        "generation",
        "sent_robustness",
        "receipt",
    }
    assert all(x["expected"] == x["actual"] for x in evidence["resume"])
    assert evidence["maps"] == dict(sparse=[[0, 0], [6, 5]], full=64, change=[1.1, 1.4])
    if include_g:
        g = evidence["G"]
        assert g["counts"] == dict(
            evaluated=6,
            fresh_calls=4,
            cache_hits=2,
            occupied=2,
            ranked=6,
            memetic_rows=0,
        )
        assert g["history"] == dict(pages=11, read=500, first=1, last=500)
        assert g["stop"] == dict(
            normal_simulations=1, issued_before_stop=1, issued_after_stop=0
        )
        assert g["regular"] == dict(regular_calls=1, super_calls=0)
    evidence.update(
        seconds=round(time.monotonic() - start, 2), passed=len(evidence["cases"])
    )
    return evidence


def mount_f(app):
    """Two synthetic cells for the keyboard exercise. Never instantiate a live job."""
    from app.evolution.maps import elite_map
    from app.modules import evolve

    evolve.engine.valid_universes = lambda *a: ["TOP3000"]
    evolve.engine.valid_neutralizations = lambda *a: {"INDUSTRY"}
    # Mount only the structural endpoint. No live submit handler in this fixture.
    app.post("/api/evolution/preview")(evolve.preview)

    @app.get("/api/evolution/runs")
    def runs():
        return dict(
            owner="fixture", runs=[dict(run_id=6, status="done")], live_enabled=False
        )

    @app.get("/api/evolution/runs/6/replay")
    def replay():
        settings = dict(
            universe="TOP3000",
            neutralization="INDUSTRY",
            decay=2,
            truncation=0.08,
            nan_handling="ON",
        )
        rows = [
            dict(
                expression=expr,
                alpha_id=f"fake{i}",
                status="done",
                source="brain",
                ordinal=i,
                complexity=x,
                turnover=y,
                fitness=z,
                settings=settings,
                generation=1,
                phase="pilot",
                mode="explore",
                observations=0,
            )
            for i, (expr, x, y, z) in enumerate(
                [
                    ("fixture_a_000", 0, 0, 1.0),
                    ("rank(fixture_a_001)", 9, 0.65, 1.1),
                    ("rank(fixture_a_002)", 9, 0.65, 1.4),
                ],
                1,
            )
        ]
        fields = [
            dict(id=f"fixture_a_{i:03d}", dataset_id="fixture_a", type="MATRIX")
            for i in range(3)
        ]
        return dict(
            run_id=6,
            status="done",
            random_seed=42,
            observations=len(rows),
            budget=3,
            protocol=dict(
                fields=fields,
                instrument="EQUITY",
                region="USA",
                delay=1,
                universes=["TOP3000"],
                neutralizations=["INDUSTRY"],
                decays=[2, 4],
                truncations=[0.08],
                nan_handling="ON",
            ),
            cost=dict(accepted=3, reserved=0, pending=0, unknown=0, reused=0),
            survivors=[],
            generations=[],
            trials=rows,
            total=len(rows),
            map=elite_map(6, "regular_live", rows),
        )


def mount_g(app):
    """Use the real routes, job worker, storage and UI with a synthetic ACE session."""
    from types import SimpleNamespace
    from pathlib import Path
    import pandas as pd
    from app.db import base
    from app.modules import super as native
    from app.super import service as ss
    from app.core.jobs import JobManager

    if (
        not Path.cwd().name.startswith("k020-")
        or Path(os.environ["ACE_DATA_DIR"]) != Path.cwd() / "data"
    ):
        raise RuntimeError("Offline lab required")
    base.Base.metadata.create_all(base.engine)
    native.grand_root = lambda: Path.cwd() / "lock"
    native.jobs = JobManager()
    native.jobs._ready = True
    native.get_settings = lambda: SimpleNamespace(adaptive_search_enabled=True)
    issued = []

    def post(url, json, **kw):
        assert url.endswith("/simulations") and json["type"] == "SUPER"
        issued.append(json)
        return SimpleNamespace(
            status_code=201,
            headers=dict(
                Location=f"https://api.worldquantbrain.com/simulations/{len(issued)}"
            ),
        )

    def get(url, **kw):
        assert "/simulations/" in url
        time.sleep(0.075)
        aid = "offline" + url.rsplit("/", 1)[1]
        return SimpleNamespace(
            status_code=200, headers={}, json=lambda: dict(status="COMPLETE", alpha=aid)
        )

    def stats(session, aid, cfg, **kw):
        data = dict(sharpe=2.0, turnover=0.82, fitness=1 + int(aid[7:]) / 10)
        return dict(
            alpha_id=aid,
            simulate_data=cfg,
            is_stats=pd.DataFrame([data]),
            is_tests=None,
        )

    session = SimpleNamespace(post=post, get=get)
    native.verified_session = lambda: (
        SimpleNamespace(account="fixture", session_epoch=1),
        session,
    )
    ss.engine.require_session = lambda: session
    ss.engine.session_status = lambda: dict(ok=True, remaining=3600)
    ss.engine.operators_df = lambda: pd.DataFrame(
        {
            "scope": ["SELECTION", "COMBO", "COMBO"],
            "name": ["in", "ts_ir", "generate_stats"],
        }
    )
    ss.engine.get_options = lambda: dict(
        records=[
            dict(
                instrument="EQUITY",
                region="USA",
                delay=1,
                universes=["TOP3000"],
                neutralizations=["INDUSTRY"],
            )
        ]
    )
    ss.ace.get_specified_alpha_stats = stats
    ss.ace.get_simulation_result_json = lambda s, aid, **kw: {"id": aid}
    # No LLM, account or catalog endpoints are mounted.
    for route in native.router.routes:
        if route.path.startswith(("/adaptive-search", "/jobs/")) or route.path in (
            "/simulate",
            "/vocab",
        ):
            app.add_api_route(
                native.PREFIX + route.path, route.endpoint, methods=list(route.methods)
            )
