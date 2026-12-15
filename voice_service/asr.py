"""Moteurs ASR interchangeables. Contrat : `transcribe(bytes) -> Transcript`.

Latence (FasterWhisperEngine). Whisper complète toujours l'audio à 30 s avant l'encodeur : pour une
consigne de 1 à 4 s, encoder ce silence prenait ~84 % du temps. Le chemin « window » encode une
fenêtre courte (`VOICE_ASR_WINDOW_S`, 8 s) en appelant CTranslate2 directement, avec exactement le
même filtre de voix, les mêmes trames, la même amorce et le même décodage que faster-whisper ; seule
la longueur de la fenêtre change. Une phrase plus longue que la fenêtre repasse par le chemin « full »
(faster-whisper tel quel). S'appuie sur des fonctions internes de faster-whisper : version épinglée
dans requirements.txt, parité vérifiée par tests/test_asr.py.
"""
import io
import math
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
    path: str = None            # window (fenêtre réduite) | full (faster-whisper, 30 s) | None (rien décodé)
    timings_ms: dict = field(default_factory=dict)    # durée de chaque étape, en ms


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


MAX_INITIAL_TIMESTAMP = 1.0    # valeur par défaut de faster-whisper, reprise telle quelle
TOKEN_FLOOR = 16               # plafond de jetons : jamais moins, même pour une phrase très courte


def _keep(no_speech_prob, avg_logprob):
    return not (no_speech_prob > NO_SPEECH_PROB and avg_logprob < MIN_AVG_LOGPROB)


class FasterWhisperEngine:
    def __init__(self, settings):
        from faster_whisper import WhisperModel
        from faster_whisper.tokenizer import Tokenizer
        from faster_whisper.transcribe import get_suppressed_tokens
        self.s = settings
        self.model = WhisperModel(settings.asr_model, device=settings.asr_device,
                                  compute_type=settings.asr_compute,
                                  cpu_threads=settings.asr_threads, num_workers=1)
        fe = self.model.feature_extractor
        # 0 ou >= 30 s : chemin faster-whisper seul (comportement d'avant la fenêtre réduite).
        window = settings.asr_window_s if 0 < settings.asr_window_s < fe.chunk_length else 0
        self.window_s = window
        self.window_frames = int(round(window * fe.sampling_rate / fe.hop_length))
        self.tokenizer = Tokenizer(self.model.hf_tokenizer, self.model.model.is_multilingual,
                                   task=DECODE_PARAMS["task"], language=DECODE_PARAMS["language"])
        # Même invite que faster-whisper au premier segment : amorce, séquence de départ, sans horodatage.
        self.prompt = self.model.get_prompt(self.tokenizer, self.tokenizer.encode(" " + INITIAL_PROMPT.strip()),
                                            without_timestamps=DECODE_PARAMS["without_timestamps"])
        self.suppress = get_suppressed_tokens(self.tokenizer, [-1])

    def max_new_tokens(self, speech_s):
        """Garde-fou contre une boucle de Whisper (phrase répétée jusqu'à 448 jetons, plusieurs
        secondes de calcul) : plafond proportionnel à la parole, bien au-dessus d'un débit réel
        (~5 jetons/s en français). None = pas de plafond."""
        if self.s.asr_tokens_per_s <= 0:
            return None
        cap = TOKEN_FLOOR + math.ceil(self.s.asr_tokens_per_s * speech_s)
        return min(cap, self.model.max_length - len(self.prompt))

    def transcribe(self, data):
        start = time.perf_counter()
        timings = {}
        samples = decode(data)
        t = self._lap(timings, "decode", start)
        stats = audio_stats(samples)
        done = lambda text, reason: Transcript(text, reason, stats, round((time.perf_counter() - start) * 1000),
                                               timings_ms=timings)
        if stats["duration_s"] > self.s.max_audio_s:
            raise AsrError("too_long")
        if stats["duration_s"] < MIN_AUDIO_S:
            return done("", "too_short")
        if stats["rms"] < SILENCE_RMS:
            return done("", "silent")
        if self.window_frames:
            speech, chunks = self._speech(samples)
            t = self._lap(timings, "vad", t)
            speech_s = speech.size / SAMPLE_RATE
            if speech_s <= self.window_s:
                return self._window(speech, chunks, speech_s, done, timings, t)
        return self._full(samples, done, timings, t)

    def _speech(self, samples):
        """Filtre de voix de faster-whisper (Silero, réglages par défaut) : parole mise bout à bout."""
        from faster_whisper.vad import VadOptions, collect_chunks, get_speech_timestamps
        chunks = get_speech_timestamps(samples, VadOptions(), sampling_rate=SAMPLE_RATE)
        audio, _ = collect_chunks(samples, chunks, sampling_rate=SAMPLE_RATE)
        return np.concatenate(audio, axis=0), chunks

    def _frames(self, speech):
        """Trames log-Mel de la parole, complétées par des zéros jusqu'à la fenêtre (comme
        generate_segments + pad_or_trim le font jusqu'à 3 000)."""
        features = self.model.feature_extractor(speech)
        frames = features[:, :min(features.shape[-1] - 1, self.window_frames)]
        return np.pad(frames, ((0, 0), (0, self.window_frames - frames.shape[-1])))

    def _window(self, speech, chunks, speech_s, done, timings, t):
        """Un seul segment, encodé sur `window_frames` trames au lieu de 3 000."""
        from faster_whisper.transcribe import get_compression_ratio
        if speech.size == 0:
            result = done("", "no_speech")
            result.speech_s, result.path = 0.0, "window"
            return result
        frames = self._frames(speech)
        t = self._lap(timings, "features", t)
        encoded = self.model.encode(frames)
        t = self._lap(timings, "encode", t)
        cap = self.max_new_tokens(speech_s)
        out = self.model.model.generate(
            encoded, [self.prompt], beam_size=self.s.asr_beam, patience=1, length_penalty=1,
            repetition_penalty=1, no_repeat_ngram_size=0,
            max_length=len(self.prompt) + cap if cap else self.model.max_length,
            return_scores=True, return_no_speech_prob=True, suppress_blank=True,
            suppress_tokens=self.suppress,
            max_initial_timestamp_index=int(round(MAX_INITIAL_TIMESTAMP / self.model.time_precision)))[0]
        self._lap(timings, "generate", t)
        tokens = out.sequences_ids[0]
        avg_logprob = out.scores[0] * len(tokens) / (len(tokens) + 1)      # comme generate_with_fallback
        raw = self.tokenizer.decode(tokens)                                 # = Segment.text (espace initial)
        text = raw.strip()
        keep = _keep(out.no_speech_prob, avg_logprob)
        first, last = (chunks[0]["start"], chunks[-1]["end"]) if chunks else (0, speech.size)
        segment = {"start": round(first / SAMPLE_RATE, 2), "end": round(last / SAMPLE_RATE, 2), "text": raw,
                   "avg_logprob": round(avg_logprob, 4), "no_speech_prob": round(out.no_speech_prob, 4),
                   "compression_ratio": round(get_compression_ratio(text), 3), "kept": keep,
                   "tokens": len(tokens), "truncated": bool(cap) and len(tokens) >= cap}
        kept = text if keep else ""
        result = done(kept, "ok" if kept else "no_speech")
        result.segments, result.speech_s, result.path = [segment], round(speech_s, 2), "window"
        return result

    def _full(self, samples, done, timings, t):
        """Chemin faster-whisper d'origine (fenêtre de 30 s)."""
        segments, info = self.model.transcribe(samples, beam_size=self.s.asr_beam, initial_prompt=INITIAL_PROMPT,
                                               max_new_tokens=self.max_new_tokens(samples.size / SAMPLE_RATE),
                                               **DECODE_PARAMS)
        kept, details = [], []
        for s in segments:
            keep = _keep(s.no_speech_prob, s.avg_logprob)
            details.append({"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text,
                            "avg_logprob": round(s.avg_logprob, 4), "no_speech_prob": round(s.no_speech_prob, 4),
                            "compression_ratio": round(s.compression_ratio, 3), "kept": keep,
                            "tokens": len(s.tokens)})
            if keep:
                kept.append(s.text.strip())
        self._lap(timings, "whisper", t)
        text = " ".join(t for t in kept if t).strip()
        result = done(text, "ok" if text else "no_speech")
        result.segments, result.path = details, "full"
        speech = getattr(info, "duration_after_vad", None)
        result.speech_s = round(speech, 2) if speech is not None else None
        return result

    @staticmethod
    def _lap(timings, name, since):
        now = time.perf_counter()
        timings[name] = round((now - since) * 1000, 1)
        return now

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
                "window_s": self.window_s or None, "tokens_per_s": self.s.asr_tokens_per_s or None,
                "token_floor": TOKEN_FLOOR,
                "segment_filter": {"drop_if_no_speech_prob_above": NO_SPEECH_PROB,
                                   "and_avg_logprob_below": MIN_AVG_LOGPROB},
                "sample_rate": SAMPLE_RATE, "silence_rms": SILENCE_RMS, "min_audio_s": MIN_AUDIO_S,
                "max_audio_s": self.s.max_audio_s}

    def warmup(self):
        """Premier calcul hors passation : chemins window et full, filtre de voix compris."""
        rng = np.random.default_rng(0)
        noise = (0.05 * rng.standard_normal(2 * SAMPLE_RATE)).astype(np.float32)
        if self.window_frames:
            self._speech(noise)
            self.model.model.generate(self.model.encode(self._frames(noise)), [self.prompt],
                                      max_length=len(self.prompt) + 4)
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
