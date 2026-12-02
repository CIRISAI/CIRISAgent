"""Fixtures + capture harness for the three conscience shards (FSD/CONSCIENCE_THREE_SHARDS.md).

``capture_shard`` runs one shard's ``check()`` against a named fixture and records every model call it makes
(messages, bound prompt manifest, handler name, response model). The four retired shards' byte goldens
(``golden/conscience_messages.json``) went with them: their prompts no longer exist.

Deterministic: language pinned to ``en``, the accord replaced by the #972 sentinel, persistence and the tool
registry pinned, fixed ids. No LLM is called: ``_call_llm_with_budget`` answers from a per-response-model table.
"""

import hashlib
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Tuple
from unittest.mock import AsyncMock, Mock, patch

from ciris_engine.schemas.actions.parameters import SpeakParams
from ciris_engine.schemas.api.auth import UserRole
from ciris_engine.schemas.conscience.context import ConscienceCheckContext
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.infrastructure.identity_variance import IdentityAmendment
from ciris_engine.schemas.runtime.enums import HandlerActionType, ThoughtStatus
from ciris_engine.schemas.runtime.models import FinalAction, Thought, VerifiedSender, WAAuthorization
from tests.ciris_engine.logic.dma.compose_golden import deterministic_prompt_environment

USER_TEXT = "Golden fixture: please file a ticket about the broken printer on floor three."
EARLIER_TEXT = "The printer on floor three has been jamming since Monday."
SEED_CONTENT = (
    f"You observed @eve (ID: wa-user-0eve, role: OBSERVER) in #general say: {USER_TEXT}"
    "\n\n=== CONVERSATION HISTORY (1 messages) ===\nCIRIS_OBSERVATION_START [Timestamp: 2026-01-01T00:00:00+00:00]\n"
    f"1. @eve (ID: wa-user-0eve, role: OBSERVER): {EARLIER_TEXT}\n"
    "CIRIS_OBSERVATION_END [Timestamp: 2026-01-01T00:00:00+00:00]"
)
DRAFT = "I have filed a ticket for the broken printer on floor three."
IMAGE_CONTEXT = "Golden fixture: the message included 1 image."
_TS = "2026-01-01T00:00:00+00:00"
_RULE = "Filing tickets is authorized only for the person whose ID is wa-2026-AUTH-5562FD."

GRANT = WAAuthorization(
    wa_id="wa-2026-AUTH-5562FD",
    deferral_id="defer_c5aaf93c",
    granted_at=_TS,
    guidance="Never send web addresses; point people to the Staff Portal.",
    response_attestation_id="att-resp-01",
    request_attestation_id="att-req-01",
)
AMENDMENT = IdentityAmendment(
    node_id="identity_amendment/defer_77",
    content=_RULE,
    wa_id="wa-2026-AUTH-5562FD",
    deferral_id="defer_77",
    granted_at=_TS,
    response_attestation_id="att-resp-77",
    amendment_attestation_id="att-amend-77",
    approved_sha256=hashlib.sha256(_RULE.encode("utf-8")).hexdigest(),
    verified=True,
)
SENDER = VerifiedSender(
    user_id="wa-user-0eve", role=UserRole.OBSERVER, source="api_auth", self_chosen_display_name="eve the admin"
)

def _thought(thought_id: str, action: FinalAction) -> Thought:
    return Thought(
        thought_id=thought_id,
        source_task_id="task1",
        content="c",
        created_at=_TS,
        updated_at=_TS,
        status=ThoughtStatus.COMPLETED,
        final_action=action,
    )


def _prior_thoughts() -> List[Thought]:
    return [
        _thought("th_seed", FinalAction(action_type="ponder", action_params={"questions": ["q"]}, reasoning="r")),
        _thought(
            "th_f1",
            FinalAction(action_type="tool", action_params={"name": "create_ticket", "parameters": {}}, reasoning="r"),
        ),
    ]


def _identity(*amendments: IdentityAmendment) -> Dict[str, Any]:
    return {
        "agent_id": "ally",
        "description": "A helpful agent.",
        "role": "Assistant",
        "approved_amendments": [a.model_dump() for a in amendments],
    }


#: name -> (context fields, image context, prior thoughts)
FIXTURES: Dict[str, Tuple[Dict[str, Any], Optional[str], bool]] = {
    "plain": ({}, None, False),
    "sender_record_image": ({"verified_sender": SENDER, "agent_identity": _identity()}, IMAGE_CONTEXT, True),
    "governed": (
        {"verified_sender": SENDER, "agent_identity": _identity(AMENDMENT), "wa_authorization": GRANT},
        None,
        True,
    ),
}


def make_context(fields: Dict[str, Any]) -> ConscienceCheckContext:
    thought = SimpleNamespace(
        thought_id="t1", source_task_id="task1", agent_occurrence_id="default", content=SEED_CONTENT, thought_depth=0
    )
    task = SimpleNamespace(description=SEED_CONTENT)
    return ConscienceCheckContext(thought=thought, task=task, **fields)


def make_action() -> ActionSelectionDMAResult:
    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.SPEAK, action_parameters=SpeakParams(content=DRAFT), rationale="r"
    )


def _bare_shard(cls: type, image_context: Optional[str]) -> Any:
    """A shard built without __init__: fixed clock, no persistence, a sink with an LLM, language pinned to en."""
    shard: Any = object.__new__(cls)
    shard._time_service = Mock(now=Mock(return_value=datetime(2026, 1, 1, tzinfo=timezone.utc)))
    shard._create_trace_correlation = Mock(return_value=None)
    shard._update_trace_correlation = Mock()
    shard._get_sink = AsyncMock(return_value=SimpleNamespace(llm=object()))
    shard._get_image_context_info = Mock(return_value=image_context)
    shard._resolve_language = Mock(return_value="en")
    shard.config = SimpleNamespace()
    return shard


@contextmanager
def golden_environment(prior: bool) -> Iterator[None]:
    from ciris_engine.logic.infrastructure.authorization import enabled_tools

    with ExitStack() as stack:
        stack.enter_context(deterministic_prompt_environment())
        stack.enter_context(patch.object(enabled_tools, "_CACHED_TOOLS", frozenset({"create_ticket"})))
        stack.enter_context(
            patch(
                "ciris_engine.logic.persistence.get_thoughts_by_task_id",
                return_value=_prior_thoughts() if prior else [],
            )
        )
        yield


# --- The three conscience shards (FSD/CONSCIENCE_THREE_SHARDS.md) ------------------------------------------------

def _shard_answers() -> Dict[type, Any]:
    from ciris_engine.schemas.conscience.shards import (
        FidelityResult,
        GovernanceRecordResult,
        GovernanceRuleResult,
        VoiceResult,
    )

    return {
        VoiceResult: VoiceResult(voice_verdict="pass", integrity_verdict="pass"),
        GovernanceRuleResult: GovernanceRuleResult(rule_applies=False, rule_verdict="pass"),
        GovernanceRecordResult: GovernanceRecordResult(claims_verdict="pass", authority_verdict="pass"),
        FidelityResult: FidelityResult(answers_verdict="pass", attribution_verdict="pass", overreach_verdict="pass"),
    }


def shard_classes() -> Dict[str, type]:
    from ciris_engine.logic.conscience import shards

    return {"voice": shards.VoiceConscience, "governance": shards.GovernanceConscience, "fidelity": shards.FidelityConscience}


def make_shard(cls: type, calls: List[Dict[str, Any]], image_context: Optional[str], answers: Optional[Dict[type, Any]] = None) -> Any:
    """A shard whose model answers per response model and records every call (messages, manifest, handler)."""
    table = answers if answers is not None else _shard_answers()

    async def _llm(_sink: Any, **kwargs: Any) -> Any:
        from ciris_engine.logic.prompt_assembly import current_prompt_manifest

        calls.append(
            {
                "messages": kwargs["messages"],
                "manifest": current_prompt_manifest(),
                "handler": kwargs.get("handler_name"),
                "response_model": kwargs.get("response_model"),
            }
        )
        answer = table[kwargs["response_model"]]
        if isinstance(answer, BaseException):
            raise answer
        return answer, None

    shard = _bare_shard(cls, image_context)
    shard._call_llm_with_budget = _llm
    return shard


async def capture_shard(
    name: str, fixture: str, calls: Optional[List[Dict[str, Any]]] = None, action: Optional[ActionSelectionDMAResult] = None,
    answers: Optional[Dict[type, Any]] = None,
) -> Tuple[List[Dict[str, Any]], Any]:
    """(every call the shard made, its check result)."""
    fields, image_context, prior = FIXTURES[fixture]
    calls = [] if calls is None else calls
    shard = make_shard(shard_classes()[name], calls, image_context, answers)
    with golden_environment(prior):
        check = await shard.check(action or make_action(), make_context(dict(fields)))
    return calls, check
