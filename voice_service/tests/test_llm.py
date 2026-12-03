import json

import httpx
import pytest

from voice_service.llm import LlmError, OllamaEngine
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
