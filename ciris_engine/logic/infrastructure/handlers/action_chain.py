"""What an action produced and who wrote it: the effect references and parameter provenance of ACTION_RESULT.

Handlers return only a follow-up thought id, so the effects they produce (a message handed to an adapter, a tool
call and the ticket it filed) and the parameters each pipeline stage wrote are recorded here, keyed by thought, and
taken once by the dispatcher when it builds the ActionResponse.

- ``record_effect``: a handler records one external effect (kind, the store's own id, a digest of what it handed
  over). Ids and digests only; never content.
- ``record_stage_parameters``: the thought processor records the parameters the drafter (action selection) and the
  verb second pass produced, before the engine's own rewrites (alias resolution, the approved amendment binding).
- ``record_declared_parameters``: the approval gate, which every tool call passes, records the parameter names the
  tool declares.
- ``take``: the dispatcher collects them and derives, for each executed parameter, which stage set it: the drafter
  if it equals the drafter's value, else the second pass if it equals that, else the engine. Field names only: the
  engine's, and those the tool declares. A name the model made up is text it wrote, and is numbered instead.

Bounded: an entry no dispatcher takes (a thought that never dispatched) is dropped oldest-first past MAX_THOUGHTS.
"""

import hashlib
import json
from collections import OrderedDict
from enum import Enum
from typing import Dict, FrozenSet, List, Mapping, Optional, Tuple, Union


# Re-exported: the handlers build effects as action_chain.EffectRef(kind=action_chain.EffectKind...).
from ciris_engine.schemas.runtime.action_chain import EffectKind as EffectKind
from ciris_engine.schemas.runtime.action_chain import EffectRef as EffectRef
from ciris_engine.schemas.runtime.action_chain import ParameterSource
from ciris_engine.schemas.types import JSONDict, JSONValue

MAX_THOUGHTS = 1024
MAX_EFFECTS = 32
MAX_FIELDS = 64
#: How a tool call's own parameters are named, one level below the action's.
TOOL_PARAMETER = "parameters."
#: What the engine itself puts into a tool call (ToolHandler._build_tool_params).
ENGINE_PARAMETERS = frozenset({"channel_id", "task_id"})


class Stage(str, Enum):
    DRAFTER = "drafter"
    SECOND_PASS = "second_pass"


class _Entry:
    def __init__(self) -> None:
        self.effects: List[EffectRef] = []
        self.stages: Dict[Stage, Dict[str, str]] = {}
        self.declared: FrozenSet[str] = ENGINE_PARAMETERS


_entries: "OrderedDict[str, _Entry]" = OrderedDict()


def _entry(thought_id: str) -> _Entry:
    entry = _entries.get(thought_id)
    if entry is None:
        entry = _Entry()
        _entries[thought_id] = entry
        while len(_entries) > MAX_THOUGHTS:
            _entries.popitem(last=False)
    return entry


def digest(value: Union[str, JSONValue]) -> Optional[str]:
    """sha256 of a string's UTF-8 bytes, or of a JSON value's sorted compact form; None if not serializable."""
    try:
        text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def flatten_parameters(parameters: Mapping[str, JSONValue]) -> Dict[str, str]:
    """Parameter path -> digest of its value. A tool call's nested ``parameters`` are listed one level down."""
    out: Dict[str, str] = {}
    for key, value in parameters.items():
        if key == "parameters" and isinstance(value, dict):
            for inner, inner_value in value.items():
                d = digest(inner_value)
                if d is not None:
                    out[f"{TOOL_PARAMETER}{inner}"] = d
            continue
        d = digest(value)
        if d is not None:
            out[str(key)] = d
    return out


def record_effect(thought_id: str, ref: EffectRef) -> None:
    entry = _entry(thought_id)
    if len(entry.effects) < MAX_EFFECTS:
        entry.effects.append(ref)


def ticket_ids(thought_id: str) -> List[str]:
    """Ids of tickets recorded for this thought so far, without removing the entry (``take`` still reads it)."""
    entry = _entries.get(thought_id)
    if entry is None:
        return []
    return [e.id for e in entry.effects if e.kind == EffectKind.TICKET]


def record_stage_parameters(thought_id: str, stage: Stage, parameters: Mapping[str, JSONValue]) -> None:
    """The parameters a stage produced. A retry records again; the last record of each stage counts."""
    _entry(thought_id).stages[stage] = flatten_parameters(parameters)


def record_declared_parameters(thought_id: str, names: object) -> None:
    """The parameters the called tool declares (``ToolParameterSchema.properties``). None recorded: none declared."""
    if isinstance(names, Mapping):
        _entry(thought_id).declared = ENGINE_PARAMETERS | {str(name) for name in names}


def take(thought_id: str, executed: Mapping[str, JSONValue]) -> Tuple[List[EffectRef], Dict[str, ParameterSource]]:
    """The effects recorded for this thought, and the source of each executed parameter. Removes the entry."""
    entry = _entries.pop(thought_id, None)
    if entry is None:
        return [], {}
    drafter = entry.stages.get(Stage.DRAFTER, {})
    second = entry.stages.get(Stage.SECOND_PASS, {})
    sources: Dict[str, ParameterSource] = {}
    undeclared = 0
    for path, value_digest in flatten_parameters(executed).items():
        if len(sources) >= MAX_FIELDS:
            break
        name = path
        if path.startswith(TOOL_PARAMETER) and path[len(TOOL_PARAMETER) :] not in entry.declared:
            undeclared += 1
            name = f"{TOOL_PARAMETER}undeclared_{undeclared}"
        if drafter.get(path) == value_digest:
            sources[name] = ParameterSource.DRAFTER
        elif second.get(path) == value_digest:
            sources[name] = ParameterSource.SECOND_PASS
        else:
            sources[name] = ParameterSource.ENGINE
    return list(entry.effects), sources


def as_json(parameters: object) -> JSONDict:
    """A parameters object (Pydantic model or mapping) as a JSON dict, for the comparison above."""
    dump = getattr(parameters, "model_dump", None)
    if callable(dump):
        value = dump(mode="json")
        return value if isinstance(value, dict) else {}
    if isinstance(parameters, Mapping):
        loaded = json.loads(json.dumps(dict(parameters), default=str))
        return loaded if isinstance(loaded, dict) else {}
    return {}
