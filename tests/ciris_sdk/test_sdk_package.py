"""What `pip install ciris-sdk` puts on a machine.

The release job builds the wheel from inside `ciris_sdk/`. Seen from there the package is the folder itself, and
`find_packages()` found only `resources`: `import ciris_sdk` failed after every install. The wheel also did not name two
of the libraries the SDK imports.
"""

import ast
import os
import re
import shutil
import subprocess
import sys
import zipfile
from email.message import Message
from email.parser import Parser
from pathlib import Path
from typing import Dict, NamedTuple, Set

import pytest

SDK = Path(__file__).resolve().parents[2] / "ciris_sdk"
NOT_SHIPPED = {"setup.py", "examples"}


class Built(NamedTuple):
    sources: Dict[str, str]
    files: Set[str]
    metadata: Message


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Built:
    """The wheel `python -m build --wheel` makes, built in a copy so that the checkout stays clean."""
    copy = tmp_path_factory.mktemp("sdk") / "ciris_sdk"
    shutil.copytree(SDK, copy, ignore=shutil.ignore_patterns("__pycache__", "build", "dist", "*.egg-info"))
    modules = [p for p in copy.rglob("*.py") if p.relative_to(copy).parts[0] not in NOT_SHIPPED]
    sources = {p.relative_to(copy.parent).as_posix(): p.read_text(encoding="utf-8") for p in modules}

    build = "import sys; from setuptools import build_meta; build_meta.__legacy__.build_wheel(sys.argv[1])"
    # Not measured: under `--cov=./` the build counted the copy's files, whose source is gone when the report is made, and
    # the report's failure held the upload of 3.1.1.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COV_", "COVERAGE_"))}
    subprocess.run([sys.executable, "-c", build, str(copy.parent)], cwd=copy, env=env, check=True, timeout=120)
    [wheel] = copy.parent.glob("*.whl")
    with zipfile.ZipFile(wheel) as opened:
        names = opened.namelist()
        [metadata] = [n for n in names if n.endswith(".dist-info/METADATA")]
        return Built(
            sources=sources,
            files={n for n in names if ".dist-info/" not in n},
            metadata=Parser().parsestr(opened.read(metadata).decode("utf-8")),
        )


def test_the_wheel_holds_the_whole_package_and_nothing_else(built: Built) -> None:
    assert "ciris_sdk/__init__.py" in built.sources
    assert built.files == set(built.sources)


def test_the_wheel_names_every_library_the_sdk_imports(built: Built) -> None:
    imported: Set[str] = set()
    for source in built.sources.values():
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imported |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
    # ciris_engine is asked for its version when it is there; the SDK works without it.
    libraries = imported - set(sys.stdlib_module_names) - {"ciris_engine"}

    required = [r for r in built.metadata.get_all("Requires-Dist", []) if "extra ==" not in r]
    assert {re.split(r"[^A-Za-z0-9_-]", r)[0] for r in required} == libraries
