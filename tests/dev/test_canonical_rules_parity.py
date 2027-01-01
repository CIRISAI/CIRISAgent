"""Drift protection: stage_runtime → tree_verify → the registered tree MUST agree.

Three places encode the canonical inclusion/exclusion rules:
  1. ``tools/dev/stage_runtime.py::ExemptRules`` — what gets staged at build time
  2. ``ciris_engine/.../tree_verify.py`` (inlined tuples) — what verify_tree
     walks at runtime
  3. the job ``register-tree`` in ``.github/workflows/build.yml`` + ``tools/release/register_builds.py`` —
     what gets registered: the tree (1) staged, whole, with no filter of its own

If ANY of those three drift apart, the wheel install walks a different file
set than what got registered, and L4 silently caps at 3 with `extra` /
`missing` failures — the bug class CIRISAgent#742 closed.

This test pins all three together. Edit one, fix the others, or this fails.
"""

from __future__ import annotations

import re
from pathlib import Path

from ciris_engine.logic.services.infrastructure.authentication.attestation.tree_verify import (
    _CANONICAL_EXEMPT_DIRS,
    _CANONICAL_EXEMPT_EXTENSIONS,
    _CANONICAL_INCLUDE_ROOTS,
)
from tools.dev.stage_runtime import CANONICAL_RULES
from tools.release.register_builds import tree_hashes

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_include_roots_match() -> None:
    assert tuple(CANONICAL_RULES.include_roots) == _CANONICAL_INCLUDE_ROOTS, (
        "tree_verify._CANONICAL_INCLUDE_ROOTS drifted from stage_runtime.CANONICAL_RULES.include_roots — "
        "update the inlined tuple in tree_verify.py to match."
    )


def test_exempt_dirs_match() -> None:
    assert tuple(CANONICAL_RULES.exempt_dirs) == _CANONICAL_EXEMPT_DIRS, (
        "tree_verify._CANONICAL_EXEMPT_DIRS drifted from stage_runtime.CANONICAL_RULES.exempt_dirs — "
        "update the inlined tuple in tree_verify.py to match."
    )


def test_exempt_extensions_match() -> None:
    assert tuple(CANONICAL_RULES.exempt_extensions) == _CANONICAL_EXEMPT_EXTENSIONS, (
        "tree_verify._CANONICAL_EXEMPT_EXTENSIONS drifted from stage_runtime.CANONICAL_RULES.exempt_extensions — "
        "update the inlined tuple in tree_verify.py to match."
    )


def test_registration_takes_the_staged_tree_whole() -> None:
    """Registration has no rules of its own, so it cannot drift from the two above.

    The signing step once carried its own copy of them as ``--tree-*`` flags; without the flags the tool fell back
    to defaults that left out .json, and 30+ runtime files vanished from the manifest (CIRISAgent#742).
    """
    workflow = (REPO_ROOT / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8")
    workflow = workflow[workflow.index("\n  register-tree:\n") :]
    assert "python3 -m tools.dev.stage_runtime" in workflow
    script = (REPO_ROOT / "tools" / "release" / "register_builds.py").read_text()
    assert '"file-manifest", "--tree", str(tree)' in script
    for text in (workflow, script):
        assert not re.findall(r"--tree-(?:include|exempt)[\w-]*", text)


def test_registration_hashes_every_file_it_is_given(tmp_path: Path) -> None:
    names = {
        "ciris_engine/a.py",
        "ciris_engine/data/b.json",
        "ciris_adapters/x/manifest.json",
        "ciris_engine/c.unknown",
    }
    for name in names:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(name)
    assert set(tree_hashes(tmp_path)) == names
