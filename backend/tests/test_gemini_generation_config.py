from types import SimpleNamespace
import pytest


@pytest.mark.filterwarnings("ignore:.*_UnionGenericAlias.*:DeprecationWarning")
def test_gemini_json_generation_disables_unused_function_calling(monkeypatch):
    from google import genai
    import llm_providers as providers
    calls = []
    def generate(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(text='["rank(close)"]')
    monkeypatch.setenv("GEMINI_API_KEY", "test-only")
    monkeypatch.setattr(genai, "Client", lambda **_: SimpleNamespace(models=SimpleNamespace(generate_content=generate)))
    assert providers.GeminiProvider(model="test").generate_list("test") == ["rank(close)"]
    assert calls[0]["config"] == {
        "response_mime_type": "application/json",
        "automatic_function_calling": {"disable": True},
    }


def test_gemini_legacy_generation_disables_unused_function_calling():
    import wqb_llm
    calls = []
    def generate(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(text="hypothesis")
    client = SimpleNamespace(models=SimpleNamespace(generate_content=generate))
    response, model = wqb_llm._gemini_generate_with_retry(client, "test", "test-model")
    assert response.text == "hypothesis"
    assert model == "test-model"
    assert calls[0]["config"]["automatic_function_calling"]["disable"] is True
