#!/usr/bin/env python3
"""Asks the Python brain its three questions before an act, for `brain/tests/evaluators.rs` to compare with those of the Rust one.

It reads cases, as JSON. In each are a scene (`types::Scene`), the acts to be offered, the two forms the drafter is shown, what the conscience said
against the last draft, and what the store would say of the task: its last act, and the record of what ran. It answers with the questions of each
case, cut into their parts as in a recording. Nothing of it is kept. Needs the agent's own Python packages (requirements.txt).
"""

import asyncio
import hashlib
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, List
from unittest.mock import AsyncMock, Mock, patch

from cut import LONG, WHOLE, Obj, pick

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
for name in [n for n in os.environ if n.startswith("CIRIS_")]:
    del os.environ[name]


def part(id_: str, glue: str, text: str) -> Obj:
    whole = len(text) <= LONG or id_ in WHOLE
    print_ = {"chars": len(text), "sha256": hashlib.sha256(text.encode()).hexdigest()}
    return {"id": id_, "glue": glue, "text": {"text": text} if whole else {"print": print_}}


def model(asks: List[Obj], answer: Any) -> Any:
    """Stands where a model is asked: it keeps the question, in its parts, and gives this answer."""

    async def ask(messages: List[Obj], **_: Any) -> Any:
        from ciris_engine.logic.prompt_assembly import current_prompt_manifest

        manifest = current_prompt_manifest()
        assert manifest is not None
        said = []
        for n, message in enumerate(messages):
            text, at, parts = message["content"], 0, []
            for s in sorted((s for s in manifest.segments if s.message_index == n), key=lambda s: s.span_start):
                parts.append(part(s.segment_id, text[at : s.span_start], text[s.span_start : s.span_end]))
                at = s.span_end
            assert at == len(text), "the end of a message belongs to no part"
            said.append({"role": message["role"], "segments": parts})
        asks.append({"form": type(answer).__name__, "said": said, "replies": []})
        return answer, None

    return ask


async def asks_of(case: Obj) -> List[Obj]:
    from ciris_engine.logic.conscience.veto_contract import format_prior_vetoes_block
    from ciris_engine.logic.dma.action_selection_pdma import ActionSelectionPDMAEvaluator
    from ciris_engine.logic.dma.idma import IDMAEvaluator
    from ciris_engine.logic.dma.pdma import EthicalPDMAEvaluator
    from ciris_engine.logic.processors.support.processing_queue import ProcessingQueueItem
    from ciris_engine.schemas.config.essential import WorkflowConfig
    from ciris_engine.schemas.dma.faculty import EnhancedDMAInputs
    from ciris_engine.schemas.dma.results import ASPDMALLMResult, EthicalDMAResult, IDMAResult
    from ciris_engine.schemas.runtime.models import Task, Thought
    from ciris_engine.schemas.runtime.processing_context import ProcessingThoughtContext
    from ciris_engine.schemas.runtime.veto_record import VetoRecordEntry

    scene, lang = case["scene"], case["scene"]["lang"]
    agent, person = scene["agent"], scene["snapshot"]["person"]

    of_task = pick(scene["task"]["context"], ["user_id", "correlation_id", "origin", "verified_sender"])
    of_task |= pick(scene["task"], ["channel_id", "parent_task_id"])
    row = ["task_id", "channel_id", "parent_task_id", "description", "status", "priority", "created_at", "updated_at"]
    task = Task.model_validate(pick(scene["task"], row) | {"context": of_task})

    of_thought = pick(scene["thought"], ["correlation_id", "round_number", "verified_sender"])
    of_thought |= {"task_id": task.task_id, "depth": scene["thought"]["thought_depth"], "preferred_language": lang}
    row = ["thought_id", "source_task_id", "channel_id", "thought_type", "status", "created_at", "updated_at"]
    row += ["round_number", "thought_depth", "content", "ponder_notes", "parent_thought_id"]
    of_row = pick(scene["thought"], row) | {"context": of_thought, "preferred_language": lang}
    thought = Thought.model_validate(of_row)

    identity = pick(agent, ["agent_id", "description"]) | {"role": agent["role_description"]}
    names = ["user_id", "display_name", "user_preferred_name", "preferred_language", "timezone", "communication_style"]
    people = [pick(person, names) | {"created_at": person["first_seen"]}] if person else []
    context = ProcessingThoughtContext.model_validate(
        {"system_snapshot": {"agent_identity": identity, "user_profiles": people}}
    )

    # An objection goes before the vetoes of the task (`thought_processor/main.py _carry_task_vetoes`, which is not run
    # here).
    vetoes = [VetoRecordEntry.model_validate(v) for v in scene["task"]["context"]["vetoes"]]
    against = case["again"] if case["again"] is not None else format_prior_vetoes_block(vetoes, lang)
    weighed = EthicalDMAResult.model_validate_json(case["weighed"])
    read = IDMAResult.model_validate_json(case["read"])
    for_drafter = EnhancedDMAInputs.model_validate(
        {
            "original_thought": thought,
            "processing_context": context,
            "ethical_pdma_result": weighed,
            "idma_result": read,
            "permitted_actions": case["offered"],
            "current_thought_depth": thought.thought_depth,
            "max_rounds": WorkflowConfig.model_validate({}).max_rounds,
            "conscience_feedback": {"retry_guidance": against} if against else None,
        }
    )
    draft = ASPDMALLMResult.model_validate({"selected_action": "speak", "reasoning": "r", "speak_content": "c"})

    registry = Mock()
    registry.get_services_by_type.return_value = []
    of_template = agent["action_selection_pdma_overrides"]
    pdma: Any = EthicalPDMAEvaluator(service_registry=registry, prompt_overrides=agent["pdma_overrides"])
    idma: Any = IDMAEvaluator(service_registry=registry)
    drafter: Any = ActionSelectionPDMAEvaluator(service_registry=registry, prompt_overrides=of_template)
    asks: List[Obj] = []
    for evaluator, answer in ((pdma, weighed), (idma, read), (drafter, draft)):
        evaluator.fetch_original_task = AsyncMock(return_value=task)
        evaluator.call_llm_structured = model(asks, answer)
    found = drafter.context_builder
    found.pre_cache_context = AsyncMock(return_value=0)
    found._cached_task, found._tools_cached, found._cached_installable_tools = task, True, ""

    store = "ciris_engine.logic.infrastructure.handlers.action_record"
    gate = "ciris_engine.logic.infrastructure.authorization.dispatch_gate"
    with (
        patch.dict(os.environ, {"CIRIS_PREFERRED_LANGUAGE": lang}),
        patch(f"{store}.last_action_for_task", lambda *_: case["last"]),
        patch(f"{store}.action_record_for_task", lambda *_, **__: case["record"]),
        patch(f"{gate}.tools_granted_for", lambda _: frozenset(scene["tools"])),
    ):
        item = ProcessingQueueItem.from_thought(thought, task_images=[])
        await pdma.evaluate(item, context)
        await idma.evaluate(item, context)
        await drafter.evaluate(for_drafter)
    return asks


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    cases = json.load(sys.stdin)
    print(json.dumps([asyncio.run(asks_of(case)) for case in cases]))
