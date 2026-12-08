"""Phrase -> commandes canoniques : règles, puis LLM, puis décision de faisabilité en Python."""
import json
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import rules
from .llm import LlmError
from .schema import InterpretResponse, LlmOutput, OutCommand, parse_llm_output

SYSTEM_PROMPT = (Path(__file__).parent / "prompts" / "system_fr.txt").read_text(encoding="utf-8")

USER_PREFIX = "Phrase :"       # fin de la partie fixe du prompt, lue une seule fois (cf. OllamaEngine)

SUBTASK_FR = {"ingredient": "apporter les ingrédients", "chop": "découper",
              "pot": "gérer la marmite", "serve": "servir"}

INGREDIENT_FR = {"onion": "les oignons", "tomato": "les tomates"}

MESSAGES = {
    "no_command": "Pas de consigne détectée.",
    "not_allowed": "Je ne peux pas prendre cette consigne dans cette partie.",
    "not_allowed_distal": "Je ne prends pas de consigne de recette dans cette partie.",
    "not_allowed_proximal": "Je ne prends pas de consigne d'étape dans cette partie.",
    "clarify": "Je n'ai pas compris quelle recette ou quelle étape tu veux.",
    "invalid_output": "Je n'ai pas réussi à interpréter la phrase, peux-tu reformuler ?",
    "timeout": "J'ai mis trop de temps à comprendre, peux-tu répéter plus simplement ?",
    "unavailable": "L'interprétation est indisponible. Utilise les boutons.",
    "empty": "Je n'ai rien entendu.",
    "disagreement": "Je ne suis pas sûr d'avoir compris, peux-tu reformuler ?",
}


def recipe_fr(ingredients):
    c = Counter(ingredients)
    parts = []
    if c["onion"]:
        parts.append("%d oignon%s" % (c["onion"], "s" if c["onion"] > 1 else ""))
    if c["tomato"]:
        parts.append("%d tomate%s" % (c["tomato"], "s" if c["tomato"] > 1 else ""))
    return " et ".join(parts)


def build_user_message(text):
    """Seule partie variable du prompt. Le contexte de jeu n'y figure pas : le LLM extrait, Python
    vérifie. La phrase est sérialisée en JSON et privée des marqueurs de gabarit : une donnée."""
    return USER_PREFIX + " " + json.dumps(text.replace("<|", "").replace("|>", ""), ensure_ascii=False)


def grounded(output, text):
    """Faux si le LLM a inventé : une recette alors que la phrase n'en nomme aucune, ou « le joueur
    s'en charge » alors qu'elle ne dit ni « je » ni « moi »."""
    norm = rules.normalize(text)
    if any(c.section == "distal" and c.action in ("set", "avoid") for c in output.commands):
        if not re.search(r"\b(oign|ogn|tomat|mixt)", norm):
            return False
    return (not any(c.action == "avoid" for c in output.commands)
            or bool(re.search(r"\b(je|j|moi|nous)\b", norm)))


def in_scope(commands, allowed):
    """(commandes gardées, message de refus ou None) selon les consignes permises.

    Une consigne hors périmètre fait tout refuser (tout ou rien), sauf un relâchement (« libre
    recette », « arrête de couper ») d'une section fermée : rien n'y est jamais en vigueur, il est
    ignoré. Ainsi « fais comme tu veux » relâche encore la seule section ouverte."""
    if allowed is None:
        return list(commands), None
    kept, dropped = [], None
    for c in commands:
        if c.action in allowed.get(c.section, ()):
            kept.append(c)
        elif c.action == "clear" and c.section not in allowed:
            dropped = c.section
        else:
            return [], MESSAGES["not_allowed_" + c.section if c.section not in allowed else "not_allowed"]
    if not kept and dropped:
        return [], MESSAGES["not_allowed_" + dropped]
    return kept, None


def resolve(output, context):
    """Tout ou rien : une commande infaisable fait rejeter l'ensemble, rien n'est appliqué."""
    if output.intent == "none":
        return InterpretResponse(status="no_command", reason="no_command", message=MESSAGES["no_command"])
    if output.intent == "clarify":
        return InterpretResponse(status="clarification_required", reason="clarify",
                                 message=MESSAGES["clarify"])

    def rejected(reason, message):
        return InterpretResponse(status="rejected", reason=reason, message=message)

    commands, refusal = in_scope(output.commands, context.allowed)
    if refusal:
        return rejected("not_allowed", refusal)
    resolved, said = [], []
    for c in commands:
        out = OutCommand(section=c.section, action=c.action)
        if c.action == "clear" and c.subtasks:
            stopped = [s for s in context.current_subtasks if s in c.subtasks]
            if not stopped:
                continue                          # « arrête de servir » : il ne le fait pas
            kept = [s for s in SUBTASK_FR if s in context.current_subtasks and s not in stopped]
            if kept:
                out.action, out.subtasks = "set", kept
                out.ingredients = sorted(context.current_ingredients) if "ingredient" in kept else []
            said.append("j'arrête de " + " et ".join(SUBTASK_FR[s] for s in stopped))
        elif c.action == "clear":
            said.append("recette libre" if c.section == "distal" else "étape libre")
        elif c.action == "other":
            said.append("je choisis une autre recette")
        elif c.section == "distal":
            wanted = ["onion"] * c.onions + ["tomato"] * c.tomatoes
            order = next((o for o in context.orders if Counter(o) == Counter(wanted)), None)
            if order is None:
                return rejected("recipe_not_ordered",
                                "La soupe %s n'est pas dans les commandes." % recipe_fr(wanted))
            # Ordre des ingrédients du jeu : celui que comparent les boutons.
            out.recipe = list(order)
            said.append(("soupe %s" if c.action == "set" else "je te laisse la soupe %s") % recipe_fr(order))
        else:
            missing = [t for t in c.subtasks if t not in context.subtasks]
            if missing:
                return rejected("subtask_unavailable",
                                "Personne ne peut %s dans cette partie." % SUBTASK_FR[missing[0]]
                                if c.action == "avoid" else
                                "Je ne peux pas %s dans cette partie." % SUBTASK_FR[missing[0]])
            if c.action == "avoid" and c.subtasks and set(context.subtasks) <= set(c.subtasks):
                return rejected("nothing_left", "Il ne me resterait plus rien à faire.")
            # Ordre du pipeline, pas celui de la phrase : résultat stable pour l'analyse.
            out.subtasks = [t for t in SUBTASK_FR if t in c.subtasks]
            out.ingredients = sorted(c.ingredients)
            parts = [SUBTASK_FR[t] for t in out.subtasks]
            names = " et ".join(INGREDIENT_FR[i] for i in out.ingredients)
            if c.action == "set":
                said.append(" et ".join(parts) + (" (%s)" % names if names else ""))
            else:
                said.append("je te laisse " + " et ".join(parts + ([names] if names else [])))
        resolved.append(out)
    if not resolved:
        return InterpretResponse(status="no_command", reason="no_command", message=MESSAGES["no_command"])
    return InterpretResponse(status="accepted", commands=resolved, reason="ok",
                             message="Compris : %s." % ", ".join(said))


def _ask(llm, text, timeout_s):
    """Réponse d'un modèle : {raw, metrics, output, error} ; ne lève pas."""
    answer = {"raw": None, "metrics": {}, "output": None, "error": None}
    try:
        answer["raw"], answer["metrics"] = llm.complete(SYSTEM_PROMPT, build_user_message(text), timeout_s)
        output = parse_llm_output(answer["raw"])
        answer["output"] = output if grounded(output, text) else LlmOutput(intent="clarify", commands=[])
    except (LlmError, ValueError) as exc:
        answer["error"] = exc
    return answer


def _failure(exc):
    if isinstance(exc, LlmError):
        reason = "timeout" if str(exc) == "timeout" else "unavailable"
    else:
        reason = "invalid_output"
    return InterpretResponse(status="error", reason=reason, message=MESSAGES[reason])


def _same(a, b):
    """Même effet sur le jeu : même statut et mêmes commandes, dans n'importe quel ordre."""
    key = lambda r: (r.status, sorted(json.dumps(c.model_dump(), sort_keys=True) for c in r.commands))
    return key(a) == key(b)


def interpret(text, context, llm, rules_first=True, timeout_s=None, confirm=None):
    """`confirm` : second modèle, facultatif. Une consigne que le premier veut appliquer ne l'est que
    si le second, interrogé en même temps, conduit exactement à la même ; sinon le joueur reformule.
    Ce qui n'applique rien (question, phrase floue, refus) n'a pas besoin de confirmation."""
    start = time.perf_counter()
    text = (text or "").strip()
    if not text:
        return InterpretResponse(status="no_command", reason="empty", message=MESSAGES["empty"])

    output = rules.match(text) if rules_first or rules.is_open_question(text) else None
    source, raw, confirm_raw, metrics = "rules", None, None, {}
    if output is not None:
        response = resolve(output, context)
    else:
        source = "llm"
        if confirm is None:
            main = _ask(llm, text, timeout_s)
        else:
            # En parallèle : la latence est celle du plus lent des deux, pas leur somme.
            with ThreadPoolExecutor(2) as pool:
                pending = pool.submit(_ask, confirm, text, timeout_s)
                main = _ask(llm, text, timeout_s)
                second = pending.result()
        raw, metrics = main["raw"], main["metrics"]
        response = _failure(main["error"]) if main["error"] else resolve(main["output"], context)
        if confirm is not None and response.status == "accepted":
            confirm_raw = second["raw"]
            metrics = {**metrics, **{"confirm_" + k: v for k, v in second["metrics"].items()}}
            if isinstance(second["error"], LlmError):
                response = _failure(second["error"])          # non confirmée : rien n'est appliqué
            elif second["error"] or not _same(response, resolve(second["output"], context)):
                response = InterpretResponse(status="clarification_required", reason="disagreement",
                                             message=MESSAGES["disagreement"])
    response.source = source
    response.llm_raw = raw
    response.confirm_raw = confirm_raw
    response.timings_ms = {"interpret": round((time.perf_counter() - start) * 1000), **metrics}
    return response
