import json

import httpx
import pytest

from voice_service.llm import CANDIDATES, LlmError, OllamaEngine
from voice_service.settings import Settings


def engine(monkeypatch, template="chatml", handler=None):
    monkeypatch.setenv("VOICE_LLM_TEMPLATE", template)
    e, seen = OllamaEngine(Settings()), []

    def default(request):
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"response": '["rien"]', "message": {"content": '["rien"]'}})
    e._client = httpx.Client(base_url="http://x", transport=httpx.MockTransport(handler or default))
    return e, seen


def test_primed_text_is_an_exact_prefix_of_every_request(monkeypatch):
    e, seen = engine(monkeypatch)
    e.prime("SYS", "Phrase :")
    assert e.complete("SYS", 'Phrase : "sers"')[0] == '["rien"]'
    (p1, prime), (p2, full) = seen
    assert p1 == p2 == "/api/generate" and prime["raw"] and full["raw"]
    assert full["prompt"].startswith(prime["prompt"]) and prime["prompt"].endswith("Phrase :")
    assert "format" in full and "format" not in prime
    assert full["options"]["presence_penalty"] == 0 and full["options"]["temperature"] == 0


def test_other_models_use_ollama_template(monkeypatch):
    e, seen = engine(monkeypatch, "auto")
    assert e.complete("SYS", "u")[0] == '["rien"]'
    path, body = seen[0]
    assert path == "/api/chat" and body["think"] is False and [m["role"] for m in body["messages"]] == ["system", "user"]


@pytest.mark.parametrize("handler", [
    lambda r: httpx.Response(500), lambda r: httpx.Response(200, text="oops"), lambda r: httpx.Response(200, json={}),
])
def test_engine_errors_are_clean(monkeypatch, handler):
    e, _ = engine(monkeypatch, handler=handler)
    with pytest.raises(LlmError):
        e.complete("S", "u")


@pytest.mark.parametrize("model,template", [
    ("qwen3.5:4b", "chatml"), ("qwen3.5:0.8b", "chatml"), ("qwen3.5:27b", "chatml"),
    ("qwen3:4b-instruct", "auto"), ("gemma4:e4b", "auto"), ("ministral-3:8b", "auto"), ("llama3.2", "auto"),
])
def test_template_follows_the_model(monkeypatch, model, template):
    """Changer de modèle ne doit pas obliger à penser au gabarit : chatml casserait un modèle non Qwen."""
    monkeypatch.delenv("VOICE_LLM_TEMPLATE", raising=False)
    monkeypatch.setenv("VOICE_LLM_MODEL", model)
    assert OllamaEngine(Settings()).template == template


def test_template_can_still_be_forced(monkeypatch):
    monkeypatch.setenv("VOICE_LLM_MODEL", "gemma4:e2b")
    monkeypatch.setenv("VOICE_LLM_TEMPLATE", "chatml")
    assert OllamaEngine(Settings()).template == "chatml"


def test_candidates_are_well_formed():
    assert set(CANDIDATES.values()) <= {"chatml", "auto"} and all(":" in m for m in CANDIDATES)
