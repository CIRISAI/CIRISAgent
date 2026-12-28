"""The settings of the checkout, and of the developer's own agent, are not for tests.

In a checkout the agent's settings are `<cwd>/.env`, and the tests run in that folder; elsewhere they are
`~/ciris/.env`. A test that writes there changes what later tests read (about thirty of them then fail, or not, depending
on the order), and on a developer's machine it changes the settings of their own agent. The hook sees every way of
writing in the test's own process and refuses it. The test fails by name, also where the code under test swallows the
error.
"""

import os
import sys
from pathlib import Path
from typing import Any, Iterator, List, Tuple

import pytest

SOMEBODYS_SETTINGS = (
    str(Path(__file__).resolve().parents[2] / ".env"),
    str(Path.home() / "ciris" / ".env"),
)
_WRITING = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
_refused: List[str] = []


def _refuse(event: str, args: Tuple[Any, ...]) -> None:
    if event == "open":
        path, _, flags = args
        if not isinstance(flags, int) or not flags & _WRITING:
            return
    elif event == "os.rename":
        path = args[1]
    else:
        return
    if isinstance(path, (str, os.PathLike)) and os.fspath(path).endswith(".env"):
        settings = os.path.abspath(path)
        if settings in SOMEBODYS_SETTINGS:
            _refused.append(settings)
            raise PermissionError(f"a test may not write into {settings}")


sys.addaudithook(_refuse)


@pytest.fixture(autouse=True)
def nobodys_settings_change() -> Iterator[None]:
    _refused.clear()
    yield
    if _refused:
        settings = _refused[0]
        _refused.clear()
        pytest.fail(f"this test writes into {settings}: use the fixture `own_home`", pytrace=False)


@pytest.fixture
def own_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A folder where the agent finds and keeps its settings, for a test that changes them."""
    monkeypatch.setenv("CIRIS_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    return tmp_path
