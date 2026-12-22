from __future__ import annotations

import json
import random
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.brain import engine
from app.db.base import Base
from app.db import models as M
from app.experiment_core import identity, typed_ir
from app.main import app
from app.generation import service as generation


def _sessions(tmp_path: Path, name: str = "quality.db"):
    eng = create_engine(f"sqlite:///{tmp_path / name}", poolclass=NullPool)
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, expire_on_commit=False), eng


def test_canonicalization_and_fingerprints_are_stable():
    expressions = [
        "rank(field_a)",
        "ts_rank(field_a,20)",
        "group_neutralize(ts_mean(field_a, 10), subindustry)",
        "subtract(vec_avg(field_v), ts_delta(field_a, 5))",
        "-group_zscore(rank(field_a), industry)",
    ]
    for expr in expressions:
        canonical = identity.canonical_expression(expr)
        assert identity.canonical_expression(canonical) == canonical
        assert identity.candidate_fingerprint(expr) == identity.candidate_fingerprint(canonical)

    assert identity.candidate_fingerprint("ts_rank(field_a,20)") == identity.candidate_fingerprint("ts_rank(field_a, 20)")
    assert identity.configuration_fingerprint({"region": "USA", "delay": 1}) == identity.configuration_fingerprint({"delay": 1, "region": "USA"})


def test_typed_ir_mutations_and_crossovers_always_reparse():
    fields = [
        {"id": "field_a", "type": "MATRIX"},
        {"id": "field_b", "type": "MATRIX"},
        {"id": "field_v", "type": "VECTOR"},
        {"id": "field_w", "type": "VECTOR"},
    ]
    groups = ["industry", "sector", "subindustry"]
    seed_expr = "group_neutralize(ts_rank(field_a, 20), subindustry)"
    peer_expr = "group_zscore(ts_mean(field_b, 60), industry)"
    alternatives = {"ts_rank": ["ts_mean"], "ts_mean": ["ts_rank"], "group_neutralize": ["group_zscore"], "group_zscore": ["group_neutralize"]}
    direction = {"operators": list({*alternatives, *sum(alternatives.values(), [])}), "operator_atlas": []}

    for seed in range(50):
        rng = random.Random(seed)
        crossed, _ = typed_ir.typed_crossover(seed_expr, peer_expr, fields, rng, groups)
        assert identity.canonical_expression(crossed)
        for kind in ("horizon", "field", "operator", "group", "sign", "normalize", "smooth", "difference", "simplify"):
            out, _why, _changed = typed_ir.mutate(
                seed_expr, fields, kind, random.Random(seed), groups=groups, windows=[5, 10, 20, 60],
                direction=direction, operator_alternatives=alternatives,
            )
            assert identity.canonical_expression(out)


def test_brain_call_ledger_is_payload_free_and_redacted(monkeypatch, tmp_path):
    Session, eng = _sessions(tmp_path)
    import app.db.base as db_base
    monkeypatch.setattr(db_base, "SessionLocal", Session)
    engine.set_trace_id("trace-test")

    assert engine.brain_call("safe-operation", lambda: {"secret_payload": "never persisted"}, tries=1)["secret_payload"] == "never persisted"

    class Rejected(Exception):
        pass

    err = Rejected("POST https://brain.example/private token=abc123 user@example.com payload=alpha(field_secret)")
    with pytest.raises(RuntimeError):
        engine.brain_call("unsafe-operation", lambda: (_ for _ in ()).throw(err), tries=1)

    with Session() as db:
        rows = db.query(M.BrainCall).order_by(M.BrainCall.id).all()
        assert len(rows) == 2
        assert rows[0].trace_id == "trace-test" and rows[0].status == "ok"
        assert rows[0].error_summary == ""
        assert rows[1].status == "error"
        persisted = json.dumps({
            "operation": rows[1].operation,
            "error_class": rows[1].error_class,
            "error_summary": rows[1].error_summary,
        })
        assert "brain.example" not in persisted
        assert "abc123" not in persisted
        assert "user@example.com" not in persisted
        # The ledger is operational metadata only, so research expressions/payloads must never be columns.
        assert not any(name in M.BrainCall.__table__.columns for name in ("expression", "request", "response", "payload"))
    engine.set_trace_id("")
    eng.dispose()


def test_openapi_contract_has_unique_operation_ids_and_core_surfaces():
    spec = app.openapi()
    paths = spec["paths"]
    required = {
        "/api/experiments/overview",
        "/api/experiments/planner",
        "/api/experiments/control/run",
        "/api/experiments/control/plan",
        "/api/experiments/control/runs",
        "/api/experiments/control/{run_id}/resume",
        "/api/experiments/control/{run_id}/branch",
        "/api/experiments/control/{run_id}/terminate",
        "/api/experiments/candidates/{fingerprint}/robustness",
        "/api/experiments/jobs/{job_id}/events",
        "/api/experiments/candidates/{fingerprint}/dna",
        "/api/experiments/candidates/{fingerprint}/lineage",
        "/api/experiments/memory",
        "/api/experiments/diversity",
        "/api/data/options",
        "/api/portfolio/pareto",
        "/api/portfolio/build",
        "/api/portfolio/evolve",
        "/api/portfolio/backtest",
        "/api/portfolio/meta-alpha",
        "/api/experiments/regimes/sources",
        "/api/experiments/regimes/sources/import",
        "/api/experiments/regimes/providers",
        "/api/experiments/regimes/providers/fetch",
    }
    assert required <= set(paths)
    operation_ids = []
    for item in paths.values():
        for method, op in item.items():
            if method.lower() in {"get", "post", "put", "patch", "delete"}:
                operation_ids.append(op.get("operationId"))
    assert all(operation_ids)
    assert len(operation_ids) == len(set(operation_ids))


def test_generated_types_match_current_openapi(tmp_path, monkeypatch):
    # Importing the generator has side effects, so execute its source in a temporary clone of the output path.
    script = Path(__file__).resolve().parents[2] / "tools" / "generate_api_types.py"
    generated = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "api.generated.ts"
    before = generated.read_text(encoding="utf-8")
    namespace = {"__name__": "__main__", "__file__": str(script)}
    exec(compile(script.read_text(encoding="utf-8"), str(script), "exec"), namespace)
    after = generated.read_text(encoding="utf-8")
    assert after == before
    assert '"/api/experiments/overview"' in after


def test_llm_repair_contract_preserves_order_and_validates():
    L = generation.L

    class Issue:
        code = "ARITY"
        message = "wrong argument count"

    class FakeValidator:
        valid_groups = {"industry", "subindustry"}
        def partition(self, expressions):
            valid, rejected = [], []
            for expr in expressions:
                if expr.startswith("rank("):
                    valid.append(expr)
                else:
                    rejected.append((expr, [Issue()]))
            return valid, rejected

    class FakeMulti:
        def __init__(self):
            self.calls = []
        def generate_list(self, prompt, n=None):
            self.calls.append((prompt, n))
            return type("R", (), {"expressions": ["rank(field_a)", "rank(field_b)"], "provider": "fake", "model": "fake-v1"})()

    validator = FakeValidator()
    multi = FakeMulti()
    prompt = L.build_repair_prompt([("broken_a", [Issue()]), ("broken_b", [Issue()])], validator)
    assert "Return ONLY a JSON array" in prompt and "broken_a" in prompt and "broken_b" in prompt
    fixed, rejected = L.repair(multi, validator, [("broken_a", [Issue()]), ("broken_b", [Issue()])], max_rounds=1)
    assert fixed == ["rank(field_a)", "rank(field_b)"]
    assert rejected == []
    assert multi.calls[0][1] == 2


def test_clean_backend_import_does_not_depend_on_test_sys_path():
    """Regression for packaged source startup: experiment_core must bootstrap vendor imports itself."""
    root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "backend")
    code = "import app.main; assert app.main.app.title == 'ACE Studio'"
    proc = subprocess.run([sys.executable, "-c", code], cwd=root, env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_source_launchers_do_not_use_unsigned_overlay_updates():
    root = Path(__file__).resolve().parents[2]
    launcher_text = (root / "run.sh").read_text(encoding="utf-8") + (root / "run.bat").read_text(encoding="utf-8")
    assert "update_token.txt" not in launcher_text
    assert "automatic source-overlay updates are disabled" in launcher_text


def test_experiment_intelligence_executes_on_clean_database(monkeypatch, tmp_path):
    """Regression for Insights overview: analytics must execute, not merely import/OpenAPI-generate."""
    from app.analytics import service as analytics_service

    Session, eng = _sessions(tmp_path, "insights-runtime.db")
    monkeypatch.setattr(analytics_service, "SessionLocal", Session)

    payload = analytics_service.experiment_intelligence(50)
    assert isinstance(payload, dict)
    assert payload.get("unique_candidates", 0) == 0
    assert payload.get("strategy_yield", []) == []
    eng.dispose()


def test_insights_overview_executes_on_clean_database(monkeypatch, tmp_path):
    """Regression for the actual Insights endpoint path that previously raised Counter NameError."""
    import app.modules.insights as insights_module
    from app.analytics import service as analytics_service
    from app.experiment_core import planner as experiment_planner

    Session, eng = _sessions(tmp_path, "insights-overview.db")
    monkeypatch.setattr(insights_module, "SessionLocal", Session)
    monkeypatch.setattr(analytics_service, "SessionLocal", Session)
    monkeypatch.setattr(experiment_planner, "SessionLocal", Session)
    monkeypatch.setattr(insights_module.jobs, "list_recent", lambda limit=80: [])

    payload = insights_module.overview()
    assert payload["funnel"]["simulations"] == 0
    assert payload["experiment_intelligence"]["unique_candidates"] == 0
    assert payload["next_actions"] == []
    eng.dispose()


def test_portfolio_correlation_backend_preserves_full_float_precision(monkeypatch):
    import pandas as pd
    from app.analytics import service as analytics

    monkeypatch.setattr(analytics.engine, "require_session", lambda: object())
    frames = {
        "a": pd.DataFrame({"date": ["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04"], "alpha_id": ["a"]*4, "pnl": [1.0, 2.0, 4.0, 7.0]}),
        "b": pd.DataFrame({"date": ["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04"], "alpha_id": ["b"]*4, "pnl": [7.0, 2.0, 3.0, 1.0]}),
    }
    monkeypatch.setattr(analytics.ace, "get_alpha_daily_pnl", lambda _s, aid: frames[aid])
    out = analytics.correlation(["a", "b"], threshold=.7)
    raw = float(pd.concat(list(frames.values())).reset_index().pivot_table(index="date", columns="alpha_id", values="pnl").corr().loc["a", "b"])
    assert out["matrix"][0][1] == raw
    assert out["matrix"][0][1] != round(raw, 3)


def test_sqlite_runtime_pragmas_support_bounded_concurrency():
    from app.db.base import engine
    with engine.connect() as conn:
        assert str(conn.exec_driver_sql("PRAGMA journal_mode").scalar()).lower() == "wal"
        assert int(conn.exec_driver_sql("PRAGMA busy_timeout").scalar()) >= 30000
        assert int(conn.exec_driver_sql("PRAGMA foreign_keys").scalar()) == 1


def test_frontend_acceptance_catalog_evolution_and_correlation_precision():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "frontend" / "src"
    catalog = (root / "features" / "catalog" / "CatalogSync.tsx").read_text(encoding="utf-8")
    evolve = (root / "features" / "evolve" / "EvolutionLab.tsx").read_text(encoding="utf-8")
    results = (root / "features" / "results" / "ResultsAnalytics.tsx").read_text(encoding="utf-8")
    portfolio = (root / "features" / "portfolio" / "Portfolio.tsx").read_text(encoding="utf-8")
    templates = (root / "features" / "templates" / "TemplateStudio.tsx").read_text(encoding="utf-8")

    assert "Incremental" in catalog and "Verify & Fill" in catalog and "Full Refresh" in catalog
    assert "D1 / D0 / Both" in catalog or "both" in catalog
    assert "Catalog by Region" in catalog and "Global Category Catalog" in catalog
    css = (root / "styles" / "global.css").read_text(encoding="utf-8")
    assert ".catalog-methods{display:grid!important" in css
    assert ".catalog-workspace.method-workspace{display:block!important" in css
    assert ".catalog-universes{display:grid!important" in css and "overflow:visible!important" in css
    assert ".catalog-runbar{position:static!important" in css
    assert "sync_speed:syncSpeed" in catalog
    assert "All available fields · selected datasets" in templates
    assert "Diversified random · no repeats per wave" in templates
    assert "combination_strategy: comboStrategy" in templates and "random_seed: comboSeed" in templates
    assert "Run genetic search" not in evolve
    # 020 moved Live controls out of the sheet. Keep the preview, budget
    # and confirmation checks tied to the new workspace, independent of locale.
    assert "TPE + MAP-Elites" in evolve
    assert '"/preview"' in evolve and '"/runs/preview"' in evolve
    assert 'number("concurrency"' in evolve and "concurrency:form.concurrency" in evolve
    assert "estimate.pilot_budget" in evolve and "estimate.robustness_budget" in evolve
    assert "estimate.preview_id" in evolve and "estimate.digest" in evolve
    assert "onClick={launch}" in evolve and "!enabled" in evolve
    assert all(f'command("{action}")' in evolve for action in ("pause", "cancel", "resume"))
    assert all(f'"{speed}"' in evolve for speed in ("fast", "balanced", "deep"))
    assert "map={preview?.map}" in evolve and "map={live?.map}" in evolve
    assert "toFixed(4)" in results
    assert "toFixed(4)" in portfolio



def test_evolution_pareto_output_is_json_safe():
    import json, math
    from app.evolution.service import _pareto, _json_safe
    rows = [
        {"expression":"a","fitness":1.0,"sharpe":1.0,"stability":1.0,"novelty":.5,"turnover":.1,"drawdown":.1,"correlation":.1,"complexity":1,"returns":.1,"margin":.1},
        {"expression":"b","fitness":.9,"sharpe":1.1,"stability":.9,"novelty":.6,"turnover":.2,"drawdown":.2,"correlation":.2,"complexity":2,"returns":.1,"margin":.1},
    ]
    out = _pareto(rows)
    assert all(math.isfinite(float(x.get("crowding_distance", 0))) for x in out)
    json.dumps({"survivors": out}, allow_nan=False)
    legacy = json.loads('{"crowding_distance": Infinity, "nested": [{"x": -Infinity}]}')
    safe = _json_safe(legacy)
    assert safe["crowding_distance"] == 1e9 and safe["nested"][0]["x"] == -1e9
    json.dumps(safe, allow_nan=False)
