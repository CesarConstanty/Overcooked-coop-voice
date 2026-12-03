"""Exactitude et latence de l'interprétation sur le jeu de référence.

    python -m voice_service.scripts.bench_llm              # règles puis LLM (réglage de jeu)
    python -m voice_service.scripts.bench_llm --llm-only   # toutes les phrases au LLM
    python -m voice_service.scripts.bench_llm --rules-only # sans LLM (moteur factice)
    python -m voice_service.scripts.bench_llm --format-check 20   # le schéma est-il respecté ?

Seuil : >= 90 % de phrases correctes et 0 commande acceptée à tort.
"""
import argparse
import json
import statistics
from pathlib import Path

from voice_service.interpreter import SYSTEM_PROMPT, USER_PREFIX, build_user_message, interpret
from voice_service.llm import FakeLlm, LlmError, build_llm
from voice_service.schema import Context, parse_llm_output
from voice_service.settings import Settings

GOLDEN = Path(__file__).parent.parent / "tests" / "golden_fr.jsonl"
ORDERS = [["onion"], ["onion", "onion"], ["tomato"], ["onion", "tomato"], ["tomato", "tomato"], ["onion", "onion", "onion"],
          ["onion", "onion", "tomato"], ["onion", "tomato", "tomato"]]


def context_for(row):
    extra = row.get("context", {})
    subtasks = ["ingredient", "pot", "serve"] if extra.get("no_cut") else ["ingredient", "chop", "pot", "serve"]
    return Context(orders=ORDERS, subtasks=subtasks, current_subtasks=extra.get("current_subtasks", []))


def key(commands):
    """Forme comparable d'une liste de commandes (dict), indépendante de l'ordre."""
    return sorted(json.dumps([c["section"], c["action"], sorted(c.get("recipe") or []),
                              sorted(c.get("subtasks") or []), sorted(c.get("ingredients") or [])])
                  for c in commands)


def pct(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(q * len(values)))]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--llm-only", action="store_true")
    ap.add_argument("--rules-only", action="store_true")
    ap.add_argument("--format-check", type=int, default=0)
    ap.add_argument("--file", type=Path, default=GOLDEN,
                    help="heldout_fr.jsonl = évaluation : ne jamais ajuster règles ou prompt dessus")
    ap.add_argument("--timeout", type=float, default=120, help="large : on mesure, on ne coupe pas")
    args = ap.parse_args()
    s = Settings()
    rows = [json.loads(l) for l in args.file.read_text(encoding="utf-8").splitlines() if l]
    llm = FakeLlm(LlmError("unavailable")) if args.rules_only else build_llm(s)
    if not args.rules_only:
        print("amorce :", llm.prime(SYSTEM_PROMPT, USER_PREFIX, 600), flush=True)

    if args.format_check:
        bad = 0
        for row in rows[:: max(1, len(rows) // args.format_check)][:args.format_check]:
            raw, _ = llm.complete(SYSTEM_PROMPT, build_user_message(row["text"]), args.timeout)
            try:
                parse_llm_output(raw)
            except ValueError as exc:
                bad += 1
                print("HORS SCHÉMA", row["text"], "->", raw[:200], "|", exc)
        print("%s format=%s : %d/%d hors schéma" % (s.llm_model, s.llm_use_format, bad, args.format_check))
        return

    ok = false_accept = chat_accept = 0
    recorded = [0, 0]
    times, by_source = [], {"rules": [0, 0], "llm": [0, 0]}
    for row in rows:
        r = interpret(row["text"], context_for(row), llm, not args.llm_only, args.timeout)
        good = r.status == row["status"] and key(c.model_dump() for c in r.commands) == key(row["commands"])
        # Faux accepté : l'agent changerait de comportement autrement que demandé.
        wrong_accept = r.status == "accepted" and not good
        ok += good
        false_accept += wrong_accept
        chat_accept += wrong_accept and row["status"] == "no_command"
        if row["src"] == "recorded":
            recorded[0] += good
            recorded[1] += 1
        if r.source in by_source:
            by_source[r.source][0] += good
            by_source[r.source][1] += 1
        if r.source == "llm" and r.status != "error":
            times.append(r.timings_ms["interpret"])
        if not good:
            print("%s %-60s attendu %s %s | obtenu %s %s (%s) %s" % (
                "FAUX ACCEPTÉ" if wrong_accept else "écart       ", row["text"], row["status"], row["commands"],
                r.status, [c.model_dump(exclude_defaults=True) for c in r.commands], r.reason, r.llm_raw), flush=True)
    print("\nmodèle=%s format=%s règles=%s" % (s.llm_model, s.llm_use_format, not args.llm_only))
    print("exactitude %d/%d = %.0f %% ; faux acceptés %d dont %d sur question/discussion ; "
          "par source (bons/total) %s" % (ok, len(rows), 100 * ok / len(rows), false_accept, chat_accept, by_source))
    print("dont phrases enregistrées : %d/%d" % tuple(recorded))
    if times:
        print("latence LLM ms : p50=%d p90=%d max=%d (n=%d)"
              % (statistics.median(times), pct(times, .9), max(times), len(times)))


if __name__ == "__main__":
    main()
