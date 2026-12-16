"""Conditions de bloc (conditions.py) : expansion, validation, communication par bloc, ordre des blocs."""
import itertools
import json
from copy import deepcopy

import pytest
from jinja2 import Environment, FileSystemLoader

import game as game_module
from conditions import (BIDIRECTIONAL_CONDITIONS, EXPLANATION_CONDITIONS, bloc_config, bloc_config_for_step,
                        condition_label, expand_condition, expand_conditions, resolve_bloc_key,
                        validate_config)
from game import PlanningGame
from player_directives import command_scope

ALL_CONFIGS = json.load(open("config.json"))
DEV = ALL_CONFIGS["dev"]
LABELS = ("Bidirectionnelle_Controle", "Bidirectionnelle_Proximale", "Bidirectionnelle_Distale")
U = expand_condition("U", {})
# Blocs sans condition Bidirectionnelle_* (anciennes conditions de dev), quelle que soit la config livrée.
PLAIN = {**deepcopy(DEV), "conditions": {"0": "EAa", "1": "VHa", "2": "U"}}


def registered(config, bloc_order):
    """Config d'un participant telle que /index l'enregistre (conditions développées, ordre fixé)."""
    config = expand_conditions(deepcopy(config))
    config["bloc_order"] = list(bloc_order)
    return config


def experiment(**extra):
    return {**deepcopy(DEV), "conditions": dict(zip("012", LABELS)), **extra}


# --- expansion et validation ---------------------------------------------------------------------

def test_bidirectional_conditions_add_only_the_player_channel_to_u():
    assert expand_condition("Bidirectionnelle_Controle", {}) == {**U, "bidirectionnelle": False}
    assert expand_condition("Bidirectionnelle_Proximale", {}) == {**U, "bidirectionnelle": True,
                                                                   "player_commands": "proximal"}
    assert expand_condition("Bidirectionnelle_Distale", {}) == {**U, "bidirectionnelle": True,
                                                                 "player_commands": "distal"}


def test_bidirectional_conditions_can_rest_on_another_explanation():
    cfg = {"bidirectionnelle_explication": "VHa"}
    assert expand_condition("Bidirectionnelle_Distale", cfg) == {
        **expand_condition("VHa", cfg), "bidirectionnelle": True, "player_commands": "distal"}


def test_explanation_conditions_do_not_touch_the_player_channel():
    for label in EXPLANATION_CONDITIONS:
        assert not {"bidirectionnelle", "player_commands"} & set(expand_condition(label, DEV))


def test_expand_conditions_keeps_the_labels():
    cfg = expand_conditions(experiment())
    assert cfg["condition_labels"] == dict(zip("012", LABELS))
    assert cfg["conditions"]["1"]["player_commands"] == "proximal"


def test_every_shipped_config_is_valid():
    for cfg in ALL_CONFIGS.values():
        if isinstance(cfg, dict) and "conditions" in cfg:
            validate_config(cfg)


@pytest.mark.parametrize("conditions", [{"0": "Bidirectionelle_Distale"}, {"0": "bidirectionnelle_distale"},
                                        {"0": None}, {"0": "U", "1": "Proximale"}])
def test_misspelt_condition_is_refused(conditions):
    with pytest.raises(ValueError, match="inconnue"):
        validate_config({"conditions": conditions})


def test_bidirectional_base_must_be_an_explanation_condition():
    for base in ("Bidirectionnelle_Controle", "XYZ"):
        with pytest.raises(ValueError, match="bidirectionnelle_explication"):
            validate_config({"conditions": {"0": "U"}, "bidirectionnelle_explication": base})


def test_bidirectional_scopes_exist():
    for enabled, scope in BIDIRECTIONAL_CONDITIONS.values():
        if scope is not None:
            command_scope({"player_commands": scope})


# --- libellé (tutoriel de bloc) ------------------------------------------------------------------

def test_label_is_the_registered_one():
    cfg = registered(experiment(), "201")
    assert [condition_label(cfg, k) for k in "012"] == list(LABELS)


def test_label_is_inferred_for_accounts_without_condition_labels():
    cfg = registered(experiment(), "012")
    del cfg["condition_labels"]
    assert [condition_label(cfg, k) for k in "012"] == list(LABELS)
    old = registered({**DEV, "conditions": {"0": "U", "1": "EV", "2": "EA"}}, "012")
    del old["condition_labels"]
    assert [condition_label(old, k) for k in "012"] == ["U", "EV", "EA"]
    assert condition_label(old, "9") is None


# --- communication en vigueur dans un bloc -------------------------------------------------------

def test_other_blocs_keep_the_config_itself():
    cfg = registered(PLAIN, "012")
    for key in "012":
        assert bloc_config(cfg, cfg["conditions"][key]) is cfg


def test_bloc_config_overrides_without_touching_the_participant_config():
    cfg = registered(experiment(), "012")
    before = deepcopy(cfg)
    effective = bloc_config(cfg, cfg["conditions"]["0"])
    assert effective["bidirectionnelle"] is False and effective is not cfg and cfg == before
    assert effective["blocs"] is cfg["blocs"]          # copie superficielle


@pytest.mark.parametrize("order", list(itertools.permutations("012")))
def test_communication_follows_the_shuffled_bloc_not_the_step(order):
    cfg = registered(experiment(), order)
    expected = {"0": (False, None), "1": (True, "proximal"), "2": (True, "distal")}
    for step, key in enumerate(order):
        assert resolve_bloc_key(cfg, step) == key
        comm = bloc_config_for_step(cfg, step)
        scope = comm["player_commands"] if comm["bidirectionnelle"] else None
        assert (comm["bidirectionnelle"], scope) == expected[key]
        assert condition_label(cfg, resolve_bloc_key(cfg, step)) == LABELS[int(key)]


def test_out_of_range_step_falls_back_like_the_game():
    cfg = registered(experiment(), "120")
    assert resolve_bloc_key(cfg, 7) == "7" and bloc_config_for_step(cfg, 7) is cfg
    assert bloc_config_for_step(None, 0) == {}


# --- jeu : PlanningGame.__init__ sans construire la partie ---------------------------------------

@pytest.fixture
def bare_game(monkeypatch):
    """PlanningGame.__init__ réel, sans le MDP ni les agents (OvercookedGame.__init__ neutralisé)."""
    monkeypatch.setattr(game_module.OvercookedGame, "__init__", lambda self, *a, **k: None)

    def build(config, step):
        return PlanningGame(config=config, step=step, player_uid="u")
    return build


@pytest.mark.parametrize("order", [("2", "0", "1"), ("1", "2", "0")])
def test_game_takes_the_channel_of_its_bloc(bare_game, order):
    cfg = registered(experiment(), order)
    before = deepcopy(cfg)
    for step, key in enumerate(order):
        g = bare_game(cfg, step)
        assert g.bloc_key == key and g.curr_condition == cfg["conditions"][key]
        enabled, scope = BIDIRECTIONAL_CONDITIONS[LABELS[int(key)]]
        assert bool(g.config["bidirectionnelle"]) is enabled
        assert g.voice_enabled() is enabled                      # voice.enabled vaut true dans dev
        if enabled:
            assert set(g.command_scope()) == {scope}
    cfg.pop("completion_link", None), before.pop("completion_link", None)
    assert cfg == before                                         # la config du participant est intacte


def test_game_without_bidirectional_condition_is_unchanged(bare_game):
    cfg = registered(PLAIN, "012")
    g = bare_game(cfg, 0)
    assert g.config is cfg and g.voice_enabled() is True and set(g.command_scope()) == {"distal", "proximal"}


def test_control_bloc_ignores_buttons_and_voice(bare_game):
    cfg = registered(experiment(), "012")
    g = bare_game(cfg, 0)
    g.npc_policies, g.planning_agent_id = {"Planning_0": object()}, "Planning_0"
    assert g._planning_policy() is None
    assert g.set_player_intention("proximal", "serve") is False
    assert g.apply_voice_commands([{"section": "proximal", "action": "set", "subtasks": ["serve"]}]) == (
        False, "disabled")


# --- tutoriels de bloc ---------------------------------------------------------------------------

@pytest.mark.parametrize("label", LABELS)
@pytest.mark.parametrize("voice,cutting", [(True, True), (False, False)])
def test_tutorials_are_mapped_and_render(label, voice, cutting):
    template = DEV["condition_tutorials"][label]
    for cfg in ALL_CONFIGS.values():                              # même tutoriel dans toutes les configs
        if isinstance(cfg, dict) and label in cfg.get("condition_tutorials", {}):
            assert cfg["condition_tutorials"][label] == template
    env = Environment(loader=FileSystemLoader("static/templates"))
    html = env.get_template(template).render(
        uid="u", condition=label, bloc_id="1", step=0, total_blocs=3, timer_min=5,
        bidirectionnelle=label != LABELS[0], voice_enabled=voice and label != LABELS[0], voice_hotkey="V",
        voice_max_s=8, cutting_enabled=cutting)
    assert "/planning?from_condition_tutorial=true" in html and "initPageTimer(5, 0" in html
    assert ("Avec la voix" in html) == (voice and label != LABELS[0])
    assert ("Découper" in html) == (cutting and label == "Bidirectionnelle_Proximale")
    if label == "Bidirectionnelle_Distale":
        assert "Distale" in html and "Proximale" not in html
    if label == "Bidirectionnelle_Proximale":
        assert "Proximale" in html and "Distale" not in html
