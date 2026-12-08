"""[COMM JOUEUR→IA] Consignes du joueur en vigueur pendant un essai (boutons et voix).

Une seule source de vérité : chaque commande met à jour ces consignes, puis `compile()` les
traduit en primitives lues par l'agent (`forced_recipe`, `forced_subtask`, `forced_subtasks`,
`only_ingredients`, `avoided_recipes`, `reserved_recipes`). Un clic sur un bouton produit exactement les mêmes
valeurs qu'avant l'ajout de la voix.
"""
from collections import Counter

SUBTASKS = ("ingredient", "chop", "pot", "serve")      # ordre du pipeline
INGREDIENTS = ("onion", "tomato")
MAX_INGREDIENTS = 3

# Consignes que le joueur peut donner (clé de config « player_commands ») : section -> actions
# acceptées. Boutons et voix suivent cette table ; l'agent et les prompts n'en dépendent pas.
# Ajouter un mode = ajouter une entrée (ex. sans « avoid » : le joueur ne peut pas se réserver une tâche).
DISTAL_ACTIONS = ("set", "avoid", "other", "clear")
PROXIMAL_ACTIONS = ("set", "avoid", "clear")
COMMAND_SCOPES = {
    "all": {"distal": DISTAL_ACTIONS, "proximal": PROXIMAL_ACTIONS},
    "distal": {"distal": DISTAL_ACTIONS},
    "proximal": {"proximal": PROXIMAL_ACTIONS},
}
DEFAULT_SCOPE = "all"


def command_scope_name(config):
    """Nom du mode de la config (défaut : tout). Lève ValueError si le mode est inconnu."""
    name = (config or {}).get("player_commands", DEFAULT_SCOPE)
    if name not in COMMAND_SCOPES:
        raise ValueError("player_commands inconnu : %r (valeurs possibles : %s)"
                         % (name, ", ".join(COMMAND_SCOPES)))
    return name


def command_scope(config):
    """{section: [actions]} acceptées pour cette config."""
    return {section: list(actions) for section, actions in COMMAND_SCOPES[command_scope_name(config)].items()}


def available_subtasks(cutting_enabled):
    return [s for s in SUBTASKS if cutting_enabled or s != "chop"]


def check_command(command, orders, available, scope=None):
    """Code d'erreur si la commande est invalide, hors du périmètre ou infaisable, sinon None.

    `orders` : recettes commandées (listes d'ingrédients), ou None pour ne pas vérifier.
    `scope` : {section: [actions]} acceptées (cf. `command_scope`), ou None pour tout accepter.
    Hors périmètre prime sur infaisable : le joueur apprend que la consigne n'existe pas ici."""
    error = _check_command(command, orders, available)
    if (error != "invalid" and scope is not None
            and command["action"] not in scope.get(command["section"], ())):
        return "not_allowed"
    return error


def _check_command(command, orders, available):
    if not isinstance(command, dict):
        return "invalid"
    section, action = command.get("section"), command.get("action")
    recipe, subtasks = command.get("recipe"), command.get("subtasks") or []
    ingredients = command.get("ingredients") or []
    if section == "distal" and action in ("other", "clear"):
        return None if not (recipe or subtasks or ingredients) else "invalid"
    if section == "distal" and action in ("set", "avoid"):
        if (not isinstance(recipe, (list, tuple)) or not 1 <= len(recipe) <= MAX_INGREDIENTS
                or any(i not in INGREDIENTS for i in recipe) or subtasks or ingredients):
            return "invalid"
        if orders is not None and Counter(recipe) not in [Counter(o) for o in orders]:
            return "recipe_not_ordered"
        return None
    if section == "proximal" and action in ("set", "avoid", "clear"):
        if (recipe or not isinstance(subtasks, (list, tuple)) or not isinstance(ingredients, (list, tuple))
                or any(s not in SUBTASKS for s in subtasks) or any(i not in INGREDIENTS for i in ingredients)):
            return "invalid"
        if action == "clear":
            return None if not (subtasks or ingredients) else "invalid"
        if not subtasks and (action == "set" or not ingredients):
            return "invalid"
        if any(s not in available for s in subtasks):
            return "subtask_unavailable"
        if action == "avoid" and (set(subtasks) >= set(available) or set(ingredients) >= set(INGREDIENTS)):
            return "nothing_left"
        return None
    return "invalid"


class PlayerDirectives:
    def __init__(self):
        self.recipe = None              # recette demandée (dans l'ordre d'ingrédients du jeu)
        self.avoided_recipe = None      # recette que le joueur se réserve
        self.excluded_recipe = None     # « une autre recette » : celle que l'agent doit quitter
        self.steps, self.ingredients = [], []
        self.avoided_steps, self.avoided_ingredients = [], []

    def apply(self, command, current_recipe=None):
        """Applique une commande déjà vérifiée par `check_command`."""
        action = command["action"]
        if command["section"] == "distal":
            recipe = list(command.get("recipe") or []) or None
            if action == "avoid":
                self.avoided_recipe = recipe
                if self.recipe and Counter(self.recipe) == Counter(recipe):
                    self.recipe = None
                return
            self.excluded_recipe = None
            self.recipe = recipe if action == "set" else None
            if action == "clear":
                self.avoided_recipe = None
            elif action == "other":
                self.excluded_recipe = list(current_recipe) if current_recipe else None
            elif self.avoided_recipe and Counter(self.avoided_recipe) == Counter(recipe):
                self.avoided_recipe = None
            return
        steps = [s for s in SUBTASKS if s in (command.get("subtasks") or [])]
        ingredients = [i for i in INGREDIENTS if i in (command.get("ingredients") or [])]
        if action == "set":
            self.steps, self.ingredients = steps, ingredients
            self.avoided_steps = [s for s in self.avoided_steps if s not in steps]
            self.avoided_ingredients = [i for i in self.avoided_ingredients if i not in ingredients]
        elif action == "avoid":
            self.avoided_steps, self.avoided_ingredients = steps, ingredients
            self.steps = [s for s in self.steps if s not in steps]
            self.ingredients = [i for i in self.ingredients if i not in ingredients]
        else:
            self.steps, self.ingredients = [], []
            self.avoided_steps, self.avoided_ingredients = [], []

    def click(self, section, value):
        """Clic sur un bouton. La désélection (parfois automatique, quand la recette disparaît) ne
        relâche que la demande : ce que le joueur a dit vouloir faire lui-même reste à lui."""
        if value:
            self.apply({"section": section, "action": "set",
                        **({"recipe": value} if section == "distal" else {"subtasks": [value]})})
        elif section == "distal":
            self.recipe = None
        else:
            self.steps, self.ingredients = [], []

    def on_delivery(self, recipe):
        """Une soupe vient d'être servie : « une autre recette » est honorée, et une recette
        réservée par le joueur est de nouveau libre une fois servie."""
        self.excluded_recipe = None
        if self.avoided_recipe and Counter(self.avoided_recipe) == Counter(recipe):
            self.avoided_recipe = None

    def compile(self, available):
        """Primitives de l'agent. « Le joueur s'occupe de X » = l'agent fait toutes les autres
        étapes ; sans consigne d'étape, l'agent décide librement."""
        steps = list(self.steps)
        if not steps and (self.avoided_steps or self.avoided_ingredients):
            steps = list(available)
        elif len(steps) > 1 and "pot" in steps and "chop" not in available and "ingredient" not in steps:
            steps.insert(0, "ingredient")       # sans découpe, remplir la marmite = y apporter
        steps = [s for s in steps if s not in self.avoided_steps]
        allowed = self.ingredients or [i for i in INGREDIENTS if i not in self.avoided_ingredients]
        only = allowed if "ingredient" in steps and len(allowed) < len(INGREDIENTS) else None
        single = len(steps) == 1 and only is None
        return {
            "forced_recipe": self.recipe,
            "forced_subtask": steps[0] if single else None,
            "forced_subtasks": steps if steps and not single else None,
            "only_ingredients": only,
            "avoided_recipes": [sorted(r) for r in (self.avoided_recipe, self.excluded_recipe) if r],
            "reserved_recipes": [sorted(self.avoided_recipe)] if self.avoided_recipe else [],
        }
