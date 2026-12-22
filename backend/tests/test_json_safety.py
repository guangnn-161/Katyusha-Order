import json
import math


def test_api_responses_turn_nan_into_null():
    from app.main import app, SafeJSONResponse
    body = SafeJSONResponse({"results": [{"evidence": {"submission_tests": [{"name": "X", "competitions": math.nan}]}},
                                         {"sharpe": math.inf}]}).body
    assert json.loads(body) == {"results": [{"evidence": {"submission_tests": [{"name": "X", "competitions": None}]}},
                                            {"sharpe": None}]}
    # Every route that returns plain data uses it (FastAPI's default class).
    assert app.router.default_response_class is SafeJSONResponse


def test_module_routes_return_null_instead_of_failing(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.brain import engine
    from app.catalog import service
    monkeypatch.setattr(engine, "ui_session_status", lambda: {"ok": True})
    monkeypatch.setattr(service, "health", lambda: {"submission_tests": [{"competitions": math.nan}], "x": math.inf})
    response = TestClient(app).get("/api/catalog/health")
    assert response.status_code == 200
    assert response.json() == {"submission_tests": [{"competitions": None}], "x": None}
