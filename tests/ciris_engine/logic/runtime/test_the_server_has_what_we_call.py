"""Every call we make on the server's library exists there.

Three calls had gone with ciris-server 0.6: a progress report of the start, a name for the process, a read of consent
rows. Our code asked for each with getattr or inside a try, so nothing failed; it only no longer did anything. The tests
didn't notice, because their stand-ins still had the calls.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Dict, Iterator, List, Set, Tuple

import pytest

ROOT = Path(__file__).resolve().parents[4]

#: Asked for although the server doesn't have it yet, and what happens until then.
NOT_YET = {
    "admission_unit_rows": "nothing beyond the attested build is loaded (unit_admission.py)",
    "owner_key": "only the owner's first key can stop the agent, not a device they added (emergency.py, #1571)",
    "units": "the agent asks models and search services itself, as before (node_units.py)",
    "unit_ask": "the same",
    "unit_keep": "the same, so no adapter has to know what the person has set",
    "unit_forget": "the same, so there is nothing to take back",
}

#: The same of the store.
NOT_YET_IN_THE_STORE = {"graph_delete_nodes_before": "persist 64.0.0 has it; this version is released with that one"}


def _files() -> Iterator[Tuple[str, str]]:
    for part in ("ciris_engine", "ciris_adapters"):
        for path in sorted((ROOT / part).rglob("*.py")):
            if "tests" not in path.parts:
                yield str(path.relative_to(ROOT)), path.read_text(encoding="utf-8")
    yield "main.py", (ROOT / "main.py").read_text(encoding="utf-8")


def _named_on(text: str, what: Set[str]) -> Iterator[Tuple[str, int]]:
    """Every `x.name`, `getattr(x, "name")` and `from x import name`, for each x in `what`."""
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in what:
            yield node.attr, node.lineno
        elif isinstance(node, ast.Call) and getattr(node.func, "id", "") in ("getattr", "hasattr"):
            of, name = node.args[0], node.args[1]
            if isinstance(of, ast.Name) and of.id in what and isinstance(name, ast.Constant):
                yield str(name.value), node.lineno
        elif isinstance(node, ast.ImportFrom) and node.module in what:
            for alias in node.names:
                yield alias.name, node.lineno


#: What hands out the store's engine, and the names it is kept under.
_GIVES_THE_ENGINE = {"_get_engine", "get_persist_engine"}
_THE_ENGINE = {"engine", "_engine", "persist_engine"}

#: An engine of another kind under the same name: SQLAlchemy's, for a person's own database.
_NOT_OUR_STORE = ("ciris_adapters/external_data_sql/",)


def _asked_of_the_engine(text: str) -> Iterator[Tuple[str, int]]:
    """Every name asked of the store's engine: `engine.name`, `self._engine.name`, `_get_engine().name`, and getattr.

    Until 3.2 only the first form was followed, so `rows_of(_get_engine().ticket_list, ...)` and
    `self._engine.wa_cert_get_by_kid(...)` were calls nobody checked.
    """
    yield from _named_on(text, _THE_ENGINE)
    for node in ast.walk(ast.parse(text)):
        if not isinstance(node, ast.Attribute):
            continue
        of = node.value
        if isinstance(of, ast.Attribute) and of.attr in _THE_ENGINE:
            yield node.attr, node.lineno
        elif isinstance(of, ast.Call):
            maker = getattr(of.func, "id", None) or getattr(of.func, "attr", None)
            if maker in _GIVES_THE_ENGINE:
                yield node.attr, node.lineno


def _missing(found: Dict[str, List[str]], have: Set[str]) -> Dict[str, List[str]]:
    return {name: where[:3] for name, where in sorted(found.items()) if name not in have}


def test_the_module_has_what_we_call() -> None:
    server = pytest.importorskip("ciris_server")
    found: Dict[str, List[str]] = {}
    for path, text in _files():
        if "ciris_server" in text:
            for name, line in _named_on(text, {"ciris_server"}):
                found.setdefault(name, []).append(f"{path}:{line}")
    assert len(found) >= 20, f"only {len(found)} calls found: the sweep is not reading the code"
    have = set(dir(server)) | set(dir(getattr(server, "_native", None)))
    missing = _missing(found, have)
    assert set(missing) <= set(NOT_YET), f"not in ciris-server {getattr(server, '__version__', '?')}: {missing}"
    nobody_asks = set(NOT_YET) - set(found)
    assert not nobody_asks, f"nobody asks for {sorted(nobody_asks)}: take it out of NOT_YET, or the sweep misses it"
    here_now = set(NOT_YET) & have
    assert not here_now, f"the server has {sorted(here_now)} now: use it, and take it out of NOT_YET"


def test_the_store_has_what_we_call() -> None:
    pytest.importorskip("ciris_server")
    from ciris_engine.logic.persistence._substrate import Engine

    found: Dict[str, List[str]] = {}
    for path, text in _files():
        if path.replace("\\", "/").startswith(_NOT_OUR_STORE):
            continue
        if "persist_engine" in text or "_get_engine" in text:
            for name, line in _asked_of_the_engine(text):
                found.setdefault(name, []).append(f"{path}:{line}")
    assert len(found) >= 70, f"only {len(found)} calls found: the sweep is not reading the code"
    for seen_only_by_the_wider_sweep in ("ticket_list", "correlation_query", "wa_cert_get_by_kid"):
        assert seen_only_by_the_wider_sweep in found, f"{seen_only_by_the_wider_sweep}: the sweep no longer follows it"
    have = set(dir(Engine))
    assert set(_missing(found, have)) <= set(NOT_YET_IN_THE_STORE), _missing(found, have)
    here_now = set(NOT_YET_IN_THE_STORE) & have
    assert not here_now, f"the store has {sorted(here_now)} now: take it out of NOT_YET_IN_THE_STORE"


def test_the_sweep_follows_every_way_the_engine_is_asked() -> None:
    """A call the store doesn't have must be found in each form, or the test above is green for nothing."""
    code = (
        "rows = rows_of(_get_engine().one, {})\n"
        "self._engine.two(1)\n"
        "engine.three()\n"
        "getattr(persist_engine, 'four', None)\n"
        "graph_persistence.get_persist_engine().five()\n"
        "self.other.six()\n"
    )
    assert sorted(name for name, _line in _asked_of_the_engine(code)) == ["five", "four", "one", "three", "two"]
