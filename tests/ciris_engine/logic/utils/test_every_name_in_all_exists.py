"""`from module import *` works for every module that says what it offers: no name in an `__all__` is gone."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Iterator, List, Optional, Set

ROOT = Path(__file__).resolve().parents[4]


def _offered(tree: ast.Module) -> Optional[List[str]]:
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
            try:
                return list(ast.literal_eval(node.value))
            except ValueError:
                return None  # put together at run time
    return None


def _names(body: List[ast.stmt]) -> Iterator[str]:
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield node.name
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            yield from (alias.asname or alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            yield from (n.id for target in targets for n in ast.walk(target) if isinstance(n, ast.Name))
        for part in ("body", "orelse", "finalbody"):
            if isinstance(node, (ast.If, ast.Try, ast.With, ast.For)):
                yield from _names(getattr(node, part, []))
        for handler in getattr(node, "handlers", []):
            yield from _names(handler.body)


def _beside(path: Path) -> Set[str]:
    return {p.stem for p in path.parent.iterdir()} if path.name == "__init__.py" else set()


def test_every_name_in_all_exists() -> None:
    gone, looked = [], 0
    for part in ("ciris_engine", "ciris_adapters", "ciris_sdk"):
        for path in sorted((ROOT / part).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            offered = _offered(tree)
            have = set(_names(tree.body)) if offered else set()
            if not offered or "*" in have or "__getattr__" in have:
                continue
            looked += 1
            gone += [f"{path.relative_to(ROOT)}: {name}" for name in offered if name not in have | _beside(path)]
    assert looked >= 100, f"only {looked} modules with an __all__ found: the sweep is not reading the code"
    assert gone == []
