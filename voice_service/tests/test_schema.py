import json

import pytest

from voice_service.schema import CODES, LlmOutput, llm_json_schema, parse_llm_output


def cmd(**kw):
    base = {"section": "distal", "action": "set", "onions": 1, "tomatoes": 1, "subtasks": [], "ingredients": []}
    base.update(kw)
    return base


def out(intent="command", commands=None):
    return {"intent": intent, "commands": [cmd()] if commands is None else commands}


PROX = dict(section="proximal", onions=0, tomatoes=0)
CLEAR = dict(action="clear", onions=0, tomatoes=0)


@pytest.mark.parametrize("data", [
    out(), out("none", []), out("clarify", []),
    out(commands=[cmd(**PROX, subtasks=["pot"])]),
    out(commands=[cmd(**PROX, subtasks=["ingredient", "chop"])]),
    out(commands=[cmd(**PROX, subtasks=["ingredient"], ingredients=["onion"])]),
    out(commands=[cmd(**PROX, action="avoid", ingredients=["tomato"])]),
    out(commands=[cmd(), cmd(action="avoid", onions=2)]),       # « je fais X, toi fais Y »
    out(commands=[cmd(), cmd(action="avoid"), cmd(**PROX, subtasks=["serve"])]),
    out(commands=[cmd(**CLEAR)]), out(commands=[cmd(**{**PROX, **CLEAR})]),
    out(commands=[cmd(**{**PROX, **CLEAR}, subtasks=["serve"])]),
])
def test_valid(data):
    LlmOutput.model_validate(data)


@pytest.mark.parametrize("data", [
    None, {}, [], out("execute", []), out("command", []), out("none", [cmd()]), out("clarify", [cmd()]),
    out(commands=[cmd(**PROX, subtasks=["dance"])]), out(commands=[cmd(section="global")]),
    out(commands=[cmd(extra="rm -rf")]), {"intent": "none", "commands": [], "code": "x"},
    out(commands=[cmd(), cmd(onions=2)]),                       # deux fois la même action
    out(commands=[cmd(), cmd(**CLEAR)]),                        # clear mêlé à set
    out(commands=[cmd(), cmd(action="avoid"), cmd(**PROX, subtasks=["pot"]),
                  cmd(**PROX, action="avoid", subtasks=["serve"])]),   # trop de commandes
    out(commands=[cmd(onions=0, tomatoes=0)]), out(commands=[cmd(onions=2, tomatoes=2)]),
    out(commands=[cmd(onions=-1)]), out(commands=[cmd(onions="1")]), out(commands=[cmd(onions=True)]),
    out(commands=[cmd(subtasks=["pot"])]), out(commands=[cmd(ingredients=["onion"])]),
    out(commands=[cmd(**PROX)]), out(commands=[cmd(**PROX, subtasks=["pot", "pot"])]),
    out(commands=[cmd(**PROX, subtasks=["pot"], ingredients=["onion"])]),
    out(commands=[cmd(**PROX, action="avoid", subtasks=["ingredient"], ingredients=["onion"])]),
    out(commands=[cmd(section="proximal", subtasks=["pot"])]),
    out(commands=[cmd(action="clear")]), out(commands=[cmd(**CLEAR, subtasks=["serve"])]),
    out(commands=[cmd(action="other")]), out(commands=[cmd(**PROX, action="other")]),
    out(commands=[cmd(action="avoid"), cmd(action="other", onions=0, tomatoes=0)]),
    out(commands=[{"section": "distal", "action": "set"}]),
])
def test_invalid_is_always_rejected(data):
    with pytest.raises(ValueError):
        LlmOutput.model_validate(data)


def decoded(*codes):
    r = parse_llm_output(json.dumps(codes))
    return r.intent, [(c.section, c.action, (c.onions, c.tomatoes) if c.section == "distal" else c.subtasks,
                       c.ingredients) for c in r.commands]


@pytest.mark.parametrize("codes,expected", [
    (["rien"], ("none", [])),
    (["flou"], ("clarify", [])),
    (["faire 2o1t"], ("command", [("distal", "set", (2, 1), [])])),
    (["laisser 3t"], ("command", [("distal", "avoid", (0, 3), [])])),
    (["faire couper", "faire servir"], ("command", [("proximal", "set", ["chop", "serve"], [])])),
    (["faire apporter"], ("command", [("proximal", "set", ["ingredient"], [])])),
    (["faire apporter oignon"], ("command", [("proximal", "set", ["ingredient"], ["onion"])])),
    (["faire apporter oignon", "faire apporter tomate"],
     ("command", [("proximal", "set", ["ingredient"], ["onion", "tomato"])])),
    (["laisser tomate"], ("command", [("proximal", "avoid", [], ["tomato"])])),
    (["laisser couper", "laisser tomate"], ("command", [("proximal", "avoid", ["chop"], ["tomato"])])),
    (["arreter servir"], ("command", [("proximal", "clear", ["serve"], [])])),
    (["arreter couper", "faire servir"], ("command", [("proximal", "set", ["serve"], [])])),
    (["faire autre", "faire servir"], ("command", [("distal", "other", (0, 0), []), ("proximal", "set", ["serve"], [])])),
    (["faire autre", "libre recette"],
     ("command", [("distal", "other", (0, 0), []), ("proximal", "clear", [], [])])),
    (["faire autre"],
     ("command", [("distal", "other", (0, 0), []), ("proximal", "clear", [], [])])),
    (["faire autre", "faire 2t"], ("command", [("distal", "set", (0, 2), [])])),
    (["libre recette", "faire 2t"], ("command", [("distal", "set", (0, 2), [])])),
    (["libre recette", "libre etape"],
     ("command", [("distal", "clear", (0, 0), []), ("proximal", "clear", [], [])])),
    (["laisser 1o1t", "faire 3o"], ("command", [("distal", "avoid", (1, 1), []), ("distal", "set", (3, 0), [])])),
])
def test_codes(codes, expected):
    assert decoded(*codes) == expected


@pytest.mark.parametrize("raw", [
    None, "", "Bien sûr !", "[", "{}", "null", "[]", '"rien"', '["faire 4o"]', '["dance"]', '[1]', '[["rien"]]',
    '```json\n["rien"]\n```', '<think></think>["rien"]', '["rien","faire couper"]',
    '["flou","faire 1o"]', '["rien","flou"]', '["faire 1o","faire 2o"]', '["laisser 1o","libre recette"]',
    '["faire couper","libre etape"]', '["libre etape","arreter servir"]', '["faire couper","arreter couper"]',
    '["faire apporter","faire apporter oignon"]', '["laisser apporter","laisser oignon"]',
    '["faire couper","faire cuire","faire servir","faire apporter","faire 1o"]',
])
def test_bad_codes_are_always_rejected(raw):
    with pytest.raises(ValueError):
        parse_llm_output(raw)


def test_every_code_is_accepted_alone():
    for code in CODES:
        assert decoded(code)[0] in ("command", "none", "clarify")


def test_json_schema_allows_only_known_codes():
    schema = llm_json_schema()
    assert "$ref" not in json.dumps(schema) and schema["items"]["enum"] == CODES


@pytest.mark.parametrize("once, twice", [
    ('["faire apporter tomate"]', '["faire apporter tomate","faire apporter tomate"]'),
    ('["faire 1o","faire couper"]', '["faire 1o","faire couper","faire 1o"]'),
    ('["rien"]', '["rien","rien"]'),
])
def test_same_request_said_twice_is_one_request(once, twice):
    assert parse_llm_output(twice) == parse_llm_output(once)
