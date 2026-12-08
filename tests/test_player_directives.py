import pytest

from player_directives import (PlayerDirectives, available_subtasks, check_command, command_scope,
                               command_scope_name)

CUT, NOCUT = available_subtasks(True), available_subtasks(False)
ORDERS = [["onion", "tomato"], ["onion", "onion", "tomato"]]


def D(action, *recipe):
    return {"section": "distal", "action": action, **({"recipe": list(recipe)} if recipe else {})}


def P(action, *subtasks, ingredients=()):
    return {"section": "proximal", "action": action, "subtasks": list(subtasks), "ingredients": list(ingredients)}


def compiled(*commands, available=CUT, current=None):
    d = PlayerDirectives()
    for c in commands:
        assert check_command(c, None, available) is None, c
        d.apply(c, current)
    return d.compile(available)


@pytest.mark.parametrize("command,error", [
    (D("set", "tomato", "onion"), None),                       # ordre des ingrédients indifférent
    (D("set", "tomato"), "recipe_not_ordered"), (D("avoid", "tomato"), "recipe_not_ordered"),
    (D("set"), "invalid"), (D("set", "fish"), "invalid"), (D("set", *["onion"] * 4), "invalid"),
    (D("other"), None), (D("other", "onion"), "invalid"), (D("clear"), None),
    (P("set", "serve"), None), (P("set", "chop"), "subtask_unavailable"), (P("set"), "invalid"),
    (P("avoid", "chop"), "subtask_unavailable"), (P("avoid", "ingredient", "pot", "serve"), "nothing_left"),
    (P("avoid", ingredients=["onion", "tomato"]), "nothing_left"), (P("avoid", ingredients=["onion"]), None),
    (P("other"), "invalid"), (P("set", "dance"), "invalid"), (P("clear", "serve"), "invalid"),
    (None, "invalid"), ({}, "invalid"), ({"section": "global", "action": "set"}, "invalid"),
    ({"section": "distal", "action": "set", "recipe": "onion"}, "invalid"),
    ({"section": "proximal", "action": "set", "subtasks": [["pot"]]}, "invalid"),
])
def test_check_command_without_cutting(command, error):
    assert check_command(command, ORDERS, NOCUT) == error


@pytest.mark.parametrize("step", CUT)
def test_one_voice_step_equals_one_click(step):
    clicked = PlayerDirectives()
    clicked.click("proximal", step)
    assert compiled(P("set", step)) == clicked.compile(CUT) and clicked.compile(CUT)["forced_subtask"] == step


def test_one_voice_recipe_equals_one_click():
    clicked = PlayerDirectives()
    clicked.click("distal", ["onion", "tomato"])
    assert compiled(D("set", "onion", "tomato")) == clicked.compile(CUT)


def test_nothing_said_means_free_agent():
    assert compiled() == {"forced_recipe": None, "forced_subtask": None, "forced_subtasks": None,
                          "only_ingredients": None, "avoided_recipes": [], "reserved_recipes": []}


def test_several_steps():
    c = compiled(P("set", "serve", "chop"))
    assert (c["forced_subtask"], c["forced_subtasks"]) == (None, ["chop", "serve"])


def test_player_takes_a_step_agent_takes_the_others():
    assert compiled(P("avoid", "chop"))["forced_subtasks"] == ["ingredient", "pot", "serve"]
    c = compiled(P("avoid", "chop"), P("set", "serve"))
    assert c["forced_subtask"] == "serve"


def test_player_takes_an_ingredient():
    c = compiled(P("avoid", ingredients=["tomato"]))
    assert c["forced_subtasks"] == CUT and c["only_ingredients"] == ["onion"]


def test_fetch_one_ingredient():
    c = compiled(P("set", "ingredient", ingredients=["onion"]))
    assert c["forced_subtasks"] == ["ingredient"] and c["only_ingredients"] == ["onion"]


def test_avoid_releases_a_matching_order_and_set_lifts_avoid():
    c = compiled(D("set", "onion", "tomato"), D("avoid", "tomato", "onion"))
    assert c["forced_recipe"] is None and c["avoided_recipes"] == c["reserved_recipes"] == [["onion", "tomato"]]
    c = compiled(D("avoid", "onion", "tomato"), D("set", "onion", "tomato"))
    assert c["forced_recipe"] == ["onion", "tomato"] and c["avoided_recipes"] == []


def test_other_recipe_excludes_the_current_one_until_a_delivery():
    d = PlayerDirectives()
    d.apply(D("set", "onion", "tomato"))
    d.apply(D("other"), ["onion", "tomato"])
    c = d.compile(CUT)
    # Exclue du choix, mais pas réservée : l'agent peut encore servir celle qui cuit.
    assert (c["forced_recipe"], c["avoided_recipes"], c["reserved_recipes"]) == (None, [["onion", "tomato"]], [])
    d.on_delivery(["onion"])
    assert d.compile(CUT)["avoided_recipes"] == []


def test_reserved_recipe_is_released_once_served():
    d = PlayerDirectives()
    d.apply(D("avoid", "onion", "tomato"))
    d.on_delivery(["onion"])
    assert d.compile(CUT)["reserved_recipes"]
    d.on_delivery(["tomato", "onion"])
    assert d.compile(CUT)["reserved_recipes"] == []


def test_clear_releases_everything_in_the_section():
    assert compiled(D("avoid", "onion"), P("avoid", "chop"), D("clear"), P("clear")) == compiled()


def test_deselecting_a_button_keeps_what_the_player_reserved():
    d = PlayerDirectives()
    d.apply(D("avoid", "onion"))
    d.click("distal", ["tomato"])
    d.click("proximal", "chop")
    d.click("distal", None)
    d.click("proximal", None)
    assert d.compile(CUT) == compiled(D("avoid", "onion"))


def test_without_cutting_filling_the_pot_includes_fetching():
    assert compiled(P("set", "pot", "serve"), available=NOCUT)["forced_subtasks"] == ["ingredient", "pot", "serve"]
    assert compiled(P("avoid", "ingredient"), available=NOCUT)["forced_subtasks"] == ["pot", "serve"]


@pytest.mark.parametrize("mode,command,error", [
    ("all", D("set", "onion", "tomato"), None), ("all", P("set", "serve"), None),
    ("proximal", P("set", "serve"), None), ("proximal", P("avoid", "serve"), None), ("proximal", P("clear"), None),
    ("proximal", D("set", "onion", "tomato"), "not_allowed"), ("proximal", D("avoid", "onion", "tomato"), "not_allowed"),
    ("proximal", D("other"), "not_allowed"), ("proximal", D("clear"), "not_allowed"),
    ("distal", D("set", "onion", "tomato"), None), ("distal", D("other"), None),
    ("distal", P("set", "serve"), "not_allowed"), ("distal", P("clear"), "not_allowed"),
    ("proximal", D("set", "tomato"), "not_allowed"),      # hors périmètre prime sur « pas commandée »
    ("proximal", D("set", "fish"), "invalid"), ("proximal", None, "invalid"),
])
def test_player_commands_scope(mode, command, error):
    assert check_command(command, ORDERS, CUT, command_scope({"player_commands": mode})) == error


def test_scope_defaults_to_everything_and_rejects_unknown_modes():
    assert command_scope({}) == command_scope(None) == command_scope({"player_commands": "all"})
    assert set(command_scope({})) == {"distal", "proximal"}
    with pytest.raises(ValueError):
        command_scope_name({"player_commands": "proximale"})
