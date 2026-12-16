"""Contrats du service vocal.

`LlmOutput` décrit ce que le LLM a le droit de produire : une EXTRACTION de ce qui a été dit,
jamais une décision. La faisabilité (recette commandée, sous-tâche disponible) est tranchée en
Python, ici (`interpreter`) puis de nouveau dans le jeu, juste avant application.
"""
import json
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

Subtask = Literal["ingredient", "chop", "pot", "serve"]
Ingredient = Literal["onion", "tomato"]
Section = Literal["distal", "proximal"]
Action = Literal["set", "avoid", "other", "clear"]
MAX_INGREDIENTS = 3


class _Strict(BaseModel):
    # extra="forbid" : un champ inventé invalide toute la réponse. strict : pas de conversion
    # silencieuse ("2" -> 2, 1 -> True).
    model_config = ConfigDict(extra="forbid", strict=True)


class Command(_Strict):
    """Primitive générale adressée à l'agent.

    distal   : recette à viser (set) ou à laisser au joueur (avoid), par nombre d'ingrédients.
    proximal : étapes à faire (set) ou laissées au joueur (avoid). `ingredients` restreint la
               recherche d'ingrédients : seulement ceux-là (set) ou pas ceux-là (avoid).
    other    : recette libre, sauf celle sur laquelle l'agent travaille (que seul le jeu connaît).
    clear    : relâche tout ce qui vaut pour la section (set et avoid), ou seulement `subtasks`.
    """
    section: Literal["distal", "proximal"]
    action: Literal["set", "avoid", "other", "clear"]
    onions: int = Field(ge=0, le=MAX_INGREDIENTS)
    tomatoes: int = Field(ge=0, le=MAX_INGREDIENTS)
    subtasks: List[Subtask] = Field(max_length=4)
    ingredients: List[Ingredient] = Field(max_length=2)

    @model_validator(mode="after")
    def _coherent(self):
        for values in (self.subtasks, self.ingredients):
            if len(values) != len(set(values)):
                raise ValueError("valeur répétée")
        recipe = self.onions + self.tomatoes
        steps = bool(self.subtasks or self.ingredients)
        if self.action == "clear":
            # « arrête de servir » : étapes à abandonner si elles sont en cours ; sinon tout.
            if recipe or self.ingredients or (self.section == "distal" and steps):
                raise ValueError("« clear » ne porte que des étapes proximales")
        elif self.action == "other":
            if self.section != "distal" or recipe or steps:
                raise ValueError("« other » ne porte que sur la recette, sans valeur")
        elif self.section == "distal":
            if steps:
                raise ValueError("une commande distale ne porte pas d'étape")
            if not 1 <= recipe <= MAX_INGREDIENTS:
                raise ValueError("une recette compte 1 à 3 ingrédients")
        else:
            if recipe:
                raise ValueError("une commande proximale ne porte pas de recette")
            if not steps:
                raise ValueError("étape manquante")
            if self.ingredients and self.action == "set" and "ingredient" not in self.subtasks:
                raise ValueError("un ingrédient précis suppose l'étape « ingredient »")
            if self.ingredients and self.action == "avoid" and "ingredient" in self.subtasks:
                raise ValueError("étape « ingredient » et ingrédient précis à la fois")
        return self


class LlmOutput(_Strict):
    intent: Literal["command", "none", "clarify"]
    commands: List[Command] = Field(max_length=3)

    @model_validator(mode="after")
    def _coherent(self):
        if self.intent == "command" and not self.commands:
            raise ValueError("intent=command sans commande")
        if self.intent != "command" and self.commands:
            raise ValueError("commande présente sans intent=command")
        keys = [(c.section, c.action) for c in self.commands]
        if len(keys) != len(set(keys)):
            raise ValueError("commande en double pour une section")
        for section, action in keys:
            if action in ("clear", "other") and sum(k[0] == section for k in keys) > 1:
                raise ValueError("« clear » ou « other » mêlé à une autre commande de la section")
        return self


# Codes courts : ce que le LLM écrit réellement. La génération domine la latence sur CPU
# (environ 150 ms par jeton) ; ["faire 2o1t"] en coûte 4 fois moins que l'objet JSON complet.
STEP_CODES = {"apporter": "ingredient", "couper": "chop", "cuire": "pot", "servir": "serve"}
INGREDIENT_CODES = {"oignon": "onion", "tomate": "tomato"}
RECIPE_CODES = {("%do" % o if o else "") + ("%dt" % t if t else ""): (o, t)
                for o in range(MAX_INGREDIENTS + 1) for t in range(MAX_INGREDIENTS + 1)
                if 1 <= o + t <= MAX_INGREDIENTS}
NOTHING, UNCLEAR, OTHER = "rien", "flou", "faire autre"
CODES = (
    [NOTHING, UNCLEAR, OTHER, "libre recette", "libre etape"]
    + ["%s %s" % (verb, what) for verb in ("faire", "laisser")
       for what in list(RECIPE_CODES) + list(STEP_CODES)]
    + ["faire apporter %s" % i for i in INGREDIENT_CODES]
    + ["laisser %s" % i for i in INGREDIENT_CODES]
    + ["arreter %s" % s for s in STEP_CODES])
MAX_CODES = 4


def parse_llm_output(raw: str) -> LlmOutput:
    """Traduit les codes du LLM en commandes. Lève ValueError pour TOUTE non-conformité.

    Aucune réparation, hormis la fusion des doublons exacts : une sortie entourée de texte, un code
    inconnu ou contradictoire est rejeté, l'appelant n'applique alors rien.
    """
    try:
        codes = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("sortie LLM non JSON") from exc
    if not isinstance(codes, list) or not 1 <= len(codes) <= MAX_CODES:
        raise ValueError("sortie LLM hors schéma : liste de 1 à %d codes attendue" % MAX_CODES)
    if not all(isinstance(c, str) and c in CODES for c in codes):
        raise ValueError("sortie LLM hors schéma : code inconnu")
    codes = list(dict.fromkeys(codes))           # consigne dite deux fois : une seule demande
    if codes in ([NOTHING], [UNCLEAR]):
        return LlmOutput(intent="none" if codes == [NOTHING] else "clarify", commands=[])

    commands = []
    steps = {}                                   # une commande proximale par action

    def proximal(action):
        if action not in steps:
            steps[action] = dict(section="proximal", action=action, onions=0, tomatoes=0,
                                 subtasks=[], ingredients=[])
            commands.append(steps[action])
        return steps[action]

    # « arrête de couper et va servir », « change de recette, fais... » : la nouvelle demande
    # remplace déjà l'ancienne, l'abandon est redondant.
    wanted = [c.split()[1] for c in codes if c.startswith("faire ")]
    if any(w in STEP_CODES for w in wanted):
        codes = [c for c in codes if not c.startswith("arreter ") or c.split()[1] in wanted]
    if any(w in RECIPE_CODES for w in wanted):
        codes = [c for c in codes if c not in ("libre recette", OTHER)]
    if OTHER in codes:
        # Nouvelle recette choisie par l'agent : l'étape est libérée, sauf si la phrase en donne une.
        codes = [c for c in codes if c not in ("libre recette", "libre etape")]
        commands.append(dict(section="distal", action="other", onions=0, tomatoes=0, subtasks=[], ingredients=[]))
        if not any(w in STEP_CODES for w in wanted) and not any(c.startswith("arreter ") for c in codes):
            proximal("clear")
        codes = [c for c in codes if c != OTHER]
    for code in codes:
        verb, _, what = code.partition(" ")
        action = {"faire": "set", "laisser": "avoid", "arreter": "clear", "libre": "clear"}.get(verb)
        if action is None:
            raise ValueError("« %s » mêlé à une commande" % verb)
        if what in RECIPE_CODES or what == "recette":
            onions, tomatoes = RECIPE_CODES.get(what, (0, 0))
            commands.append(dict(section="distal", action=action, onions=onions, tomatoes=tomatoes,
                                 subtasks=[], ingredients=[]))
            continue
        command = proximal(action)
        step, _, ingredient = what.partition(" ")
        if step in INGREDIENT_CODES:             # « laisser tomate »
            command["ingredients"].append(INGREDIENT_CODES[step])
        elif step in STEP_CODES:
            if ingredient:
                command["ingredients"].append(INGREDIENT_CODES[ingredient])
            if not (ingredient and "ingredient" in command["subtasks"]):
                command["subtasks"].append(STEP_CODES[step])
    if "faire apporter" in codes and any(c.startswith("faire apporter ") for c in codes):
        raise ValueError("« apporter » avec et sans précision")
    if "libre etape" in codes and any(c.startswith("arreter") for c in codes):
        raise ValueError("« libre etape » mêlé à « arreter »")
    try:
        return LlmOutput.model_validate({"intent": "command", "commands": commands})
    except ValidationError as exc:
        raise ValueError("sortie LLM incohérente : %s" % exc.errors()[0]["msg"]) from exc


def llm_json_schema() -> dict:
    """Schéma passé au moteur : le décodage ne peut produire que des codes connus."""
    return {"type": "array", "minItems": 1, "maxItems": MAX_CODES,
            "items": {"type": "string", "enum": CODES}}


class Context(BaseModel):
    """État de jeu utile à l'interprétation, envoyé par le jeu au moment de l'appel."""
    model_config = ConfigDict(extra="forbid")
    orders: List[List[Ingredient]] = Field(default_factory=list, max_length=50)
    subtasks: List[Subtask] = Field(default_factory=list)
    current_recipe: Optional[List[Ingredient]] = None
    current_subtasks: List[Subtask] = Field(default_factory=list)
    current_ingredients: List[Ingredient] = Field(default_factory=list)
    # Consignes que le joueur peut donner ({section: [actions]}, config « player_commands » du jeu).
    # None = toutes. Le prompt ne change pas : le LLM reconnaît tout, Python refuse le reste.
    allowed: Optional[Dict[Section, List[Action]]] = None


class InterpretRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str
    context: Context
    rules_first: bool = True


class StreamChunk(BaseModel):
    """Morceau d'enregistrement en cours (stream.py) : PCM 16 bits 16 kHz en base64, contexte de jeu
    au moment de l'envoi (pour interpréter dès la fin de la parole)."""
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,80}$")
    offset: int = Field(ge=0)
    pcm: str = Field(max_length=200_000)
    context: Context
    rules_first: bool = True


class StreamId(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,80}$")


class OutCommand(BaseModel):
    """Commande canonique vérifiée. Une recette (set) ou une étape unique (set) équivaut
    exactement à un clic sur le bouton correspondant."""
    section: Literal["distal", "proximal"]
    action: Literal["set", "avoid", "other", "clear"]
    recipe: Optional[List[Ingredient]] = None
    subtasks: List[Subtask] = Field(default_factory=list)
    ingredients: List[Ingredient] = Field(default_factory=list)


class InterpretResponse(BaseModel):
    status: Literal["accepted", "clarification_required", "rejected", "no_command", "error"]
    commands: List[OutCommand] = Field(default_factory=list)
    reason: str = ""
    message: str = ""
    source: Literal["rules", "llm", "none"] = "none"
    llm_raw: Optional[str] = None
    llm_model: Optional[str] = None      # modèle interrogé pour cette phrase (None : règles seules)
    # Second modèle (VOICE_LLM_CONFIRM_MODEL), renseigné quand il a dû confirmer une consigne.
    confirm_raw: Optional[str] = None
    confirm_model: Optional[str] = None
    timings_ms: dict = Field(default_factory=dict)
    # Détail de la décision (règles, prompts, sorties brutes de chaque modèle), pour l'archive vocale.
    trace: dict = Field(default_factory=dict)
