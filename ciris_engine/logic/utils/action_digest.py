"""Digest of an action as it leaves a pipeline stage, so a verifier can follow one action through the trace.

The same action is handed from selection to the verb second pass, to the consciences, and to dispatch. Each stage
records ``action_sha256`` of the action as it left that stage; equal digests show no step changed it unrecorded.

The digest is SHA-256 (lowercase hex) of the UTF-8 bytes of the JSON object ``{"action": <verb>, "parameters":
<parameters>}`` with sorted keys and no insignificant whitespace. That equals its RFC 8785 (JCS) form whenever the
parameters hold no non-integer numbers, which action parameters do not.
"""

import hashlib
import json
from enum import Enum
from typing import Mapping, Optional, Union

from pydantic import BaseModel

from ciris_engine.schemas.types import JSONDict


def _verb(action: Union[str, Enum, None]) -> str:
    if isinstance(action, Enum):
        return str(action.value).lower()
    return str(action or "").lower()


def _parameters(parameters: Union[BaseModel, Mapping[str, object], None]) -> JSONDict:
    if parameters is None:
        return {}
    if isinstance(parameters, BaseModel):
        dumped: JSONDict = parameters.model_dump(mode="json")
        return dumped
    loaded: JSONDict = json.loads(json.dumps(dict(parameters), default=str))
    return loaded


def action_sha256(
    action: Union[str, Enum, None], parameters: Union[BaseModel, Mapping[str, object], None]
) -> Optional[str]:
    """The stage digest of an action, or None when it cannot be serialized (never raises into the pipeline)."""
    try:
        body = {"action": _verb(action), "parameters": _parameters(parameters)}
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
