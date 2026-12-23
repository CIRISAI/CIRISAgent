"""The QA runner loads where the agent is an installed program and there is no Python engine to import.

CIRISHarness drives an installed agent through this runner, and the Rust agent will have no Python engine at all.
Four imports at the top of a file (three QA modules and the SDK's version) each stopped the runner from loading.
"""

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.timeout(120)

ROOT = Path(__file__).resolve().parents[3]

BLOCKED = """
import importlib, importlib.abc, pathlib, sys

class NoEngine(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in ("ciris_engine", "ciris_adapters"):
            raise ModuleNotFoundError(f"No module named {name!r} (blocked by the test)", name=name)

sys.meta_path.insert(0, NoEngine())
"""

#: Not registered in the runner, which never loads it: it tests the engine's own setup code, in process.
UNREGISTERED = "llm_matrix_tests"

LOAD_ALL = f"""
files = sorted(p.stem for p in pathlib.Path("tools/qa_runner/modules").glob("*.py") if p.stem != {UNREGISTERED!r})
names = ["ciris_sdk", "tools.qa_runner.__main__"] + ["tools.qa_runner.modules." + stem for stem in files]
for name in names:
    try:
        importlib.import_module(name)
    except ImportError as e:
        print(name, e)
print("loaded", len(names))
"""


def _run(code: str) -> str:
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=110)
    assert done.returncode == 0, done.stderr[-2000:]
    return done.stdout.strip()


def test_every_module_loads():
    lines = _run(BLOCKED + LOAD_ALL).splitlines()
    assert lines[:-1] == []
    assert int(lines[-1].split()[1]) > 40


def test_the_one_exception_is_still_unregistered():
    runner = (ROOT / "tools/qa_runner/runner.py").read_text(encoding="utf-8")
    metadata = (ROOT / "tools/qa_runner/modules/_module_metadata.py").read_text(encoding="utf-8")
    assert UNREGISTERED not in runner + metadata


def test_the_sdk_says_what_version_it_is():
    from ciris_engine.constants import CIRIS_VERSION

    assert _run("import ciris_sdk; print(ciris_sdk.__version__)") == CIRIS_VERSION
    without_engine = _run(BLOCKED + "import ciris_sdk; print(ciris_sdk.__version__)")
    assert without_engine and without_engine != CIRIS_VERSION
