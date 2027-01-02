#!/usr/bin/env python3
"""Writes texts/from_python.json: what the agent is told that stands in Python code and in no file of texts.

With --check it only compares, and fails when the code says something else by now. The Python brain stays the place where these are changed.
"""

import importlib
import inspect
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Dict

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "rust" / "texts" / "from_python.json"
sys.path.insert(0, str(ROOT))

#: Where prompts are put together. Every text constant of these is taken, by its name there.
MODULES = (
    "ciris_engine.logic.prompt_assembly.assembler",
    "ciris_engine.logic.prompt_assembly.segmenting",
    "ciris_engine.logic.prompt_assembly.variant_lines",
    "ciris_engine.logic.conscience.prompt_segments",
    "ciris_engine.logic.conscience.shard_prompts",
    "ciris_engine.logic.conscience.shards",
    "ciris_engine.logic.dma.idma",
    "ciris_engine.logic.dma.tkaspdma",
    "ciris_engine.logic.formatters.context_enrichment",
    "ciris_engine.logic.adapters.base_observer",
    "ciris_engine.schemas.dma.results",
)


def lines() -> Dict[str, str]:
    """Sentences, by the name of their constant."""
    from ciris_engine.logic.conscience.prompt_segments import IDMA_LINE_BY_OUTCOME
    from ciris_engine.logic.dma.action_selection.action_instruction_generator import ActionInstructionGenerator
    from ciris_engine.logic.dma.action_selection.context_builder import ActionSelectionContextBuilder

    # Called without the object they belong to, as is `tell` below: nothing of it goes into the text.
    reject: Callable[..., str] = ActionSelectionContextBuilder._get_reject_thought_guidance
    said = {
        "FIELDS_HEADING": ActionInstructionGenerator().generate_action_instructions([]),
        "REJECT_THOUGHT_GUIDANCE": reject(None),
        **{f"IDMA_LINE_{outcome.upper()}": text for outcome, text in IDMA_LINE_BY_OUTCOME.items()},
    }
    for module in map(importlib.import_module, MODULES):
        for name, text in vars(module).items():
            if name.isupper() and isinstance(text, str) and said.setdefault(name.lstrip("_"), text) != text:
                raise ValueError(f"two texts are called {name}")
    return dict(sorted(said.items()))


def schemas() -> Dict[str, str]:
    """The forms a model fills in, as they are sent to it."""
    from ciris_engine.logic.dma.tkaspdma import TKASPDMALLMResult
    from ciris_engine.schemas.conscience import shards
    from ciris_engine.schemas.dma.results import ASPDMALLMResult, EthicalDMAResult, IDMAResult

    of_shards = (shards.VoiceResult, shards.GovernanceRecordResult, shards.GovernanceRuleResult, shards.FidelityResult)
    forms = (EthicalDMAResult, IDMAResult, ASPDMALLMResult, *of_shards, TKASPDMALLMResult)
    return {form.__name__: json.dumps(form.model_json_schema(), ensure_ascii=False, indent=2) for form in forms}


def fields() -> Dict[str, str]:
    """What the drafter writes into which field, by act. For a deferral that stands in its file of prompts."""
    from ciris_engine.logic.dma.action_selection.action_instruction_generator import ActionInstructionGenerator
    from ciris_engine.schemas.runtime.enums import HandlerActionType

    generator = ActionInstructionGenerator()
    # A tool service with nothing granted: without one, a fault is told in place of the tools.
    generator._cached_tools, generator.granted_tools = {"none": {}}, frozenset()
    acts = [act for act in HandlerActionType if act != HandlerActionType.DEFER]
    return {act.value: generator._generate_schema_for_action(act) for act in acts}


def ponder() -> Dict[str, str]:
    """What a thought is told that follows a ponder, by its depth; `{task}` stands for what the task is about."""
    from ciris_engine.logic.handlers.control.ponder_handler import PonderHandler
    from ciris_engine.logic.runtime import component_builder
    from ciris_engine.schemas.config.essential import SecurityConfig

    built_with = re.search(r"max_rounds=(\d+)", inspect.getsource(component_builder))
    assert built_with, "the handler is built in another way by now"
    handler, thought = SimpleNamespace(max_rounds=int(built_with[1])), SimpleNamespace(content="", ponder_notes=None)
    tell: Callable[..., str] = PonderHandler._generate_ponder_follow_up_content
    told = {}
    for depth in range(1, SecurityConfig.model_fields["max_thought_depth"].default + 1):
        heading, told[str(depth)] = tell(handler, "{task}", [], depth, thought).split("\n\n", 1)
        assert heading == f"=== PONDER ROUND {depth} ===", heading
    return told


def from_python() -> str:
    from ciris_engine.logic.adapters import base_observer as observer
    from ciris_engine.logic.buses.prohibitions import (
        PROHIBITED_CAPABILITIES,
        ProhibitionSeverity,
        get_prohibition_severity,
    )
    from ciris_engine.schemas.resources import crisis

    never = ProhibitionSeverity.NEVER_ALLOWED
    of_code = {
        "lines": lines(),
        "schemas": schemas(),
        "fields": fields(),
        "ponder": ponder(),
        "marks": [*observer._OBSERVATION_MARKER_PATTERNS, *observer._AUTHORITY_TOKEN_PATTERNS],
        "headings": observer._FALLBACK_AUTHORITY_HEADERS,
        "heading_keys": observer.AUTHORITY_HEADER_KEYS,
        "never": [c for c in PROHIBITED_CAPABILITIES if get_prohibition_severity(c) == never],
        "module": [c for c in PROHIBITED_CAPABILITIES if get_prohibition_severity(c) != never],
        "countries": {token.value: name for token, name in crisis.COUNTRY_NAMES.items()},
        "aliases": crisis._COUNTRY_ALIASES,
        "helplines": crisis.HELPLINE_SECTION_LABEL,
        "emergency": crisis.EMERGENCY_SECTION_LABEL,
    }
    return json.dumps(of_code, ensure_ascii=False, indent=1) + "\n"


if __name__ == "__main__":
    new = from_python()
    if "--check" in sys.argv:
        sys.exit(0 if OUT.read_text(encoding="utf-8") == new else f"{OUT} is not what the code says: run {__file__}")
    OUT.write_text(new, encoding="utf-8")
