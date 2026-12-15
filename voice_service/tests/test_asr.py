"""Fenêtre d'encodeur réduite (asr.FasterWhisperEngine) : parité avec faster-whisper et garde-fous.

Tests sur le vrai modèle Whisper small : ignorés si le modèle ou les enregistrements manquent.
Le modèle est cherché dans VOICE_ASR_MODEL, puis dans <venv>/models/faster-whisper-small."""
import io
import os
import sys
import wave
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from voice_service import rules
from voice_service.asr import TOKEN_FLOOR, FasterWhisperEngine
from voice_service.settings import Settings

ROOT = Path(__file__).resolve().parents[2]
VOICES = ROOT / "voice file"
SHORT = VOICES / "femme" / "Je fais une soupe mixte.mp3"
LONG = VOICES / "homme" / "occupe toi de ramener les ingrédients et de les découper.m4a"


def _model():
    for candidate in (os.getenv("VOICE_ASR_MODEL"), Path(sys.prefix) / "models" / "faster-whisper-small"):
        if candidate and Path(candidate).is_dir():
            return str(candidate)
    return None


MODEL = _model()
needs_model = pytest.mark.skipif(MODEL is None or not SHORT.exists() or not LONG.exists(),
                                 reason="modèle Whisper local ou enregistrements de « voice file » absents")


def engine(**changes):
    return FasterWhisperEngine(replace(Settings(), asr_model=MODEL, asr_device="cpu", asr_compute="int8",
                                       **changes))


def wav(samples):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
    return buffer.getvalue()


def test_token_cap_follows_speech_and_stays_within_whisper_limit():
    fake = SimpleNamespace(s=SimpleNamespace(asr_tokens_per_s=12), model=SimpleNamespace(max_length=448), prompt=[0] * 30)
    assert FasterWhisperEngine.max_new_tokens(fake, 2.0) == TOKEN_FLOOR + 24
    assert FasterWhisperEngine.max_new_tokens(fake, 0.0) == TOKEN_FLOOR
    assert FasterWhisperEngine.max_new_tokens(fake, 1000.0) == 448 - 30       # jamais au-delà du modèle
    fake.s.asr_tokens_per_s = 0
    assert FasterWhisperEngine.max_new_tokens(fake, 2.0) is None              # 0 = pas de plafond


@needs_model
def test_window_at_30s_reproduces_faster_whisper_exactly():
    """Même invite, mêmes trames, même filtre de voix : seule la longueur de fenêtre diffère.
    Échoue si une mise à jour de faster-whisper change ses fonctions internes."""
    ours = engine(asr_window_s=8, asr_tokens_per_s=0)
    ours.window_s, ours.window_frames = 30, 3000
    reference = engine(asr_window_s=0, asr_tokens_per_s=0)
    for f in (SHORT, LONG):
        a, b = ours.transcribe(f.read_bytes()), reference.transcribe(f.read_bytes())
        assert (a.path, b.path) == ("window", "full")
        sa, sb = a.segments[0], b.segments[0]
        assert (a.text, a.reason, a.speech_s) == (b.text, b.reason, b.speech_s)
        for key in ("text", "avg_logprob", "no_speech_prob", "compression_ratio", "kept", "tokens", "start"):
            assert sa[key] == sb[key], key
        assert abs(sa["end"] - sb["end"]) <= 0.02


@needs_model
def test_window_8s_transcribes_and_times_each_stage():
    e = engine(asr_window_s=8)
    t = e.transcribe(SHORT.read_bytes())
    assert t.path == "window" and rules.normalize(t.text) == rules.normalize(SHORT.stem)
    assert {"decode", "vad", "features", "encode", "generate"} <= set(t.timings_ms)
    assert t.segments[0]["truncated"] is False
    assert e.describe()["window_s"] == 8


@needs_model
def test_speech_longer_than_window_uses_full_window():
    t = engine(asr_window_s=1).transcribe(LONG.read_bytes())          # ~3 s de parole
    assert t.path == "full" and rules.normalize(t.text) == rules.normalize(LONG.stem)
    assert "whisper" in t.timings_ms


@needs_model
def test_token_cap_cuts_generation():
    t = engine(asr_window_s=8, asr_tokens_per_s=0.001).transcribe(LONG.read_bytes())    # plafond = 17 jetons
    # CTranslate2 rend un jeton de plus que max_length - invite (faster-whisper a le même décalage).
    assert t.segments[0]["truncated"] is True and t.segments[0]["tokens"] <= TOKEN_FLOOR + 2


@needs_model
def test_silence_and_noise_give_no_text():
    e = engine(asr_window_s=8)
    assert e.transcribe(wav(np.zeros(16000))).reason == "silent"
    noise = (0.02 * np.random.default_rng(1).standard_normal(2 * 16000)).astype(np.float32)
    t = e.transcribe(wav(noise))
    assert t.text == "" and t.reason == "no_speech"
