"""Latence (et exactitude si transcriptions fournies) de l'ASR sur des fichiers audio.

    python -m voice_service.scripts.bench_asr dossier_ou_fichiers... [--beams 1 5] [--threads 2 3 4]

À côté de `x.webm`, un fichier `x.txt` contenant la phrase dite active la comparaison.
"""
import argparse
import statistics
from dataclasses import replace
from pathlib import Path

from voice_service import rules
from voice_service.asr import FasterWhisperEngine
from voice_service.settings import Settings

EXT = {".webm", ".wav", ".mp3", ".ogg", ".m4a", ".mp4"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--beams", type=int, nargs="+", default=[1])
    ap.add_argument("--threads", type=int, nargs="+", default=[Settings().asr_threads])
    ap.add_argument("--repeat", type=int, default=3)
    args = ap.parse_args()
    files = []
    for p in map(Path, args.paths):
        files += sorted(f for f in p.rglob("*") if f.suffix in EXT) if p.is_dir() else [p]
    for threads in args.threads:
        for beam in args.beams:
            s = replace(Settings(), asr_threads=threads, asr_beam=beam)
            engine = FasterWhisperEngine(s)
            engine.warmup()
            times, exact, labelled = [], 0, 0
            for f in files:
                data = f.read_bytes()
                runs = [engine.transcribe(data) for _ in range(args.repeat)]
                times += [t.ms for t in runs]
                ref = f.with_suffix(".txt")
                if ref.exists():
                    labelled += 1
                    exact += rules.normalize(ref.read_text(encoding="utf-8")) == rules.normalize(runs[0].text)
                print("  %-40s %5.2f s -> %r (%s)" % (f.name, runs[0].audio["duration_s"], runs[0].text, runs[0].reason))
            print("modèle=%s threads=%d faisceau=%d : p50=%d ms max=%d ms (n=%d)%s" % (
                s.asr_model, threads, beam, statistics.median(times), max(times), len(times),
                " ; exact %d/%d" % (exact, labelled) if labelled else ""))


if __name__ == "__main__":
    main()
