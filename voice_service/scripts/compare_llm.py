"""Compare des LLM sur l'interprétation des consignes : exactitude d'abord, latence ensuite.

    python -m voice_service.scripts.compare_llm                        # candidats installés (llm.CANDIDATES)
    python -m voice_service.scripts.compare_llm qwen3.5:2b qwen3.5:4b --budget-ms 600
    python -m voice_service.scripts.compare_llm --sets fresh heldout --repeat 3

Pour chaque modèle : chargement et lecture de la partie fixe du prompt (comme au démarrage du service),
puis chaque phrase des jeux de référence est soumise au LLM SEUL, sans les règles. Le résultat du
pipeline réel (règles d'abord, LLM sinon) s'en déduit sans nouvel appel. Le prompt est le même pour
tous les modèles : ce script mesure, il ne règle rien.

Deux exactitudes :
  pipeline  = ce que vivra le participant (les règles traitent sans LLM les phrases simples) ;
  LLM seul  = solidité du modèle sur des formulations que les règles ne couvrent pas.
Faux accepté = consigne appliquée alors qu'elle diffère de la phrase : l'agent change de comportement
à tort. C'est le premier critère de classement ; une demande de reformulation ne coûte qu'un délai.

Sorties : tableau à l'écran ; dans --out, un rapport Markdown et le détail JSON (chaque phrase,
réponse brute, durée) pour vérification.

Lecture : une ou deux phrases d'écart sur ~120 ne sont pas une différence établie. golden_fr a servi
à régler le prompt (avec qwen3.5:4b) : fresh_fr et heldout_fr sont les plus parlants. Pour estimer
l'exactitude réelle, ajouter des phrases nouvelles (--file), jamais utilisées pour régler le prompt.
"""
import argparse
import json
import os
import platform
import statistics
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import httpx

from voice_service.interpreter import SYSTEM_PROMPT, USER_PREFIX, build_user_message, interpret
from voice_service.llm import CANDIDATES, LlmError, OllamaEngine, template_for
from voice_service.scripts.bench_llm import context_for, key, pct
from voice_service.settings import Settings

TESTS = Path(__file__).parent.parent / "tests"
SETS = {"golden": "golden_fr.jsonl", "fresh": "fresh_fr.jsonl", "heldout": "heldout_fr.jsonl"}
WARMUP = "Va couper."               # exemple du prompt : chauffe, hors statistiques


class Recorder:
    """Une seule requête par phrase, partagée entre les deux modes ; garde réponse et durées."""

    def __init__(self, engine, timeout_s):
        self.engine, self.timeout_s, self.memo = engine, timeout_s, {}

    def call(self, user):
        start = time.perf_counter()
        try:
            raw, metrics = self.engine.complete(SYSTEM_PROMPT, user, self.timeout_s)
            error = None
        except LlmError as exc:
            raw, metrics, error = None, {}, exc
        return raw, metrics, round((time.perf_counter() - start) * 1000), error

    def complete(self, system, user, timeout_s=None):
        if user not in self.memo:
            self.memo[user] = self.call(user)
        raw, metrics, _, error = self.memo[user]
        if error is not None:
            raise error
        return raw, metrics


def load_rows(names, extra_files, limit=None):
    """Phrases des jeux demandés ; `limit` : seulement les premières de chaque jeu (essai rapide)."""
    rows = []
    for name, path in [(n, TESTS / SETS[n]) for n in names] + [(Path(f).stem, Path(f)) for f in extra_files]:
        lines = [l for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
        rows += [{**json.loads(l), "set": name} for l in lines[:limit]]
    return rows


def judge(response, row):
    good = (response.status == row["status"]
            and key(c.model_dump() for c in response.commands) == key(row["commands"]))
    return {"ok": good, "false_accept": response.status == "accepted" and not good,
            "status": response.status, "reason": response.reason, "source": response.source,
            "commands": [c.model_dump(exclude_defaults=True) for c in response.commands]}


def system_info(url):
    info = {"machine": platform.machine(), "host": platform.node(), "cpus": os.cpu_count()}
    try:
        info["jetson"] = Path("/etc/nv_tegra_release").read_text().splitlines()[0].strip()
    except OSError:
        info["jetson"] = None
    try:
        info["ollama"] = httpx.get(url + "/api/version", timeout=3, trust_env=False).json().get("version")
    except (httpx.HTTPError, ValueError):
        info["ollama"] = None
    return info


def installed(url):
    """Modèles présents dans Ollama (délai large : Ollama peut être occupé à vérifier un téléchargement)."""
    names = set()
    for m in httpx.get(url + "/api/tags", timeout=60, trust_env=False).json().get("models", []):
        names |= {m.get("name"), m.get("name", "").removesuffix(":latest")}
    return names


def gpu_share(url, model):
    """Part du modèle chargée sur le GPU (1.0 = entièrement), None si inconnue."""
    try:
        for m in httpx.get(url + "/api/ps", timeout=3, trust_env=False).json().get("models", []):
            if m.get("name") in (model, model + ":latest") and m.get("size"):
                return round(m.get("size_vram", 0) / m["size"], 2)
    except (httpx.HTTPError, ValueError):
        pass
    return None


def run_model(model, rows, args, base):
    s = replace(base, llm_model=model, llm_template=args.template or template_for(model),
                llm_timeout_s=args.timeout)
    engine = OllamaEngine(s)
    print("%-20s chargement et lecture du prompt…" % model, flush=True)
    start = time.perf_counter()
    try:
        prime = engine.prime(SYSTEM_PROMPT, USER_PREFIX, args.prime_timeout)
    except LlmError as exc:
        print("%-20s ne se charge pas (%s) : ignoré" % (model, exc), flush=True)
        engine.unload()
        return None
    load_s = round(time.perf_counter() - start, 1)
    rec = Recorder(engine, args.timeout)
    rec.call(build_user_message(WARMUP))
    gpu = gpu_share(s.ollama_url, model)

    phrases, times, read_ms, out_tokens = [], [], [], []
    for i, row in enumerate(rows, 1):
        ctx = context_for(row)
        llm = judge(interpret(row["text"], ctx, rec, rules_first=False, timeout_s=args.timeout), row)
        pipe = judge(interpret(row["text"], ctx, rec, rules_first=True, timeout_s=args.timeout), row)
        user = build_user_message(row["text"])
        raw = ms = None
        if user in rec.memo:
            raw, metrics, ms, error = rec.memo[user]
            if error is None:
                times.append(ms)
                read_ms.append(metrics.get("prompt_ms") or 0)
                out_tokens.append(metrics.get("out_tokens") or 0)
                for _ in range(args.repeat - 1):         # latence seulement
                    extra = rec.call(user)
                    if extra[3] is None:
                        times.append(extra[2])
        phrases.append({"set": row["set"], "text": row["text"], "expected": {
            "status": row["status"], "commands": row["commands"]}, "raw": raw, "ms": ms,
            "llm_only": llm, "pipeline": pipe})
        print("\r%-20s %3d/%d phrases" % (model, i, len(rows)), end="", flush=True)
    print(flush=True)
    engine.unload()

    def tally(subset):
        return {"n": len(subset),
                "ok_pipe": sum(p["pipeline"]["ok"] for p in subset),
                "fa_pipe": sum(p["pipeline"]["false_accept"] for p in subset),
                "ok_llm": sum(p["llm_only"]["ok"] for p in subset),
                "fa_llm": sum(p["llm_only"]["false_accept"] for p in subset),
                "errors": sum(p["llm_only"]["status"] == "error" for p in subset),
                "by_rules": sum(p["pipeline"]["source"] == "rules" for p in subset)}
    sets = list(dict.fromkeys(p["set"] for p in phrases))
    # Ollama compte dans prompt_tokens le début mis en cache : seule la durée de lecture dit s'il a
    # été réutilisé. Lire la phrase seule doit coûter une petite fraction de la lecture du prompt entier.
    read_median = round(statistics.median(read_ms)) if read_ms else None
    full_read = prime.get("prompt_ms") or 0
    return {
        "model": model, "template": engine.template, "load_s": load_s, "gpu": gpu,
        "prime_tokens": prime.get("prompt_tokens"), "prime_read_ms": full_read,
        "read_ms_median": read_median,
        "cache_reused": None if read_median is None or not full_read else read_median < 0.3 * full_read,
        "latency_ms": {"p50": round(statistics.median(times)) if times else None,
                       "p90": pct(times, .9) if times else None, "max": max(times) if times else None,
                       "n": len(times)},
        "out_tokens_median": round(statistics.median(out_tokens)) if out_tokens else None,
        "total": tally(phrases), "by_set": {name: tally([p for p in phrases if p["set"] == name]) for name in sets},
        "phrases": phrases,
    }


def pareto(results):
    """Modèles qu'aucun autre ne bat à la fois en exactitude (pipeline) et en latence (p90)."""
    def better(a, b):
        ea, eb = a["total"]["n"] - a["total"]["ok_pipe"], b["total"]["n"] - b["total"]["ok_pipe"]
        la, lb = a["latency_ms"]["p90"], b["latency_ms"]["p90"]
        return ea <= eb and la <= lb and (ea < eb or la < lb)
    timed = [r for r in results if r["latency_ms"]["p90"] is not None]
    return [r["model"] for r in timed if not any(better(o, r) for o in timed if o is not r)]


def rank_key(r):
    t = r["total"]
    p90 = r["latency_ms"]["p90"]
    return (t["fa_pipe"], t["n"] - t["ok_pipe"], t["fa_llm"], t["n"] - t["ok_llm"],
            float("inf") if p90 is None else p90)


def recommend(results, budget_ms):
    timed = [r for r in results if r["latency_ms"]["p90"] is not None]
    if not timed:
        return None, "aucun modèle mesuré"
    fits = [r for r in timed if budget_ms is None or r["latency_ms"]["p90"] <= budget_ms]
    if not fits:
        best = min(timed, key=lambda r: r["latency_ms"]["p90"])
        return best["model"], "aucun modèle sous %d ms (p90) : le plus rapide est indiqué" % budget_ms
    best = min(fits, key=rank_key)
    why = "le moins de faux acceptés, puis d'erreurs (pipeline, puis LLM seul), puis le plus rapide"
    return best["model"], why + ("" if budget_ms is None else ", parmi les modèles sous %d ms (p90)" % budget_ms)


def outcome(phrase):
    """Effet sur le jeu d'une phrase (statut + commandes), indépendant de l'ordre des commandes."""
    r = phrase["pipeline"]
    return r["status"], sorted(json.dumps(c, sort_keys=True) for c in r["commands"])


def confirmation(primary, second):
    """`second` confirmant `primary` (interpreter.interpret, confirm=), simulé sur les réponses déjà
    mesurées : une consigne que `primary` applique n'est gardée que si `second` mène à la même ;
    sinon le joueur reformule. Latence : les deux modèles se partagent la machine, la somme de leurs
    durées est l'estimation prudente ; le maximum, la borne basse."""
    ok = fa = asked = 0
    both = []
    for pa, pb in zip(primary["phrases"], second["phrases"]):
        r = pa["pipeline"]
        llm = r["source"] == "llm"
        if llm and r["status"] == "accepted" and outcome(pa) != outcome(pb):
            asked += 1
            ok += pa["expected"]["status"] == "clarification_required"
        else:
            ok += r["ok"]
            fa += r["false_accept"]
        if llm and pa["ms"] is not None and pb["ms"] is not None:
            both.append((pa["ms"] + pb["ms"], max(pa["ms"], pb["ms"])))
    return {"primary": primary["model"], "confirm": second["model"], "n": len(primary["phrases"]),
            "ok": ok, "fa": fa, "asked": asked,
            "p90_sum": pct([a for a, _ in both], .9) if both else None,
            "p90_max": pct([b for _, b in both], .9) if both else None}


def confirmation_pairs(results, top=4):
    """Paires ordonnées parmi les `top` meilleurs modèles seuls, de la plus sûre à la moins sûre."""
    best = sorted(results, key=rank_key)[:top]
    pairs = [confirmation(a, b) for a in best for b in best if a is not b]
    return sorted(pairs, key=lambda c: (c["fa"], -c["ok"], float("inf") if c["p90_sum"] is None else c["p90_sum"]))


def fmt_pct(ok, n):
    return "%d/%d (%.1f %%)" % (ok, n, 100 * ok / n) if n else "-"


def report(results, info, args, choice):
    model, why = choice
    phrases = results[0]["phrases"]
    sets = ", ".join("%s %d" % (name, sum(p["set"] == name for p in phrases))
                     for name in dict.fromkeys(p["set"] for p in phrases))
    pairs = confirmation_pairs(results)
    lines = [
        "# Comparaison des LLM pour l'interprétation des consignes",
        "",
        "%s | machine : %s (%s, %s cœurs) | Jetson : %s | Ollama %s" % (
            datetime.now().strftime("%Y-%m-%d %H:%M"), info["host"], info["machine"], info["cpus"],
            info["jetson"] or "non", info["ollama"]),
        "",
        "Phrases : %s. Latence = appel LLM seul (hors transcription), %d mesure(s) par phrase. "
        "Budget p90 : %s." % (sets, int(args.repeat), "%d ms" % args.budget_ms if args.budget_ms else "aucun"),
        "",
        "| Modèle | Gabarit | Chargement | GPU | Pipeline correctes | faux acceptés | LLM seul correctes "
        "| faux acceptés | p50 | p90 | max | lecture phrase / prompt entier |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in sorted(results, key=rank_key):
        t, lat = r["total"], r["latency_ms"]
        lines.append("| %s%s | %s | %.0f s | %s | %s | %d | %s | %d | %s | %s | %s | %s |" % (
            r["model"], " ★" if r["model"] == model else "", r["template"], r["load_s"],
            "-" if r["gpu"] is None else "%d %%" % (100 * r["gpu"]),
            fmt_pct(t["ok_pipe"], t["n"]), t["fa_pipe"], fmt_pct(t["ok_llm"], t["n"]), t["fa_llm"],
            lat["p50"], lat["p90"], lat["max"], "%s / %s ms%s" % (
                r["read_ms_median"], r["prime_read_ms"], " ⚠ prompt relu" if r["cache_reused"] is False else "")))
    lines += ["", "★ Recommandé : **%s** (%s)." % (model, why) if model else "Aucune recommandation : %s." % why,
              "", "Front de Pareto (exactitude pipeline / p90) : %s." % ", ".join(pareto(results)), "",
              "« lecture phrase » doit rester une petite fraction de « prompt entier » (lu une seule fois "
              "au démarrage). ⚠ prompt relu : la partie fixe est relue à chaque phrase (gabarit inadapté "
              "au modèle) ; la latence en souffre, pas l'exactitude.", ""]
    if pairs:
        c = pairs[0]
        lines += ["Avec confirmation par un second modèle (VOICE_LLM_CONFIRM_MODEL), la paire la plus sûre est "
                  "**%s confirmé par %s** : %s justes, %d faux acceptés, %d reformulations demandées, "
                  "p90 estimé %s ms (somme des deux). Détail plus bas." % (
                      c["primary"], c["confirm"], fmt_pct(c["ok"], c["n"]), c["fa"], c["asked"], c["p90_sum"]), ""]
    lines += ["## Détail par jeu de phrases (pipeline / LLM seul)", "",
              "| Modèle | " + " | ".join(results[0]["by_set"]) + " |",
              "|---|" + "---|" * len(results[0]["by_set"])]
    for r in sorted(results, key=rank_key):
        lines.append("| %s | %s |" % (r["model"], " | ".join(
            "%d / %d sur %d" % (b["ok_pipe"], b["ok_llm"], b["n"]) for b in r["by_set"].values())))
    if pairs:
        lines += ["", "## Confirmation par un second modèle", "",
                  "Une consigne que le modèle principal veut appliquer ne l'est que si le second mène exactement à "
                  "la même ; sinon le joueur est invité à reformuler (rien n'est appliqué). Calcul fait sur les "
                  "réponses ci-dessus, sans nouvel appel. Latence : p90 de la somme des deux durées (estimation "
                  "prudente, les deux modèles se partagent la machine) et du maximum (borne basse).", "",
                  "| Principal | Confirmé par | Correctes | faux acceptés | reformulations | p90 somme | p90 max |",
                  "|---|---|---|---|---|---|---|"]
        for c in pairs:
            lines.append("| %s | %s | %s | %d | %d | %s | %s |" % (
                c["primary"], c["confirm"], fmt_pct(c["ok"], c["n"]), c["fa"], c["asked"], c["p90_sum"], c["p90_max"]))
    lines += ["", "## Écarts (pipeline réel)", ""]
    for r in sorted(results, key=rank_key):
        bad = [p for p in r["phrases"] if not p["pipeline"]["ok"]]
        lines.append("**%s** : %s" % (r["model"], "aucun" if not bad else "%d" % len(bad)))
        for p in bad:
            lines.append("- %s« %s » attendu %s %s, obtenu %s %s (%s) ← %s" % (
                "FAUX ACCEPTÉ " if p["pipeline"]["false_accept"] else "", p["text"], p["expected"]["status"],
                p["expected"]["commands"], p["pipeline"]["status"], p["pipeline"]["commands"],
                p["pipeline"]["reason"], p["raw"]))
        lines.append("")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("models", nargs="*", help="défaut : tous les candidats installés (llm.CANDIDATES)")
    ap.add_argument("--sets", nargs="+", choices=list(SETS), default=list(SETS))
    ap.add_argument("--file", nargs="*", default=[], help="jeux de phrases supplémentaires (même format JSONL)")
    ap.add_argument("--limit", type=int, default=None, help="N premières phrases de chaque jeu (essai rapide)")
    ap.add_argument("--budget-ms", type=int, default=None, help="latence p90 maximale admise pour la recommandation")
    ap.add_argument("--repeat", type=int, default=1, help="mesures de latence par phrase (exactitude : 1 seule)")
    ap.add_argument("--timeout", type=float, default=60, help="large : on mesure, on ne coupe pas")
    ap.add_argument("--prime-timeout", type=float, default=900)
    ap.add_argument("--template", choices=["chatml", "auto"], help="forcer un gabarit pour tous les modèles")
    ap.add_argument("--out", type=Path, default=Path("logs") / "comparaison_llm")
    ap.add_argument("--depuis", type=Path, help="refaire le rapport d'un .json déjà mesuré, sans rien mesurer")
    args = ap.parse_args()

    if args.depuis:
        data = json.loads(args.depuis.read_text(encoding="utf-8"))
        args.repeat = data["args"].get("repeat", 1)
        text = report(data["results"], data["info"], args, recommend(data["results"], args.budget_ms))
        path = args.depuis.with_suffix(".md")
        path.write_text(text, encoding="utf-8")
        print(text.split("\n## ")[0] + "\nRapport : %s" % path)
        return

    base = Settings()
    info = system_info(base.ollama_url)
    if info["ollama"] is None:
        raise SystemExit("Ollama ne répond pas sur %s (OLLAMA_URL)." % base.ollama_url)
    present = installed(base.ollama_url)
    wanted = args.models or list(CANDIDATES) + ([base.llm_model] if base.llm_model not in CANDIDATES else [])
    models = [m for m in wanted if m in present]
    for m in wanted:
        if m not in present:
            print("%-20s absent d'Ollama : ignoré (ollama pull %s)" % (m, m))
    rows = load_rows(args.sets, args.file, args.limit)
    print("%d phrases, %d modèle(s) ; Ollama %s sur %s" % (len(rows), len(models), info["ollama"], info["machine"]))

    args.out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    results = []
    for model in models:
        r = run_model(model, rows, args, base)
        if r is None:
            continue
        results.append(r)
        t, lat = r["total"], r["latency_ms"]
        print("%-20s pipeline %s, %d faux acceptés | LLM seul %s | p50 %s ms, p90 %s ms | GPU %s | chargement %.0f s"
              % (model, fmt_pct(t["ok_pipe"], t["n"]), t["fa_pipe"], fmt_pct(t["ok_llm"], t["n"]),
                 lat["p50"], lat["p90"], r["gpu"], r["load_s"]), flush=True)
        # Écrit après chaque modèle : un banc interrompu garde ce qui est mesuré.
        (args.out / ("comparaison_%s.json" % stamp)).write_text(
            json.dumps({"info": info, "args": {k: str(v) for k, v in vars(args).items()}, "results": results},
                       ensure_ascii=False, indent=1), encoding="utf-8")
    if not results:
        raise SystemExit("Aucun modèle mesuré.")
    choice = recommend(results, args.budget_ms)
    text = report(results, info, args, choice)
    path = args.out / ("comparaison_%s.md" % stamp)
    path.write_text(text, encoding="utf-8")
    print("\n" + text.split("\n## ")[0])
    print("Rapport : %s" % path)


if __name__ == "__main__":
    main()
