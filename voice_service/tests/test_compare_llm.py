from voice_service.scripts.compare_llm import confirmation, pareto, recommend


def result(model, errors, false_accepts, p90):
    return {"model": model, "latency_ms": {"p90": p90},
            "total": {"n": 100, "ok_pipe": 100 - errors, "fa_pipe": false_accepts, "ok_llm": 100 - errors, "fa_llm": 0}}


RESULTS = [result("petit", 4, 1, 150), result("moyen", 1, 0, 400), result("gros", 0, 0, 900),
           result("lent_et_faux", 3, 0, 1000)]


def test_false_accepts_and_errors_come_before_speed():
    assert recommend(RESULTS, None)[0] == "gros"


def test_budget_excludes_slow_models():
    assert recommend(RESULTS, 500)[0] == "moyen"


def test_nothing_fits_the_budget_points_to_the_fastest():
    model, why = recommend(RESULTS, 100)
    assert model == "petit" and "aucun modèle" in why


def test_pareto_front_drops_dominated_models():
    assert pareto(RESULTS) == ["petit", "moyen", "gros"]


def phrase(expected, status, commands=(), source="llm", ok=None, ms=100):
    ok = (status == expected) if ok is None else ok
    return {"expected": {"status": expected}, "ms": ms, "pipeline": {
        "status": status, "commands": list(commands), "source": source, "ok": ok,
        "false_accept": status == "accepted" and not ok}}


def test_confirmation_turns_disagreement_into_a_request_to_rephrase():
    serve, mixed = {"subtasks": ["serve"]}, {"recipe": ["onion", "tomato"]}
    primary = {"model": "a", "phrases": [
        phrase("accepted", "accepted", [serve]),                   # confirmé
        phrase("accepted", "accepted", [mixed], ok=False),         # faux accepté, contredit : reformuler
        phrase("no_command", "no_command"),                        # rien à appliquer : pas de confirmation
        phrase("accepted", "accepted", [serve], source="rules"),   # règles : pas de confirmation
    ]}
    second = {"model": "b", "phrases": [
        phrase("accepted", "accepted", [serve], ms=300), phrase("accepted", "accepted", [serve]),
        phrase("no_command", "accepted", [serve], ok=False), phrase("accepted", "no_command", source="rules")]}
    c = confirmation(primary, second)
    assert (c["ok"], c["fa"], c["asked"], c["n"]) == (3, 0, 1, 4)
    assert c["p90_sum"] == 400 and c["p90_max"] == 300
