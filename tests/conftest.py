import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)                  # les chemins de layouts de la config sont relatifs au dépôt

# Les caches de planification (.pkl) du dépôt sont suivis par git et réécrits dès qu'un paramètre
# change : les tests travaillent sur une copie temporaire. À faire avant tout import du jeu.
import overcooked_ai_py.static as _static  # noqa: E402

_CACHE = Path(tempfile.mkdtemp(prefix="overcooked_test_planners_"))
for _f in Path(_static.PLANNERS_DIR).glob("test01_*.pkl"):
    shutil.copy(_f, _CACHE)
_static.PLANNERS_DIR = str(_CACHE)


def pytest_sessionfinish():
    shutil.rmtree(_CACHE, ignore_errors=True)
