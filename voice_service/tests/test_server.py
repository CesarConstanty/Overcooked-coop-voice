import pytest
from fastapi.testclient import TestClient

from voice_service.asr import AsrError, FakeAsr, audio_stats, decode
from voice_service.llm import FakeLlm
from voice_service.server import create_app
from voice_service.settings import Settings

H = {"X-Voice-Client": "test"}


def client(asr=None, llm=None):
    return TestClient(create_app(Settings(), asr or FakeAsr(), llm or FakeLlm()))


def test_asr_then_interpret():
    c = client()
    text = c.post("/asr", content=b"x", headers=H).json()["text"]
    body = {"text": text, "context": {"orders": [], "subtasks": ["serve"]}}
    r = c.post("/interpret", json=body, headers=H).json()
    assert r["status"] == "accepted" and r["commands"][0]["subtasks"] == ["serve"]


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
