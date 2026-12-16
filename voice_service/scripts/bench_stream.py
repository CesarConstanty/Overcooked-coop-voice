"""Gain du traitement pendant l'enregistrement : délai entre l'appui de fin et la réponse.

    python -m voice_service.scripts.bench_stream "voice file" [--reactions 0.2 0.5 0.8]
        [--llm-ms 600 | --ollama http://127.0.0.1:11434] [--preroll 1.0]

Chaque enregistrement est rejoué EN TEMPS RÉEL dans le vrai service (même code que la passation),
par morceaux de 160 ms, comme le navigateur : `--preroll` s de bruit de fond avant (pré-enregistrement),
puis la phrase, puis du bruit jusqu'à l'appui de fin, `r` s après la fin de la parole (`--reactions`).
On mesure, depuis l'appui : transcription, puis interprétation ; avec le flux (morceaux envoyés pendant
l'enregistrement) et sans (tout calculé après l'appui, comme avant).

LLM : par défaut un LLM factice qui répond en `--llm-ms` (annulable, comme Ollama) pour isoler la
mécanique ; `--ollama URL` pour le vrai modèle (sur un PC sans GPU, Whisper et le LLM se partagent
alors le processeur : mesure pessimiste). `--rules-first 0` force le LLM pour toutes les phrases.
"""
import argparse
import base64
import io
import statistics
import threading
import time
import wave
from dataclasses import replace
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

from voice_service.asr import SAMPLE_RATE, FasterWhisperEngine, decode, speech_end
from voice_service.llm import FakeLlm, LlmError, OllamaEngine
from voice_service.server import create_app
from voice_service.settings import Settings

EXT = {".webm", ".wav", ".mp3", ".ogg", ".m4a", ".mp4"}
H = {"X-Voice-Client": "bench"}
CHUNK = 2560
CONTEXT = {"orders": [["onion"], ["tomato"], ["onion", "onion", "onion"], ["onion", "tomato"]],
           "subtasks": ["ingredient", "chop", "pot", "serve"]}


class TimedLlm(FakeLlm):
    """Répond en `ms` millisecondes ; s'arrête dès qu'on l'annule (comme Ollama)."""

    def __init__(self, ms):
        super().__init__('["rien"]')
        self.ms = ms

    def complete(self, system, user, timeout_s=None, cancel=None):
        end = time.monotonic() + self.ms / 1000
        while time.monotonic() < end:
            if cancel is not None and cancel.is_set():
                raise LlmError("cancelled")
            time.sleep(0.005)
        return '["rien"]', {}


def wav(samples):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(samples.astype("<i2").tobytes())
    return buffer.getvalue()


def scenario(samples, reaction_s, preroll_s, rng):
    """Bruit de fond, phrase, bruit jusqu'à l'appui ; en PCM 16 bits."""
    end, _ = speech_end(samples, 0.0)
    end = samples.size if end is None else min(end, samples.size)
    noise = lambda n: rng.normal(0, 0.0015, n).astype(np.float32)   # ~ -56 dBFS
    audio = np.concatenate([noise(int(preroll_s * SAMPLE_RATE)), samples[:end], noise(int(reaction_s * SAMPLE_RATE))])
    return np.clip(np.round(audio * 32768), -32768, 32767).astype("<i2")


def run_one(client, sid, pcm, streamed, rules_first):
    """Rejoue l'enregistrement ; renvoie (ms transcription, ms interprétation, info) depuis l'appui."""
    headers = {**H, "X-Voice-Stream": sid} if streamed else H
    start = time.monotonic()
    for i, offset in enumerate(range(0, pcm.size, CHUNK)):
        wait = start + (offset + CHUNK) / SAMPLE_RATE - time.monotonic()   # morceau dispo à la fin de sa durée
        if wait > 0:
            time.sleep(wait)
        if streamed:
            body = {"id": sid, "offset": offset, "pcm": base64.b64encode(pcm[offset:offset + CHUNK].tobytes()).decode(),
                    "context": CONTEXT, "rules_first": rules_first}
            client.post("/stream", json=body, headers=H)
    wait = start + pcm.size / SAMPLE_RATE - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    press = time.monotonic()
    asr = client.post("/asr", content=wav(pcm), headers={**headers, "Content-Type": "application/octet-stream"}).json()
    t_asr = time.monotonic() - press
    if not asr.get("text"):
        return t_asr * 1000, t_asr * 1000, asr, {}
    interp = client.post("/interpret", json={"text": asr["text"], "context": CONTEXT, "rules_first": rules_first},
                         headers=headers).json()
    return t_asr * 1000, (time.monotonic() - press) * 1000, asr, interp


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--reactions", type=float, nargs="+", default=[0.2, 0.5, 0.8])
    ap.add_argument("--preroll", type=float, default=1.0)
    ap.add_argument("--llm-ms", type=float, default=600)
    ap.add_argument("--ollama", default=None)
    ap.add_argument("--rules-first", type=int, default=1)
    args = ap.parse_args()
    files = []
    for p in map(Path, args.paths):
        files += sorted(f for f in p.rglob("*") if f.suffix in EXT) if p.is_dir() else [p]
    settings = Settings()
    engine = FasterWhisperEngine(settings)
    engine.warmup()
    if args.ollama:
        llm = OllamaEngine(replace(settings, ollama_url=args.ollama))
        label = "Ollama %s" % settings.llm_model
    else:
        llm, label = TimedLlm(args.llm_ms), "LLM factice %d ms" % args.llm_ms
    rules_first = bool(args.rules_first)
    with TestClient(create_app(settings, asr=engine, llm=llm)) as client:
        while not client.get("/health").json()["llm"]:              # prompt lu (Ollama : ~1 min sur CPU)
            time.sleep(1)
        rng = np.random.default_rng(0)
        audio = {f: decode(f.read_bytes()) for f in files}
        print("%d enregistrements, pré-enregistrement %.1f s, %s, règles d'abord : %s" % (
            len(files), args.preroll, label, rules_first))
        print("délai appui | flux | transcription p50 / p90 | réponse p50 / p90 | transcription reprise | interprétation reprise")
        n = 0
        for reaction in args.reactions:
            for streamed in (False, True):
                t_asr, t_all, reused_asr, reused_llm, llm_used = [], [], 0, 0, 0
                for f in files:
                    n += 1
                    pcm = scenario(audio[f], reaction, args.preroll, rng)
                    a, b, asr, interp = run_one(client, "bench-%06d" % n, pcm, streamed, rules_first)
                    t_asr.append(a)
                    t_all.append(b)
                    reused_asr += bool((asr.get("stream") or {}).get("reused"))
                    spec = (interp.get("trace") or {}).get("speculative") or {}
                    llm_used += interp.get("source") == "llm"
                    reused_llm += bool(spec.get("reused")) and interp.get("source") == "llm"
                q = lambda v, p: sorted(v)[min(len(v) - 1, int(round(p * (len(v) - 1))))]
                print("%6.1f s    | %-4s | %5d / %5d ms         | %5d / %5d ms     | %2d/%d                 | %d/%d (LLM)" % (
                    reaction, "oui" if streamed else "non", statistics.median(t_asr), q(t_asr, 0.9),
                    statistics.median(t_all), q(t_all, 0.9), reused_asr, len(files), reused_llm, llm_used))


if __name__ == "__main__":
    main()
