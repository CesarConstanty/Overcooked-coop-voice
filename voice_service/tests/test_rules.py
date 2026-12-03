import pytest

from voice_service import rules


def got(text):
    out = rules.match(text)
    if out is None:
        return None
    return [(c.section, c.action, c.onions, c.tomatoes, c.subtasks) for c in out.commands]


RECIPES = [
    ("Fais la soupe oignon tomate.", 1, 1),
    ("Prépare une soupe avec deux oignons et une tomate", 2, 1),
    ("S'il te plaît, prépare la soupe à trois tomates", 0, 3),
    ("Vise la recette un oignon deux tomates", 1, 2),
    ("soupe 3 oignons", 3, 0),
    ("Maintenant, fais une soupe avec un oignon.", 1, 0),
    ("fais oignon oignon tomate", 2, 1),
    # lexique
    ("Prépare la petite soupe à la tomate.", 0, 1), ("Fais la petite soupe à l'oignon", 1, 0),
    ("Prépare la soupe aux oignons", 2, 0), ("Fais la soupe aux tomates", 0, 2),
    ("Fais la grande soupe à l'oignon", 3, 0), ("Fais la grande soupe aux tomates", 0, 3),
    ("Fais la soupe mixte", 1, 1), ("Fais la mixte", 1, 1),
    ("Continuez la soupe mixte aux oignons.", 2, 1), ("Fais la mixte aux tomates", 1, 2),
]


@pytest.mark.parametrize("text,onions,tomatoes", RECIPES)
def test_recipes(text, onions, tomatoes):
    assert got(text) == [("distal", "set", onions, tomatoes, [])]


SUBTASKS = [
    ("Occupe-toi de servir.", "serve"), ("Sers la soupe !", "serve"),
    ("Va chercher une assiette", "serve"), ("Occupe-toi du service", "serve"),
    ("Occupe-toi de la marmite.", "pot"), ("Remplis la marmite", "pot"),
    ("Découpe les oignons", "chop"), ("Coupe les ingrédients, s'il te plaît", "chop"),
    ("Va chercher des ingrédients", "ingredient"), ("Apporte les ingrédients", "ingredient"),
]


@pytest.mark.parametrize("text,subtask", SUBTASKS)
def test_subtasks(text, subtask):
    assert got(text) == [("proximal", "set", 0, 0, [subtask])]


def test_clear_releases_both_sections():
    assert got("Fais comme tu veux.") == [("distal", "clear", 0, 0, []),
                                          ("proximal", "clear", 0, 0, [])]


DEFERRED = [
    "", "   ", "Bonjour",
    # questions, négations, alternatives
    "Prends les oignons et occupe-toi de les couper", "Sers la soupe ?", "Ne fais pas la soupe oignon tomate",
    "Arrête de découper", "Fais la soupe oignon tomate ou deux oignons",
    # descriptions : même verbe que l'impératif, autre sujet
    "Il coupe la tomate", "Je sers la soupe", "Moi je découpe", "Tu fais la soupe oignon tomate",
    "La soupe a un oignon et une tomate", "La soupe oignon tomate est prête",
    # comptes implicites ou hors bornes
    "Fais la soupe à l'oignon", "Fais une soupe tomate", "Fais la soupe à la tomate",
    # hors lexique ou contradictoire
    "Fais la petite soupe", "Fais la grande", "Fais la petite grande soupe à l'oignon",
    "Fais la petite soupe aux oignons", "Fais la grande mixte", "Fais la mixte à l'oignon",
    "Fais la mixte deux oignons", "Fais la petite soupe trois oignons", "Fais la mixte oignon tomate",
    # conventions laissées au LLM
    "Je fais la soupe mixte", "On fait la grande soupe à l'oignon", "Je m'occupe des tomates",
    "Fais tout seul la prochaine recette", "Sers la soupe mixte",
    "Fais deux soupes", "Fais deux soupe oignon tomate", "Fais une soupe deux oignons deux tomates",
    # plusieurs intentions
    "Fais la soupe oignon tomate et occupe-toi de servir", "Sers la soupe oignon tomate",
    "Mets les ingrédients dans la marmite", "Découpe et sers", "Coupe et remplis la marmite",
    "Prépare les ingrédients", "Prends un oignon", "Fais la soupe", "marmite",
]


@pytest.mark.parametrize("text", DEFERRED)
def test_deferred_to_llm(text):
    assert rules.match(text) is None


@pytest.mark.parametrize("text,expected", [
    ("Pourquoi tu coupes ?", True), ("C'est quoi la prochaine recette ?", True), ("Euh, combien de temps ?", True),
    ("Où sont les tomates ?", True), ("Qu'est-ce que tu fais", True), ("Quelle recette tu fais ?", True),
    ("Tu peux couper ?", False), ("Est-ce que tu pourrais servir ?", False), ("Quand tu as fini, sers la soupe", False),
    ("Ou alors fais la mixte", False), ("Commence par la mixte", False),
])
def test_open_questions(text, expected):
    assert rules.is_open_question(text) is expected
