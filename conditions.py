"""Conditions expérimentales des blocs : libellé de la config -> paramètres du jeu.

Deux familles de libellés (config « conditions » : {bloc: libellé}) :

- Explication IA→joueur (U, EV, EVa, EVr, EA, EAa, EAr, E, Ea, Er, EVH, VHa, VHr) : ce que
  l'agent montre de ses intentions (HUD, sons, bulles).
- Communication bidirectionnelle joueur→IA (Bidirectionnelle_Controle / _Proximale / _Distale) :
  consignes que le joueur peut donner à l'agent pendant le bloc (boutons et voix). L'agent
  n'explique rien de plus que la condition d'explication « bidirectionnelle_explication » de la
  config (défaut U : aucune explication), pour ne faire varier que le canal joueur→IA.

Un bloc Bidirectionnelle_* fixe lui-même « bidirectionnelle » et « player_commands » pour ses
essais (cf. `bloc_config`) ; les autres blocs suivent les valeurs globales de la config, comme
avant. La voix suit en plus l'interrupteur global « voice.enabled ».

Le bloc joué au rang `step` est toujours config["bloc_order"][step] (`resolve_bloc_key`) : avec
« shuffle_blocs », la condition, ses consignes et son tutoriel suivent le bloc, pas le rang.
"""
import logging
from collections import namedtuple

from player_directives import COMMAND_SCOPES

# Logger enfant : hérite des handlers du logger « overcooked » configuré dans app.py.
logger = logging.getLogger("overcooked.conditions")

# Valeur lue dans la config au moment de l'expansion (clé, valeur par défaut).
FromConfig = namedtuple("FromConfig", "key default")
_SHOW_RECIPE = "visual_intention_show_recipe"
_SHOW_ASSET = "visual_intention_show_asset"

# libellé -> (indices activés, bulles). Bulles : None, ou (montrer la recette, montrer l'objet).
EXPLANATION_CONDITIONS = {
    "U":   ({}, None),
    "EV":  ({"recipe_hud": True, "asset_hud": True}, None),
    "EVa": ({"asset_hud": True}, None),
    "EVr": ({"recipe_hud": True}, None),
    "EA":  ({"asset_sound": True, "recipe_sound": True}, None),
    "EAa": ({"asset_sound": True}, None),
    "EAr": ({"recipe_sound": True}, None),
    "E":   ({"asset_sound": True, "recipe_sound": True},
            (FromConfig(_SHOW_RECIPE, True), FromConfig(_SHOW_ASSET, True))),
    "Ea":  ({"asset_sound": True}, (FromConfig(_SHOW_RECIPE, True), FromConfig(_SHOW_ASSET, False))),
    "Er":  ({"recipe_sound": True}, (FromConfig(_SHOW_RECIPE, True), FromConfig(_SHOW_ASSET, False))),
    "EVH": ({"recipe_head": True}, (FromConfig(_SHOW_RECIPE, True), FromConfig(_SHOW_ASSET, True))),
    "VHa": ({}, (False, True)),
    "VHr": ({}, (True, False)),
}

# libellé -> (bidirectionnelle, player_commands) imposés aux essais du bloc.
# Contrôle : aucune consigne possible (ni boutons ni voix) ; l'agent joue seul, comme en U.
BIDIRECTIONAL_CONDITIONS = {
    "Bidirectionnelle_Controle":  (False, None),
    "Bidirectionnelle_Proximale": (True, "proximal"),
    "Bidirectionnelle_Distale":   (True, "distal"),
}
# Condition d'explication sur laquelle reposent les blocs Bidirectionnelle_*.
BIDIRECTIONAL_BASE_KEY = "bidirectionnelle_explication"
BIDIRECTIONAL_BASE_DEFAULT = "U"

# Clés de la config qu'une condition de bloc peut fixer pour ses essais.
COMMUNICATION_KEYS = ("bidirectionnelle", "player_commands")

KNOWN_CONDITIONS = tuple(EXPLANATION_CONDITIONS) + tuple(BIDIRECTIONAL_CONDITIONS)


def _value(value, config):
    return config.get(value.key, value.default) if isinstance(value, FromConfig) else value


def _explanation(label, config):
    cues, bubbles = EXPLANATION_CONDITIONS[label]
    condition = {"recipe_head": False, "recipe_hud": False, "asset_hud": False,
                 "motion_goal": False, "asset_sound": False, "recipe_sound": False}
    condition.update(cues)
    if bubbles is not None:
        condition.update({
            "visual_bubbles": True,
            "visual_intention_recipe_duration": config.get("visual_intention_recipe_duration", 2000),
            "visual_intention_asset_duration": config.get("visual_intention_asset_duration", 1500),
            "visual_intention_next_duration": config.get("visual_intention_next_duration", 1000),
            _SHOW_RECIPE: _value(bubbles[0], config),
            _SHOW_ASSET: _value(bubbles[1], config),
        })
    return condition


def expand_condition(label, config):
    """Paramètres de jeu d'une condition (dict), à partir de son libellé.

    Un libellé inconnu est rendu tel quel (refusé au démarrage par `validate_config`)."""
    if label in BIDIRECTIONAL_CONDITIONS:
        enabled, scope = BIDIRECTIONAL_CONDITIONS[label]
        condition = _explanation(config.get(BIDIRECTIONAL_BASE_KEY, BIDIRECTIONAL_BASE_DEFAULT), config)
        condition["bidirectionnelle"] = enabled
        if scope is not None:
            condition["player_commands"] = scope
        return condition
    if label in EXPLANATION_CONDITIONS:
        return _explanation(label, config)
    return label


def expand_conditions(config):
    """Remplace en place les libellés de config["conditions"] par leurs paramètres ; les
    libellés d'origine sont gardés dans config["condition_labels"] (tutoriels, données).
    KeyError si la config n'a pas de « conditions » (ce n'est pas une config d'expérience)."""
    conditions = config["conditions"]
    config["condition_labels"] = dict(conditions)
    for bloc, label in conditions.items():
        conditions[bloc] = expand_condition(label, config)
    return config


def validate_config(config):
    """Lève ValueError si un bloc porte une condition inconnue : une faute de frappe dans un
    libellé ferait jouer un bloc sans sa manipulation, sans aucun message."""
    conditions = config.get("conditions") or {}
    unknown = sorted({str(label) for label in conditions.values()
                      if not isinstance(label, str) or label not in KNOWN_CONDITIONS})
    if unknown:
        raise ValueError("condition(s) inconnue(s) : %s (valeurs possibles : %s)"
                         % (", ".join(unknown), ", ".join(KNOWN_CONDITIONS)))
    base = config.get(BIDIRECTIONAL_BASE_KEY, BIDIRECTIONAL_BASE_DEFAULT)
    if base not in EXPLANATION_CONDITIONS:
        raise ValueError("%s inconnue : %r (valeurs possibles : %s)"
                         % (BIDIRECTIONAL_BASE_KEY, base, ", ".join(EXPLANATION_CONDITIONS)))
    for label in conditions.values():
        scope = BIDIRECTIONAL_CONDITIONS.get(label, (None, None))[1]
        if scope is not None and scope not in COMMAND_SCOPES:
            raise ValueError("périmètre %r de %s absent de COMMAND_SCOPES" % (scope, label))


def resolve_bloc_key(config, step):
    """Clé du bloc joué au rang `step` : config["bloc_order"][step] (ordre mélangé ou non,
    fixé à l'inscription). Repli sur str(step) quand bloc_order est absent ou ne désigne pas un
    bloc de la config (outil planning_design, qui remplace blocs par {"0": ...} sans toucher à
    bloc_order)."""
    blocs = config.get("blocs") or {}
    bloc_order = config.get("bloc_order") or []
    if isinstance(step, int) and 0 <= step < len(bloc_order):
        key = str(bloc_order[step])
        if key in blocs:
            return key
        logger.warning("[BLOC] bloc_order[%s]=%r absent de blocs %s : repli sur str(step)",
                       step, key, list(blocs))
    return str(step)


def bloc_config(config, condition):
    """Config en vigueur pendant un bloc de condition `condition` (dict développé).

    Quand la condition fixe « bidirectionnelle » / « player_commands » (Bidirectionnelle_*), copie
    superficielle de la config avec ces valeurs ; sinon la config elle-même, inchangée."""
    if not isinstance(condition, dict):
        return config
    overrides = {key: condition[key] for key in COMMUNICATION_KEYS if key in condition}
    if not overrides:
        return config
    return {**config, **overrides}


def bloc_config_for_step(config, step):
    """`bloc_config` du bloc joué au rang `step` (cf. `resolve_bloc_key`)."""
    config = config or {}
    condition = (config.get("conditions") or {}).get(resolve_bloc_key(config, step))
    return bloc_config(config, condition)


def _infer_label(condition):
    """Libellé d'une condition déjà développée, quand condition_labels manque (anciens comptes)."""
    if "bidirectionnelle" in condition:
        found = (bool(condition["bidirectionnelle"]), condition.get("player_commands"))
        for label, (enabled, scope) in BIDIRECTIONAL_CONDITIONS.items():
            if (enabled, scope) == found:
                return label
        return None
    get = condition.get
    if get("visual_bubbles") == True and get("recipe_head") == True:
        return "EVH"
    if (get("recipe_hud") == False and get("asset_hud") == False and get("asset_sound") == False
            and get("recipe_sound") == False and get("visual_bubbles") != True):
        return "U"
    if get("recipe_hud") == True and get("asset_hud") == True and get("asset_sound") == False:
        return "EV"
    if get("asset_sound") == True and get("recipe_sound") == True:
        return "EA"
    return None


def condition_label(config, bloc_key):
    """Libellé de la condition du bloc `bloc_key` (« EAa », « Bidirectionnelle_Distale »…) :
    celui gardé à l'inscription, sinon déduit des paramètres. None si introuvable."""
    label = (config.get("condition_labels") or {}).get(bloc_key)
    if isinstance(label, str) and label:
        return label
    condition = (config.get("conditions") or {}).get(bloc_key)
    if isinstance(condition, str):
        return condition
    if isinstance(condition, dict):
        label = _infer_label(condition)
        if label is None:
            logger.error("[CONDITION] configuration inconnue pour le bloc %s : %s", bloc_key, condition)
        return label
    return None
