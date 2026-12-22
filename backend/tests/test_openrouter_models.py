import io
import json
from types import SimpleNamespace
import urllib.request

import pytest


def test_settings_passive_models_and_key_metadata_are_local_and_redacted(monkeypatch):
    from app.modules import settings

    monkeypatch.setattr(settings.keymgr, "status", lambda: {"openrouter": {"set": True, "hint": "offline-sentinel"}})
    monkeypatch.setattr(settings.L, "provider_model", lambda _provider: "offline-model:free")
    monkeypatch.setattr(settings.L, "list_models", lambda *_: pytest.fail("Passive model reads must stay local."))
    assert settings.get_keys() == {"status": {"openrouter": {"set": True}}}
    assert settings.provider_models("openrouter", live=False)["models"] == ["offline-model:free", "openrouter/free"]
    monkeypatch.setattr(settings.L, "test_provider", lambda _: {"ok": False, "error": "offline-sentinel", "raw": "offline-sentinel"})
    result = settings.provider_test("openrouter")
    assert not result["ok"] and "offline-sentinel" not in str(result)


def test_openrouter_uses_all_free_models_from_the_live_catalog(monkeypatch):
    import llm_providers as providers

    advertised = [f"vendor/paid-{index}" for index in range(220)]
    advertised += ["vendor/new-model:free", "openrouter/free", "vendor/new-model:free",
                   "vendor/second-model:free", "vendor/fake:free:paid"]

    def models_response(request, *, timeout):
        assert request.full_url == "https://openrouter.ai/api/v1/models"
        return io.BytesIO(json.dumps({"data": [{"id": model} for model in advertised]}).encode())

    monkeypatch.setattr(providers, "_has_module", lambda _: False)
    monkeypatch.setattr(urllib.request, "urlopen", models_response)

    assert providers.list_models("openrouter", key="test-only") == [
        "openrouter/free", "vendor/new-model:free", "vendor/second-model:free",
    ]


def test_openrouter_does_not_use_paid_default_or_stale_configuration(monkeypatch):
    import llm_providers as providers

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_MODEL", "openai/gpt-4o-mini")
    assert providers.list_models("openrouter") == ["openrouter/free"]
    assert providers.provider_default("openrouter") == "openrouter/free"
    assert providers.openrouter_provider().model == "openrouter/free"
    assert providers.openrouter_provider(model="openai/gpt-4o").model == "openrouter/free"

    monkeypatch.setenv("OPENROUTER_MODEL", "vendor/chosen-model:free")
    assert providers.openrouter_provider().model == "vendor/chosen-model:free"


def test_pinned_openrouter_fails_closed_if_its_key_is_missing(monkeypatch):
    import llm_providers as providers

    other = SimpleNamespace(name="openai")
    monkeypatch.setattr(providers, "all_available", lambda: [other])
    assert providers.default_chain("openrouter") == []
    assert providers.default_chain("openai") == [other]


def test_settings_refuses_a_paid_openrouter_model(monkeypatch):
    from fastapi import HTTPException
    from app.modules import settings

    saved = []
    monkeypatch.setattr(settings.keymgr, "set_provider_model", lambda *args: saved.append(args))
    with pytest.raises(HTTPException) as error:
        settings.set_provider_model("openrouter", settings.ModelReq(model="openai/gpt-4o"))
    assert error.value.status_code == 422
    assert saved == []
