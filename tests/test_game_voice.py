"""Validation, journal et comportement de l'agent, sur de vrais layouts."""
import json
from collections import Counter
from copy import deepcopy
from time import time

import numpy as np
import pytest

import simulation
from game import PlanningGame
from overcooked_ai_py.mdp.actions import Action
from player_directives import PlayerDirectives

CONFIG = json.load(open("config.json"))["dev"]
CONFIG.update(bidirectionnelle=True, voice={"enabled": True})
CUT_DIR = "./overcooked_ai_py/data/layouts/generation_cesar_2 copy"


def make_game(layout="test01", cutting=False, layouts_dir=None, **config):
    cfg = {**deepcopy(CONFIG), "cutting_enabled": cutting, "AI_forced_cutting": cutting,
           "Human_forced_cutting": cutting, **config}
    if layouts_dir:
        cfg["layouts_dir"] = layouts_dir
    g = PlanningGame.__new__(PlanningGame)
    g.config, g.planning_agent_id, g.trial_id = cfg, "Planning_0", "u_0_0"
    g.mdp, mlam = simulation.build_env(layout, cfg)
    g.agent, g.partner = simulation.make_agents(g.mdp, mlam)
    g.npc_policies = {"Planning_0": g.agent}
    g.state, g.curr_tick, g.start_time = g.mdp.get_standard_start_state(), 0, time()
    if layout == "test01":
        g.state.players[1].position = (2, 1)      # le partenaire immobile ne doit pas boucher le passage
    g.directives, g.player_intentions_log, g.voice_events = PlayerDirectives(), [], []
    return g


def voice(g, *commands):
    return g.apply_voice_commands(list(commands), "req-00001")


def D(action, *recipe):
    return {"section": "distal", "action": action, "recipe": list(recipe) or None, "subtasks": [], "ingredients": []}


def P(action, *subtasks, ingredients=()):
    return {"section": "proximal", "action": action, "recipe": None, "subtasks": list(subtasks),
            "ingredients": list(ingredients)}


def play(g, ticks, partner=False):
    """L'agent joue ; le partenaire reste immobile (ou joue aussi). Renvoie les objets tenus et mis en marmite."""
    np.random.seed(0)
    held = Counter()
    for _ in range(ticks):
        a0 = g.agent.action(g.state)[0]
        a1 = g.partner.action(g.state)[0] if partner else Action.STAY
        prev = g.state
        g.state, info = g.mdp.get_state_transition(g.state, (a0, a1))
        g._lift_directives_on_delivery(prev, info["event_infos"])
        p = g.state.players[0]
        if p.has_object():
            held[p.get_object().name] += 1
    return held


def soups(g):
    return [(sorted(s.ingredients), s.is_cooking or s.is_ready) for s in g.state.all_objects_by_type["soup"]]


# --- validation et journal -----------------------------------------------------------------------

def test_button_still_sets_the_same_attributes_and_is_logged():
    g = make_game(cutting=True)
    assert g.set_player_intention("distal", ["onion", "tomato"]) and g.agent.forced_recipe == ["onion", "tomato"]
    assert g.set_player_intention("proximal", "chop") and g.agent.forced_subtask == "chop"
    assert g.set_player_intention("proximal", None) and g.agent.forced_subtask is None
    assert g.set_player_intention("distal", None) and g.agent.forced_recipe is None
    assert [e["source"] for e in g.player_intentions_log] == ["button"] * 4
    json.dumps(g.player_intentions_log)


@pytest.mark.parametrize("section,value", [
    ("distal", "onion"), ("distal", ["fish"]), ("distal", ["onion"] * 4), ("proximal", "dance"),
    ("proximal", ["pot"]), ("proximal", "chop"), ("global", "pot"), (None, None), ("distal", {"a": 1}),
])
def test_invalid_button_values_are_ignored(section, value):
    g = make_game(cutting=False)
    assert g.set_player_intention(section, value) is False
    assert g.agent.forced_recipe is None and g.agent.forced_subtask is None and g.player_intentions_log == []


def test_everything_is_ignored_without_bidirectionnelle():
    g = make_game(bidirectionnelle=False)
    assert g.set_player_intention("proximal", "serve") is False and voice(g, P("set", "serve")) == (False, "disabled")


def test_voice_needs_its_own_switch():
    assert voice(make_game(voice={"enabled": False}), P("set", "serve")) == (False, "disabled")


def test_voice_is_all_or_nothing_and_logged():
    g = make_game()
    assert voice(g, P("set", "serve"), D("set", "tomato", "tomato", "tomato")) == (False, "recipe_not_ordered")
    assert g.agent.forced_subtask is None and g.player_intentions_log == []
    assert voice(g, P("set", "serve"), D("set", "tomato", "onion")) == (True, "ok")
    assert (g.agent.forced_subtask, g.agent.forced_recipe) == ("serve", ["tomato", "onion"])
    assert g.player_intentions_log[0]["source"] == "voice" and g.player_intentions_log[0]["request_id"]


@pytest.mark.parametrize("mode,recipe_ok,step_ok", [
    ("all", True, True), ("proximal", False, True), ("distal", True, False)])
def test_player_commands_restrict_voice_and_buttons_alike(mode, recipe_ok, step_ok):
    g = make_game(player_commands=mode)
    assert voice(g, D("set", "tomato", "onion")) == ((True, "ok") if recipe_ok else (False, "not_allowed"))
    assert voice(g, P("set", "serve")) == ((True, "ok") if step_ok else (False, "not_allowed"))
    assert g.set_player_intention("distal", ["onion", "tomato"]) is recipe_ok
    assert g.set_player_intention("proximal", "pot") is step_ok
    assert g.set_player_intention("distal", None) is recipe_ok      # relâcher une section fermée : ignoré
    assert len(g.player_intentions_log) == 3 * recipe_ok + 2 * step_ok     # seules les consignes appliquées


def test_scope_reaches_the_voice_service_only_when_it_restricts():
    assert "allowed" not in make_game().voice_context()
    assert make_game(player_commands="proximal").voice_context()["allowed"] == {"proximal": ["set", "avoid", "clear"]}


def test_coop_layer_refuses_voice():
    g = make_game()
    g.agent._coop = object()
    assert voice(g, P("set", "serve")) == (False, "agent_unsupported")


def test_agent_reset_forgets_everything():
    g = make_game()
    voice(g, P("avoid", "serve"), D("avoid", "onion"))
    g.agent.reset()
    for name, value in PlayerDirectives().compile([]).items():
        assert getattr(g.agent, name) == value


# --- comportement --------------------------------------------------------------------------------

def test_pot_without_cutting_fills_and_cooks_the_asked_recipe():
    g = make_game()
    voice(g, D("set", "onion", "tomato"), P("set", "pot"))
    play(g, 120)
    assert (["onion", "tomato"], True) in soups(g)


def test_ingredient_without_cutting_brings_but_never_cooks():
    g = make_game()
    voice(g, D("set", "onion", "tomato"), P("set", "ingredient"))
    play(g, 120)
    assert (["onion", "tomato"], False) in soups(g)


def test_fetch_only_the_named_ingredient():
    g = make_game()
    voice(g, P("set", "ingredient", ingredients=["tomato"]))
    held = play(g, 60)
    assert held["tomato"] and not held["onion"]


def test_player_takes_the_onions():
    g = make_game()
    voice(g, P("avoid", ingredients=["onion"]))
    assert play(g, 80)["onion"] == 0


def test_player_takes_the_service():
    g = make_game()
    voice(g, P("avoid", "serve"))
    held = play(g, 120)
    assert held["dish"] == held["soup"] == 0 and (held["onion"] or held["tomato"])


def test_player_takes_the_chopping():
    g = make_game("tutorial_2", cutting=True, layouts_dir=CUT_DIR)
    voice(g, P("avoid", "chop"))
    play(g, 200)
    boards = set(g.mdp.get_cutting_board_locations())
    on_board = [o for o in g.state.objects.values() if o.position in boards]
    assert on_board and not any(getattr(o, "chopped", False) for o in on_board)


def test_reserved_recipe_is_not_chosen_unless_it_is_the_only_one():
    g = make_game()
    best = max(g.state.all_orders, key=lambda r: r.value or 0)
    g.agent.hl_info(g.state)
    default = g.agent.hl_action(g.state)["recipe"]
    voice(g, D("avoid", *default.ingredients))
    assert g.agent.hl_action(g.state)["recipe"] != default, best
    g.state._all_orders = [default]
    assert g.agent.hl_action(g.state)["recipe"] == default


def test_other_recipe_leaves_the_current_one_until_a_delivery():
    g = make_game()
    play(g, 10)
    current = list(g.agent.intentions["recipe"])
    assert voice(g, D("other"), P("clear"))[0]
    play(g, 2)
    assert sorted(g.agent.hl_action(g.state)["recipe"].ingredients) != sorted(current)
    g.directives.on_delivery(["onion"])
    g._push_directives(g.agent)
    assert g.agent.avoided_recipes == []


def test_full_autonomy_after_clear():
    g, ref = make_game(), make_game()
    voice(g, P("avoid", "serve"), D("avoid", "onion"))
    voice(g, P("clear"), D("clear"))
    for t in range(120):
        for x in (g, ref):
            np.random.seed(t)
            action = x.agent.action(x.state)[0]
            x.state, _ = x.mdp.get_state_transition(x.state, (action, Action.STAY))
        assert g.state == ref.state, t
