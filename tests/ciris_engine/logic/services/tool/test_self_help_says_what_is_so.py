"""What the assistant is told about itself, and repeats to people (CIRISAgent#1382).

The old text had 1,500 lines, most of them on parts that are gone, spoke of "your conscious experiences", and had the
assistant report figures nobody measures.
"""

import re
from pathlib import Path

import pytest

import ciris_engine
from ciris_engine.logic.services.tools.core_tool_service.service import CoreToolService
from ciris_engine.schemas.config.essential import SecurityConfig
from ciris_engine.schemas.processors.states import AgentState
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.runtime.resources import ResourceUsage

TEXT = (Path(ciris_engine.__file__).parent / "data" / "agent_experience.txt").read_text(encoding="utf-8")
WORDS = " ".join(TEXT.split())


@pytest.mark.parametrize("action", [a.name for a in HandlerActionType])
def test_it_names_every_action(action: str) -> None:
    assert re.search(rf"\b{action}\b", TEXT)


@pytest.mark.parametrize("state", [s.name for s in AgentState])
def test_it_names_every_state(state: str) -> None:
    assert re.search(rf"\b{state}\b", TEXT)


def test_it_names_every_tool_of_its_own() -> None:
    assert [t for t in CoreToolService._TOOL_NAMES if t != "self_help" and f"`{t}`" not in TEXT] == []


def test_the_numbers_are_the_ones_in_the_code() -> None:
    steps = {5: "five"}[SecurityConfig.model_fields["max_thought_depth"].default]
    assert f"After {steps} steps on one message without an answer it goes to a Wise Authority." in WORDS
    assert not any("water" in name for name in ResourceUsage.model_fields), "water is measured now: tell the assistant"


def test_it_claims_no_inner_life() -> None:
    """A conscience, not a consciousness (CC 1.13.2)."""
    assert "a conscience, not a consciousness" in WORDS
    for claim in ("your conscious", "now conscious", "self-aware", "consciously", "who you become", "dear agent"):
        assert claim not in WORDS.lower()
