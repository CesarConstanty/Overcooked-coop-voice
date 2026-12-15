"""Latence (et exactitude si transcriptions fournies) de l'ASR sur des fichiers audio.

    python -m voice_service.scripts.bench_asr dossier_ou_fichiers... [--beams 1 5] [--threads 2 3 4]
        [--windows 8 0] [--ref-from-name] [--device cuda --compute float16]

À côté de `x.webm`, un fichier `x.txt` contenant la phrase dite active la comparaison ; avec
--ref-from-name, à défaut de `x.txt`, le nom du fichier sert de phrase de référence.
--windows : fenêtres d'encodeur comparées (VOICE_ASR_WINDOW_S ; 0 = 30 s d'origine). Les
transcriptions qui diffèrent de la première fenêtre sont listées à la fin.
"""
import argparse
import statistics
from dataclasses import replace
from pathlib import Path

from voice_service import rules
from voice_service.asr import FasterWhisperEngine
from voice_service.settings import Settings

EXT = {".webm", ".wav", ".mp3", ".ogg", ".m4a", ".mp4"}
STAGES = ("decode", "vad", "features", "encode", "generate", "whisper")


def reference(f, from_name):
    ref = f.with_suffix(".txt")
    if ref.exists():
        return ref.read_text(encoding="utf-8")
    return f.stem if from_name else None


def percentile(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(round(q * (len(values) - 1))))]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--beams", type=int, nargs="+", default=[1])
    ap.add_argument("--threads", type=int, nargs="+", default=[Settings().asr_threads])
    ap.add_argument("--windows", type=float, nargs="+", default=[Settings().asr_window_s])
    ap.add_argument("--tokens-per-s", type=float, default=Settings().asr_tokens_per_s)
    ap.add_argument("--device", default=Settings().asr_device, help="cpu | cuda (CTranslate2 compilé avec CUDA)")
    ap.add_argument("--compute", default=Settings().asr_compute, help="int8 | float32 | float16 | int8_float16")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--ref-from-name", action="store_true")
    ap.add_argument("--quiet", action="store_true", help="résumé seulement, une ligne par réglage")
    args = ap.parse_args()
    files = []
    for p in map(Path, args.paths):
        files += sorted(f for f in p.rglob("*") if f.suffix in EXT) if p.is_dir() else [p]
    texts = {}                       # réglage -> {fichier: texte}
    for threads in args.threads:
        for beam in args.beams:
            for window in args.windows:
                s = replace(Settings(), asr_threads=threads, asr_beam=beam, asr_window_s=window,
                            asr_tokens_per_s=args.tokens_per_s, asr_device=args.device, asr_compute=args.compute)
                engine = FasterWhisperEngine(s)
                engine.warmup()
                key = (threads, beam, window)
                texts[key] = {}
                times, stages, paths, rates = [], {}, {}, []
                exact = labelled = 0
                for f in files:
                    data = f.read_bytes()
                    runs = [engine.transcribe(data) for _ in range(args.repeat)]
                    times += [t.ms for t in runs]
                    for t in runs:
                        for name, ms in t.timings_ms.items():
                            stages.setdefault(name, []).append(ms)
                    first = runs[0]
                    paths[first.path] = paths.get(first.path, 0) + 1
                    tokens = sum(seg.get("tokens", 0) for seg in first.segments)
                    if first.speech_s:
                        rates.append(tokens / first.speech_s)
                    texts[key][f] = first.text
                    ref = reference(f, args.ref_from_name)
                    if ref is not None:
                        labelled += 1
                        exact += rules.normalize(ref) == rules.normalize(first.text)
                    if not args.quiet:
                        print("  %-55s %5.2f s parole=%-5s %5d ms -> %r (%s, %s)" % (
                            f.name[:55], first.audio["duration_s"], first.speech_s, statistics.median(t.ms for t in runs),
                            first.text, first.reason, first.path))
                print("modèle=%s %s/%s threads=%d faisceau=%d fenêtre=%s : p50=%d ms p90=%d ms max=%d ms (n=%d)%s" % (
                    Path(s.asr_model).name, s.asr_device, s.asr_compute, threads, beam,
                    ("%g s" % engine.window_s) if engine.window_s else "30 s",
                    statistics.median(times), percentile(times, 0.9), max(times), len(times),
                    " ; exact %d/%d" % (exact, labelled) if labelled else ""))
                if not args.quiet:
                    print("    étapes (médiane ms) : " + ", ".join(
                        "%s %.0f" % (n, statistics.median(stages[n])) for n in STAGES if n in stages))
                    print("    chemins : %s ; jetons par seconde de parole : max %.1f" % (
                        ", ".join("%s %d" % kv for kv in sorted(paths.items(), key=str)), max(rates, default=0)))
    keys = list(texts)
    for key in keys[1:]:
        diffs = [(f, texts[keys[0]][f], texts[key][f]) for f in files if texts[keys[0]][f] != texts[key][f]]
        if diffs:
            print("Différences %s -> %s (threads, faisceau, fenêtre) :" % (keys[0], key))
            for f, a, b in diffs:
                print("  %s\n    %r\n    %r" % (f.name, a, b))


if __name__ == "__main__":
    main()
