"""No setting of the agent says that a tool runs in a sandbox: there is none (CIRISAgent#909).

`ToolHandlerData.sandbox_mode` defaulted to True, "Whether to run in sandbox". Nothing read it, nothing imported the
module that held it, and no tool runs confined. A switch that is on and does nothing reads as a protection.
"""

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("tree", ["ciris_engine", "ciris_adapters"])
def test_nothing_declares_a_sandbox_switch(tree: str) -> None:
    found = [
        f"{path.relative_to(REPO)}:{number}"
        for path in sorted((REPO / tree).rglob("*.py"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if "sandbox_mode" in line
    ]
    assert found == [], found


def test_the_module_nothing_imported_is_gone() -> None:
    assert not (REPO / "ciris_engine/schemas/handlers/context.py").exists()
    # The handler models that are in use live beside it and are still there.
    from ciris_engine.schemas.handlers import ActionContext, HandlerContext, HandlerResult  # noqa: F401
    from ciris_engine.schemas.handlers.contexts import BaseActionContext  # noqa: F401
