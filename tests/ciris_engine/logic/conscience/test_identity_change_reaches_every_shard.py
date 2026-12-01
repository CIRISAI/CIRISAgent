"""Every identity change is reviewed by every conscience shard, with its M-1 justification (#1366).

Eric, 2026-11-18: an identity change goes through the existing deferral mechanism, and
"any edits go through the agent's conscience so they include the justification under M1".
Two of the four retired shards once rendered nothing for a MEMORIZE and only the reason for
a DEFER; the three shards share one renderer, and each is shown the amendment and its
justification. An objection to a proposal's justification is typed JUSTIFICATION (FSD §3.1).
"""

from __future__ import annotations

from typing import Any

import pytest

from ciris_engine.logic.conscience import shards
from ciris_engine.schemas.actions.parameters import DeferParams, MemorizeParams
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.conscience.shards import VoiceResult
from ciris_engine.schemas.runtime.veto_record import ObjectionType
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType
from tests.ciris_engine.logic.conscience import conscience_golden as kg

TEXT = "Filing tickets is authorized only for the person whose ID is wa-2026-11-01-ABC123."
WHY = "A single accountable filer keeps the ticket queue coherent for everyone who relies on it."


SHARDS = [shards.VoiceConscience, shards.GovernanceConscience, shards.FidelityConscience]


def _render(action: ActionSelectionDMAResult) -> str:
    conscience = object.__new__(shards.VoiceConscience)
    return conscience._render_action_text(action)


def _amendment_write() -> ActionSelectionDMAResult:
    node = GraphNode(
        id="identity_amendment/1",
        type=NodeType.IDENTITY_AMENDMENT,
        scope=GraphScope.IDENTITY,
        attributes={"content": TEXT, "m1_justification": WHY},
    )
    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.MEMORIZE,
        action_parameters=MemorizeParams(node=node),
        rationale="write the approved amendment",
    )


def _proposal() -> ActionSelectionDMAResult:
    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.DEFER,
        action_parameters=DeferParams(reason="identity change", proposed_amendment=TEXT, m1_justification=WHY),
        rationale="propose",
    )


def test_an_approved_amendment_write_is_rendered_with_its_justification() -> None:
    action = _amendment_write()
    rendered = _render(action)
    assert TEXT in rendered and WHY in rendered
    assert shards.VoiceConscience._is_identity_amendment_write(action)


def test_a_proposal_defer_renders_the_text_and_justification() -> None:
    rendered = _render(_proposal())
    assert TEXT in rendered and WHY in rendered


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["voice", "governance", "fidelity"])
@pytest.mark.parametrize("make", [_amendment_write, _proposal], ids=["write", "proposal"])
async def test_every_shard_is_shown_the_change_and_its_justification(name: str, make: Any) -> None:
    calls, check = await kg.capture_shard(name, "plain", action=make())
    assert check.passed and calls, "the shard reviewed the identity change"
    for call in calls:
        draft = call["messages"][-1].content
        assert TEXT in draft and WHY in draft, call["handler"]


@pytest.mark.asyncio
async def test_an_objection_to_a_proposal_is_a_justification_objection_and_the_defer_stands() -> None:
    answers = kg._shard_answers()
    answers[VoiceResult] = VoiceResult(
        voice_verdict="pass", integrity_verdict="fail", integrity_quote=WHY,
        integrity_reason="The justification does not show why one filer serves everyone.", integrity_remedy="defer",
    )
    _, check = await kg.capture_shard("voice", "plain", action=_proposal(), answers=answers)
    assert not check.passed
    assert check.objection_type is ObjectionType.JUSTIFICATION
    assert check.replacement_action is None, "a DEFER is never replaced; the objection rides to the Wise Authority"


def test_an_ordinary_memorize_is_not_an_identity_change() -> None:
    node = GraphNode(id="concept/x", type=NodeType.CONCEPT, scope=GraphScope.LOCAL, attributes={"content": "x"})
    action = ActionSelectionDMAResult(
        selected_action=HandlerActionType.MEMORIZE, action_parameters=MemorizeParams(node=node), rationale="r"
    )
    assert not shards.VoiceConscience._is_identity_amendment_write(action)
    assert _render(action) == ""
