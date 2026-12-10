"""Le Jetson de l'expérience est hors ligne : aucune page ne doit charger un script ou une feuille de
style depuis internet (CDN), sinon Phaser / socket.io manquent et le jeu ne s'affiche pas.
Les bibliothèques sont dans static/lib/."""
import re
from pathlib import Path

import pytest

TEMPLATES = sorted(Path("static/templates").glob("*.html"))
COMMENT = re.compile(r"<!--.*?-->", re.S)
ASSET = re.compile(r"<script\b[^>]*\bsrc=\"([^\"]+)\"|<link\b(?=[^>]*\bstylesheet\b)[^>]*\bhref=\"([^\"]+)\"", re.S)


def assets(template):
    html = COMMENT.sub("", template.read_text(encoding="utf-8"))
    return [a or b for a, b in ASSET.findall(html)]


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda p: p.name)
def test_scripts_et_styles_servis_en_local(template):
    for url in assets(template):
        assert not re.match(r"(https?:)?//", url), f"{template.name} charge {url} depuis internet"
        if "{{" in url:
            continue
        path = url.split("?")[0].lstrip("/")
        assert Path(path).is_file(), f"{template.name} : {url} introuvable"
