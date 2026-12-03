"""Filtre de règles : traite SANS LLM les phrases simples et sans ambiguïté.

Volontairement prudent : toute phrase contenant un mot hors vocabulaire, une négation, une
question, une alternative, un « je » / « on » ou plusieurs intentions renvoie None et part au LLM :
les conventions de communication (qui fait quoi) se règlent dans le prompt, pas ici. Un faux « je ne
sais pas » coûte quelques secondes ; une fausse commande fausse l'essai.
"""
import re
import unicodedata

from .schema import Command, LlmOutput

NUMBERS = {"un": 1, "une": 1, "1": 1, "deux": 2, "2": 2, "trois": 3, "3": 3}
ONION = {"oignon", "oignons"}
TOMATO = {"tomate", "tomates"}
RECIPE_NOUNS = {"soupe", "recette"}
# Lexique fixé avec le chercheur (aligné sur Small / pluriel / Big du tutoriel).
SMALL, BIG, MIXED = {"petite"}, {"grande"}, {"mixte"}

# Mots qui suffisent à désigner une famille de sous-tâche.
CHOP_VERBS = {"decoupe", "decouper", "coupe", "couper"}
SERVE_VERBS = {"sers", "servir"}
SERVE_NOUNS = {"assiette", "assiettes", "service"}
POT_VERBS = {"remplis", "remplir"}
POT_NOUNS = {"marmite", "marmites", "casserole"}
INGREDIENT_NOUNS = {"ingredient", "ingredients"}

# Verbes d'ordre (impératif / infinitif). Les conjugaisons déclaratives (« je sers »,
# « tu fais ») n'y sont pas : leur sujet, hors vocabulaire, renvoie au LLM.
RECIPE_VERBS = {"fais", "prepare", "cuisine", "vise", "continue", "continuez"}
FOCUS_VERBS = {"occupe", "concentre"}
FETCH_VERBS = {"cherche", "chercher", "prends", "amene", "apporte", "va"}

FILLERS = {
    "la", "le", "les", "l", "de", "des", "du", "d", "au", "aux", "et", "avec", "dans",
    "sur", "toi", "maintenant", "stp", "ok", "euh", "bon", "alors", "donc", "puis",
    "pour", "moment", "un", "une",
}
# Absents à dessein : « il » (« il coupe » décrit, n'ordonne pas) et le verbe « a » (« la soupe
# a un oignon »). « s'il te plaît » et la préposition « à » sont retirés par normalize().

VOCABULARY = (set(NUMBERS) | ONION | TOMATO | RECIPE_NOUNS | CHOP_VERBS | SERVE_VERBS
              | SERVE_NOUNS | POT_VERBS | POT_NOUNS | INGREDIENT_NOUNS | RECIPE_VERBS
              | FOCUS_VERBS | FETCH_VERBS | FILLERS | SMALL | BIG | MIXED)

# Relâchement explicite des deux consignes (phrases complètes uniquement).
CLEAR_PHRASES = {
    "fais comme tu veux", "fais ce que tu veux", "fais comme tu le sens",
    "annule ma consigne", "annule la consigne", "annule mes consignes", "annule les consignes",
    "oublie ma consigne", "oublie la consigne", "oublie mes consignes", "oublie les consignes",
}


def normalize(text):
    """Minuscules, sans accents ni ponctuation, sans formule de politesse ni préposition « à »."""
    text = unicodedata.normalize("NFC", text.lower()).replace("’", "'")
    text = re.sub(r"\bs'il (te|vous) pla[iî]t\b", " ", text)
    text = re.sub(r"\bà\b", " ", text)
    text = unicodedata.normalize("NFD", text)
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", text.replace("œ", "oe")).strip()


def _command(section, **kw):
    base = {"section": section, "action": "set", "onions": 0, "tomatoes": 0, "subtasks": [], "ingredients": []}
    base.update(kw)
    return Command(**base)


def _named_recipe(tokens):
    """(oignons, tomates) d'un nom de recette du lexique, None si hors lexique ou contradictoire.

    petite = 1, grande = 3, « aux oignons » / « aux tomates » = 2, mixte = 1+1, « mixte aux
    oignons » = 2+1, « mixte aux tomates » = 1+2.
    """
    present = set(tokens)
    sizes = [size for size, words in ((1, SMALL), (3, BIG)) if present & words]
    ingredients = [(i, t) for i, t in enumerate(tokens) if t in ONION | TOMATO]
    if any(tokens[i - 1] in NUMBERS for i, _ in ingredients if i) or len(ingredients) > 1:
        return None
    plural = bool(ingredients) and ingredients[0][1].endswith("s")
    if plural and tokens[ingredients[0][0] - 1] != "aux":
        return None
    onion = bool(ingredients) and ingredients[0][1] in ONION
    if present & MIXED:
        if sizes or (ingredients and not plural):
            return None
        return (1, 1) if not ingredients else (2, 1) if onion else (1, 2)
    if not ingredients or len(sizes) > 1 or (sizes == [1] and plural):
        return None
    if not sizes and not plural:
        return None                       # « soupe à l'oignon » : combien ?
    n = sizes[0] if sizes else 2
    return (n, 0) if onion else (0, n)


def _count_ingredients(tokens):
    """(oignons, tomates) si le compte est explicite, sinon None.

    Explicite = chaque ingrédient précédé d'un nombre, ou énumération nue d'au moins deux
    ingrédients (« soupe oignon tomate »). « soupe à l'oignon » ou « soupe tomate » ne disent
    pas combien : None.
    """
    onions = tomatoes = mentions = 0
    all_numbered = True
    for i, token in enumerate(tokens):
        if token not in ONION and token not in TOMATO:
            # Un « deux »/« trois » qui ne compte pas un ingrédient est ambigu.
            following = tokens[i + 1] if i + 1 < len(tokens) else ""
            if NUMBERS.get(token, 0) > 1 and following not in ONION | TOMATO:
                return None
            continue
        previous = tokens[i - 1] if i else ""
        numbered = previous in NUMBERS
        if not numbered:
            all_numbered = False
            if token.endswith("s") or previous in {"l", "la", "le", "les", "des", "du", "aux", "au", "de", "d"}:
                return None
        n = NUMBERS.get(previous, 1)
        mentions += 1
        if token in ONION:
            onions += n
        else:
            tomatoes += n
    if mentions == 0 or (mentions == 1 and not all_numbered) or not 1 <= onions + tomatoes <= 3:
        return None
    return onions, tomatoes


def is_open_question(text):
    """Question ouverte : jamais un ordre, quoi qu'en dise le LLM. Les demandes sous forme de
    question fermée (« tu peux... ? ») n'en sont pas. « quand » est exclu (« quand tu as fini, sers »)."""
    if re.match(r"\W*où\b", text.lower()):
        return True
    return bool(re.match(r"((euh|bon|mais|et|alors|dis|donc) )*"
                         r"(pourquoi|combien|comment|quel|quelle|quels|quelles|qu est ce|c est quoi|c est quel)\b",
                         normalize(text)))


def match(text):
    """LlmOutput si la phrase est une commande simple et certaine, sinon None (→ LLM)."""
    if is_open_question(text):
        return LlmOutput(intent="none", commands=[])
    if "?" in text:
        return None
    norm = normalize(text)
    if norm in CLEAR_PHRASES:
        return LlmOutput(intent="command", commands=[
            _command("distal", action="clear"), _command("proximal", action="clear")])

    tokens = norm.split()
    if not tokens or any(t not in VOCABULARY for t in tokens):
        return None
    present = set(tokens)
    has_ingredient = bool(present & (ONION | TOMATO))
    has_recipe_verb = bool(present & RECIPE_VERBS)
    has_recipe_name = bool(present & (SMALL | BIG | MIXED))

    families = set()
    if present & CHOP_VERBS:
        families.add("chop")
    if present & SERVE_VERBS or (present & SERVE_NOUNS and present & (FOCUS_VERBS | FETCH_VERBS)):
        families.add("serve")
    if present & POT_VERBS or (present & POT_NOUNS and present & FOCUS_VERBS):
        families.add("pot")
    if present & INGREDIENT_NOUNS and present & (FETCH_VERBS | FOCUS_VERBS) and "chop" not in families:
        families.add("ingredient")

    if families:
        # Recette ET sous-tâche, ou plusieurs sous-tâches : au LLM.
        if len(families) > 1 or has_recipe_verb or has_recipe_name:
            return None
        family = next(iter(families))
        if family == "chop":
            # Les ingrédients sont l'objet de la découpe, sauf si une soupe est nommée.
            if present & (RECIPE_NOUNS | POT_NOUNS | SERVE_NOUNS | FETCH_VERBS):
                return None
        elif has_ingredient:
            return None
        elif present & POT_NOUNS and family != "pot":
            return None
        elif present & SERVE_NOUNS and family != "serve":
            return None
        elif present & INGREDIENT_NOUNS and family != "ingredient":
            return None
        return LlmOutput(intent="command", commands=[_command("proximal", subtasks=[family])])

    # Recette : nommée (« soupe », « recette ») ou demandée par un verbe de préparation.
    if (has_ingredient or present & MIXED) and (present & RECIPE_NOUNS or has_recipe_verb):
        if present & (FETCH_VERBS | POT_NOUNS | SERVE_NOUNS | INGREDIENT_NOUNS):
            return None
        counts = _named_recipe(tokens)
        if counts is None and not has_recipe_name:
            counts = _count_ingredients(tokens)
        if counts is None:
            return None
        return LlmOutput(intent="command", commands=[
            _command("distal", onions=counts[0], tomatoes=counts[1])])
    return None
