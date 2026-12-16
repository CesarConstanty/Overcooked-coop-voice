"""Transcription et interprétation pendant l'enregistrement (stream.py), moteurs factices.

FakeAsr : parole = échantillons non nuls, fin de parole + 0,3 s. Le LLM factice n'est appelé que si
les règles ne comprennent pas la phrase (« t'occuper du service »)."""
import base64
import io
import threading
import time
import wave

import numpy as np
from fastapi.testclient import TestClient

from voice_service.asr import FakeAsr
from voice_service.llm import FakeLlm, LlmError
from voice_service.server import create_app
from voice_service.settings import Settings

H = {"X-Voice-Client": "test"}
TEXT = "tu veux bien t'occuper du service"
CONTEXT = {"orders": [], "subtasks": ["serve"]}
SR = 16000


def pcm(speech_s, silence_s, level=1000):
    return np.concatenate([np.full(int(speech_s * SR), level, "<i2"), np.zeros(int(silence_s * SR), "<i2")])


def wav(samples):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(samples.astype("<i2").tobytes())
    return buffer.getvalue()


class LongerAsr(FakeAsr):
    """Texte plus long quand l'audio transcrit est plus long (le participant a repris la parole)."""

    def transcribe_samples(self, samples):
        result = super().transcribe_samples(samples)
        result.text = TEXT if result.input_s < 1.5 else TEXT + " s'il te plaît"
        return result


def setup(llm=None):
    asr, llm = LongerAsr(TEXT), llm or FakeLlm('["faire servir"]')
    return TestClient(create_app(Settings(), asr, llm)), asr, llm


def send(c, sid, samples, chunk=2560, context=CONTEXT, start=0):
    for i in range(start, samples.size, chunk):
        body = {"id": sid, "offset": i, "pcm": base64.b64encode(samples[i:i + chunk].tobytes()).decode(),
                "context": context, "rules_first": True}
        assert c.post("/stream", json=body, headers=H).status_code == 200


def wait_for(predicate, timeout=3):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def final(c, sid, samples, context=CONTEXT):
    headers = {**H, "X-Voice-Stream": sid}
    asr = c.post("/asr", content=wav(samples), headers=headers).json()
    interp = c.post("/interpret", json={"text": asr["text"], "context": context}, headers=headers).json()
    return asr, interp


def test_speech_finished_before_the_press_is_reused_without_recomputing():
    c, asr, llm = setup()
    audio = pcm(1.0, 0.8)
    send(c, "rec-00000001", audio)
    assert wait_for(lambda: asr.calls and llm.calls)          # transcrit et interprété avant l'appui
    a, i = final(c, "rec-00000001", audio)
    assert a["stream"]["reused"] is True and a["stream"]["reason"] == "same_audio"
    assert i["status"] == "accepted" and i["trace"]["speculative"]["reused"] is True
    assert len(asr.calls) == 1 and len(llm.calls) == 1        # aucun calcul refait
    assert 1.3 <= a["input_s"] <= 1.34                         # parole + 0,3 s : silence de fin coupé


def test_speech_resumed_after_a_pause_is_recomputed():
    c, asr, llm = setup()
    first = pcm(1.0, 0.8)
    send(c, "rec-00000002", first)
    assert wait_for(lambda: asr.calls)
    audio = np.concatenate([first, pcm(0.5, 0.1)])            # il reparle, puis appuie aussitôt
    send(c, "rec-00000002", audio, start=first.size)
    a, _ = final(c, "rec-00000002", audio)
    assert a["stream"]["reused"] is False and a["stream"]["reason"] in ("different_audio", "no_endpoint")
    assert asr.calls[-1] == audio.size                         # transcription refaite sur l'audio final


def test_missing_chunk_stops_speculation_but_not_the_answer():
    c, asr, _ = setup()
    audio = pcm(1.0, 0.8)
    send(c, "rec-00000003", audio[:2560])
    body = {"id": "rec-00000003", "offset": 9999, "pcm": base64.b64encode(audio[:10].tobytes()).decode(),
            "context": CONTEXT}
    assert c.post("/stream", json=body, headers=H).json() == {"accepted": False, "reason": "gap", "samples": 2560}
    a, i = final(c, "rec-00000003", audio)
    assert a["text"] == TEXT and a["stream"]["reused"] is False and i["status"] == "accepted"


def test_changed_game_context_recomputes_the_interpretation():
    c, asr, llm = setup()
    audio = pcm(1.0, 0.8)
    send(c, "rec-00000004", audio)
    assert wait_for(lambda: llm.calls)
    a, i = final(c, "rec-00000004", audio, context={"orders": [["onion"]], "subtasks": ["serve"]})
    assert a["stream"]["reused"] is True
    assert i["trace"]["speculative"] == {"reused": False, "reason": "different_text_or_context"}
    assert len(llm.calls) == 2


def test_stale_speculative_llm_call_is_cancelled():
    started, release = threading.Event(), threading.Event()

    class SlowLlm(FakeLlm):
        """Le premier appel (spéculatif) ne finit que s'il est annulé ou relâché."""

        def complete(self, system, user, timeout_s=None, cancel=None):
            self.calls.append(user)
            if len(self.calls) > 1:
                return '["faire servir"]', {}
            started.set()
            while not release.wait(0.01):
                if cancel is not None and cancel.is_set():
                    raise LlmError("cancelled")
            return '["faire servir"]', {}
    c, asr, llm = setup(SlowLlm())
    first = pcm(1.0, 0.8)
    send(c, "rec-00000005", first)
    assert started.wait(3)                                     # interprétation spéculative en cours
    audio = np.concatenate([first, pcm(0.5, 0.1)])
    send(c, "rec-00000005", audio, start=first.size)
    t = time.monotonic()
    release_later = threading.Timer(2, release.set)
    release_later.start()
    a, i = final(c, "rec-00000005", audio)
    release_later.cancel()
    release.set()
    assert a["stream"]["reused"] is False and i["status"] == "accepted"
    assert i["trace"]["speculative"]["reason"] == "different_text_or_context"
    assert time.monotonic() - t < 1.5                         # l'appel périmé n'a pas bloqué la file


def test_without_stream_header_nothing_changes():
    c, asr, _ = setup()
    r = c.post("/asr", content=b"x", headers=H).json()
    assert r["text"] == TEXT and r["stream"] is None
