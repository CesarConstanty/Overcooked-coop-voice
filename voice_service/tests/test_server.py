import time

import pytest
from fastapi.testclient import TestClient

from voice_service.asr import AsrError, FakeAsr, audio_stats, decode
from voice_service import server
from voice_service.llm import FakeLlm, LlmError
from voice_service.server import create_app
from voice_service.settings import Settings

H = {"X-Voice-Client": "test"}


def client(asr=None, llm=None, confirm=None):
    return TestClient(create_app(Settings(), asr or FakeAsr(), llm or FakeLlm(), confirm))


def test_asr_then_interpret():
    c = client()
    text = c.post("/asr", content=b"x", headers=H).json()["text"]
    body = {"text": text, "context": {"orders": [], "subtasks": ["serve"]}}
    r = c.post("/interpret", json=body, headers=H).json()
    assert r["status"] == "accepted" and r["commands"][0]["subtasks"] == ["serve"]
    assert r["source"] == "rules" and r["llm_model"] is None


def test_models_are_traced():
    """L'essai doit dire quel modèle a transcrit et interprété : il peut changer entre passations."""
    c = client()
    assert c.post("/asr", content=b"x", headers=H).json()["model"] == Settings().asr_model
    body = {"text": "tu veux bien t'occuper du service", "context": {"orders": [], "subtasks": ["serve"]}}
    r = c.post("/interpret", json=body, headers=H).json()
    assert r["source"] == "llm" and r["llm_model"] == Settings().llm_model


def test_client_header_required():
    assert client().post("/asr", content=b"x").status_code == 403


def test_unknown_host_refused():
    assert client().get("/health", headers={"host": "evil.example"}).status_code == 400


def test_size_limit():
    assert client().post("/asr", content=b"x" * (512 * 1024 + 1), headers=H).status_code == 413


def test_bad_audio_is_a_clean_error():
    class Bad:
        def transcribe(self, data):
            raise AsrError("bad_audio")
    r = client(asr=Bad()).post("/asr", content=b"x", headers=H)
    assert r.status_code == 422 and r.json()["detail"] == "bad_audio"


def test_decode_rejects_garbage():
    with pytest.raises(AsrError):
        decode(b"not audio at all")


def test_stats_of_empty_signal():
    import numpy as np
    assert audio_stats(np.zeros(0, dtype=np.float32))["duration_s"] == 0.0


class LateLlm(FakeLlm):
    """Ollama absent pour les `failures` prochains préchauffages."""
    failures = 2

    def prime(self, *args):
        if self.failures:
            self.failures -= 1
            raise LlmError("unavailable: ConnectError")
        return {}


def wait_llm(c):
    end = time.time() + 5
    while time.time() < end:
        if c.get("/health").json()["llm"]:
            return True
        time.sleep(0.01)
    return False


def test_llm_started_after_the_service_is_picked_up(monkeypatch):
    monkeypatch.setattr(server, "PRIME_RETRY_S", 0.01)
    llm = LateLlm()
    with client(llm=llm) as c:
        assert wait_llm(c) and llm.failures == 0


@pytest.mark.parametrize("error", ["timeout", "unavailable: ConnectError"])
def test_llm_is_prepared_again_after_an_outage(monkeypatch, error):
    monkeypatch.setattr(server, "PRIME_RETRY_S", 0.01)
    llm = LateLlm(LlmError(error))
    with client(llm=llm) as c:
        assert wait_llm(c)
        llm.failures = 3
        body = {"text": "phrase hors des regles simples", "context": {"orders": [], "subtasks": ["serve"]}}
        assert c.post("/interpret", json=body, headers=H).json()["status"] == "error"
        assert wait_llm(c) and llm.failures == 0


def test_confirmation_model_is_prepared_used_and_traced(monkeypatch):
    monkeypatch.setenv("VOICE_LLM_CONFIRM_MODEL", "gemma4:e4b")
    primed = []

    class Primed(FakeLlm):
        def prime(self, *args):
            primed.append(self)
            return {}
    main, second = Primed('["faire servir"]'), Primed('["faire servir"]')
    with client(llm=main, confirm=second) as c:
        assert wait_llm(c) and primed == [main, second]
        assert c.get("/health").json()["llm_confirm_model"] == "gemma4:e4b"
        body = {"text": "tu veux bien t'occuper du service", "context": {"orders": [], "subtasks": ["serve"]}}
        r = c.post("/interpret", json=body, headers=H).json()
    assert r["status"] == "accepted" and r["confirm_model"] == "gemma4:e4b" and len(second.calls) == 1


def test_no_confirmation_by_default():
    assert client().get("/health").json()["llm_confirm_model"] is None


def test_asr_returns_engine_settings():
    r = client().post("/asr", content=b"x", headers=H).json()
    assert r["engine"]["engine"] == "fake" and "segments" in r and "speech_s" in r


def test_interpret_trace_names_each_model(monkeypatch):
    monkeypatch.setenv("VOICE_LLM_CONFIRM_MODEL", "gemma4:e4b")
    c = client(llm=FakeLlm('["faire servir"]'), confirm=FakeLlm('["rien"]'))
    body = {"text": "tu veux bien t'occuper du service", "context": {"orders": [], "subtasks": ["serve"]}}
    r = c.post("/interpret", json=body, headers=H).json()
    assert [(e["role"], e["model"]) for e in r["trace"]["llms"]] == [
        ("main", Settings().llm_model), ("confirm", "gemma4:e4b")]
    assert r["trace"]["decision"] == "confirm_disagreement"


def test_info_gives_settings_prompts_and_versions():
    c = client()
    assert c.get("/info").status_code == 403
    r = c.get("/info", headers=H).json()
    assert r["settings"]["llm_model"] == Settings().llm_model and r["confirm"] is None
    assert r["prompts"]["llm_system_prompt"].strip() and r["prompts"]["asr_initial_prompt"].strip()
    assert len(r["prompts"]["sha256"]["llm_system_prompt"]) == 64 and r["versions"]["python"]
