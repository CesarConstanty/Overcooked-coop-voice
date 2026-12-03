"""Diagnostic d'un enregistrement avant transcription : durée, niveau, crête, saturation.

    python -m voice_service.scripts.diag_audio fichier.webm
"""
import sys
from pathlib import Path

from voice_service.asr import SILENCE_RMS, audio_stats, decode


def main(path):
    st = audio_stats(decode(Path(path).read_bytes()))
    print(st)
    if st["rms"] < SILENCE_RMS:
        print("SILENCE : mauvais micro sélectionné, micro coupé ou gain trop faible.")
    elif st["clipped"] > 0.001:
        print("SATURATION : baisser le gain d'entrée ou s'éloigner du micro.")
    elif st["rms"] < 0.01:
        print("NIVEAU FAIBLE : parler plus près ou augmenter le gain.")
    else:
        print("Niveau correct.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
