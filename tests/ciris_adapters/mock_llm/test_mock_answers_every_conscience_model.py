"""The mock LLM must answer every schema the conscience shards actually request.

History: the mock once answered only post-evaluation wrapper schemas while the shards requested the raw result
models, so every shard call in mock mode fell through to the generic reply and the shards passed on preset scores:
under the mock those checks never ran. Failing them closed (#1186) turned that into every action pondering in QA.

The three shards (FSD/CONSCIENCE_THREE_SHARDS.md) request their model through ``ShardConscience._ask(sink,
PromptStage.X, <Model>, context, ...)`` in ``ciris_engine/logic/conscience/shards.py``. The requested models are
collected from that source, so a new shard model without a mock answer fails here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import ciris_engine.logic.conscience.shards as conscience_shards
from ciris_adapters.mock_llm.responses import _RESPONSE_MAP, create_response

# A requested model is the class passed as the third positional argument of ``self._ask(``.
# ``response_model=response_model.__name__`` (a prompt field naming whichever model ``_ask`` was handed) is not a
# request and must not be collected.
_REQUESTED = sorted(
    set(
        re.findall(
            r"self\._ask\(\s*\w+\s*,\s*PromptStage\.\w+\s*,\s*([A-Z]\w*)\s*,",
            Path(conscience_shards.__file__).read_text(),
        )
    )
)


def test_the_shards_request_something():
    assert {"VoiceResult", "GovernanceRuleResult", "GovernanceRecordResult", "FidelityResult"} <= set(
        _REQUESTED
    ), _REQUESTED


@pytest.mark.parametrize("model_name", _REQUESTED)
def test_mock_answers_with_the_requested_model(model_name):
    model = getattr(conscience_shards, model_name)
    assert model in _RESPONSE_MAP, f"mock LLM has no handler for {model_name}; the shard would judge on nothing"
    answer = create_response(model, messages=[])
    assert isinstance(answer, model)
    # The default mock answer passes: a mock that fails a shard by default would ponder every QA action.
    assert answer.failures() == [], f"default mock {model_name} answer fails a slot: {answer.failures()}"
