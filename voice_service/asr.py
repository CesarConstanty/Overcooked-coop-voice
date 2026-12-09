"""Moteurs ASR interchangeables. Contrat : `transcribe(bytes) -> Transcript`."""
import io
import time
from dataclasses import dataclass, field

import numpy as np

SAMPLE_RATE = 16000
SILENCE_RMS = 0.003      # ~ -50 dBFS : en dessous, rien d'exploitable
MIN_AUDIO_S = 0.3
# Amorce lexicale : oriente Whisper vers le vocabulaire du jeu sans l'imposer.
INITIAL_PROMPT = ("Consignes de cuisine : soupe, recette, oignon, tomate, marmite, découper, "
                  "ingrédients, assiette, servir.")
# Paramètres de décodage, tracés dans les archives vocales (voice_archive.py côté jeu).
DECODE_PARAMS = {"language": "fr", "task": "transcribe", "temperature": 0.0,
                 "condition_on_previous_text": False, "without_timestamps": True, "vad_filter": True}
# Segment écarté : probablement pas de parole ET décodage peu fiable (critère usuel de Whisper).
NO_SPEECH_PROB, MIN_AVG_LOGPROB = 0.6, -1.0


class AsrError(Exception):
    """Audio illisible ou hors bornes. `code` : bad_audio | too_long."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass
class Transcript:
    text: str
    reason: str = "ok"          # ok | silent | too_short | no_speech
    audio: dict = field(default_factory=dict)
    ms: int = 0
    # Tous les segments décodés, gardés ou écartés, avec leurs scores : de quoi refaire le tri.
    segments: list = field(default_factory=list)
    speech_s: float = None      # durée gardée par le filtre de voix (VAD)


def audio_stats(samples):
    """Durée, niveau efficace, crête et taux d'écrêtage d'un signal float32 [-1, 1]."""
    if samples.size == 0:
        return {"duration_s": 0.0, "rms": 0.0, "peak": 0.0, "clipped": 0.0}
    return {
        "duration_s": round(samples.size / SAMPLE_RATE, 2),
        "rms": round(float(np.sqrt(np.mean(samples ** 2))), 5),
        "peak": round(float(np.max(np.abs(samples))), 4),
        "clipped": round(float(np.mean(np.abs(samples) >= 0.999)), 5),
    }


def decode(data):
    """Conteneur quelconque (webm/opus, mp4/aac, wav) -> mono float32 16 kHz."""
    from faster_whisper.audio import decode_audio
    try:
        return decode_audio(io.BytesIO(data), sampling_rate=SAMPLE_RATE)
    except Exception as exc:     # PyAV lève des types variés selon le conteneur
        raise AsrError("bad_audio") from exc


class FasterWhisperEngine:
    def __init__(self, settings):
        from faster_whisper import WhisperModel
        self.s = settings
        self.model = WhisperModel(settings.asr_model, device=settings.asr_device,
                                  compute_type=settings.asr_compute,
                                  cpu_threads=settings.asr_threads, num_workers=1)

    def transcribe(self, data):
        start = time.perf_counter()
        samples = decode(data)
        stats = audio_stats(samples)
        done = lambda text, reason: Transcript(text, reason, stats,
                                               round((time.perf_counter() - start) * 1000))
        if stats["duration_s"] > self.s.max_audio_s:
            raise AsrError("too_long")
        if stats["duration_s"] < MIN_AUDIO_S:
            return done("", "too_short")
        if stats["rms"] < SILENCE_RMS:
            return done("", "silent")
        segments, info = self.model.transcribe(samples, beam_size=self.s.asr_beam,
                                               initial_prompt=INITIAL_PROMPT, **DECODE_PARAMS)
        kept, details = [], []
        for s in segments:
            keep = not (s.no_speech_prob > NO_SPEECH_PROB and s.avg_logprob < MIN_AVG_LOGPROB)
            details.append({"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text,
                            "avg_logprob": round(s.avg_logprob, 4), "no_speech_prob": round(s.no_speech_prob, 4),
                            "compression_ratio": round(s.compression_ratio, 3), "kept": keep})
            if keep:
                kept.append(s.text.strip())
        text = " ".join(t for t in kept if t).strip()
        result = done(text, "ok" if text else "no_speech")
        result.segments = details
        speech = getattr(info, "duration_after_vad", None)
        result.speech_s = round(speech, 2) if speech is not None else None
        return result

    def describe(self):
        """Réglages effectifs, pour l'archive : de quoi refaire exactement la transcription."""
        try:
            from faster_whisper import __version__ as version
        except ImportError:
            version = None
        return {"engine": "faster-whisper", "version": version, "model": self.s.asr_model,
                "device": self.s.asr_device, "compute_type": self.s.asr_compute,
                "cpu_threads": self.s.asr_threads, "beam_size": self.s.asr_beam,
                "decode": DECODE_PARAMS, "initial_prompt": INITIAL_PROMPT,
                "segment_filter": {"drop_if_no_speech_prob_above": NO_SPEECH_PROB,
                                   "and_avg_logprob_below": MIN_AVG_LOGPROB},
                "sample_rate": SAMPLE_RATE, "silence_rms": SILENCE_RMS, "min_audio_s": MIN_AUDIO_S,
                "max_audio_s": self.s.max_audio_s}

    def warmup(self):
        list(self.model.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32), language="fr",
                                   beam_size=1, temperature=0.0)[0])


class FakeAsr:
    """Moteur de test : renvoie toujours le même texte."""

    def __init__(self, text="sers la soupe"):
        self.text = text

    def transcribe(self, data):
        return Transcript(self.text, "ok" if self.text else "silent", {"duration_s": 1.0}, 1)

    def warmup(self):
        pass

    def describe(self):
        return {"engine": "fake", "text": self.text, "initial_prompt": INITIAL_PROMPT}


def build_asr(settings):
    if settings.asr_engine == "faster-whisper":
        return FasterWhisperEngine(settings)
    if settings.asr_engine == "fake":
        return FakeAsr()
    raise ValueError("VOICE_ASR_ENGINE inconnu : %r" % settings.asr_engine)
