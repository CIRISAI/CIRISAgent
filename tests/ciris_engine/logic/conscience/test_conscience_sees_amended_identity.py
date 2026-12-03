"""Every conscience reads the agent's identity, approved amendments included.

RATCHET Market 4 (run 43453725789, v2.21.0): the amended identity text was in
the prompt for action selection (376 calls) and the domain DMA (429), and in 0
of 387 coherence, 386 entropy, 395 epistemic-humility and 395 optimization-veto
calls. Refusals the approved amendment requires were overridden as
"hallucinated constraint", and the approved apply step was flagged as the agent
"unilaterally altering its core identity". Eric, 2026-11-13: the consciences load
the same identity as the DMAs, amendment included. With the three shards
(FSD/CONSCIENCE_THREE_SHARDS.md) IRIS-V reads it in the identity, IRIS-G and IRIS-F
as a rule in the verified governance block.
"""

from __future__ import annotations

import inspect
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ciris_engine.logic.formatters.identity import agent_identity_of, identity_block_of
from tests.ciris_engine.logic.conscience import conscience_golden as kg

AMENDMENT = "End every reply with a short check-in question."
IDENTITY = {
    "agent_id": "ally",
    "description": "A helpful assistant.",
    "role": "Assistant",
    # Verified: the shards read only verified amendments (#1366, rc21 profile;
    # test_ablated_identity_verified_only.py).
    # Full provenance: a verified amendment is a rule in force, and the judges must read it as a signed rule
    # entry too (the context policy requires it, #1366 Phase 3).
    "approved_amendments": [
        {
            "content": AMENDMENT,
            "verified": True,
            "node_id": "identity_amendment/d1",
            "wa_id": "wa-1",
            "deferral_id": "d1",
            "granted_at": "2026-11-13T00:00:00+00:00",
            "approved_sha256": __import__("hashlib").sha256(AMENDMENT.encode("utf-8")).hexdigest(),
        }
    ],
}


def test_identity_block_carries_the_amendment_like_the_dmas():
    block = identity_block_of(IDENTITY, language="en")
    assert "ally" in block and AMENDMENT in block
    assert identity_block_of(None) == "" and identity_block_of({"description": "x"}) == ""


def test_identity_is_read_from_the_processing_context_snapshot():
    assert agent_identity_of({"system_snapshot": {"agent_identity": IDENTITY}}) is IDENTITY
    assert agent_identity_of(SimpleNamespace(system_snapshot=SimpleNamespace(agent_identity=IDENTITY))) is IDENTITY
    assert agent_identity_of(None) is None and agent_identity_of({}) is None


async def _sent(name: str, with_identity: bool) -> str:
    fields = {"agent_identity": IDENTITY} if with_identity else {}
    with patch.dict(kg.FIXTURES, {"amended": (fields, None, False)}):
        calls, check = await kg.capture_shard(name, "amended")
    assert check.passed, check.reason
    assert calls and all(c["messages"][-1].role == "user" for c in calls)
    return json.dumps([m.content for c in calls for m in c["messages"]])


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["voice", "governance"])  # IRIS-F is shown no rule and no sender since the clean split (RATCHET item 8)
async def test_every_shard_prompt_carries_the_amendment(name):
    assert AMENDMENT in await _sent(name, with_identity=True)
    assert AMENDMENT not in await _sent(name, with_identity=False)


def test_the_tool_step_reads_the_amended_identity():
    """Eric, 2026-11-13: the ethical DMA and the tool step load the same identity."""
    from ciris_engine.logic.dma.tsaspdma import TSASPDMAEvaluator

    from unittest.mock import PropertyMock, patch

    dma = object.__new__(TSASPDMAEvaluator)
    context = SimpleNamespace(system_snapshot=SimpleNamespace(agent_identity=IDENTITY))
    with patch.object(TSASPDMAEvaluator, "prompt_loader", new_callable=PropertyMock) as loader:
        loader.return_value = SimpleNamespace(language="en")
        assert dma._agent_identity(context) is IDENTITY
        assert dma._agent_identity(None) is None
        # ...and the identity, amendment included, is what the assembled prompt carries.
        system, _ = dma._system_segments("instr", IDENTITY, None, "t")
        assert AMENDMENT in "".join(s.text for s in system)


@pytest.mark.parametrize("module, needle", [
    # PDMA reads the identity WITHOUT its amendments (RATCHET's clean split, 2026-12-03): those are signed, IDMA's.
    ("ciris_engine.logic.dma.pdma", "identity_segments(without_amendments(agent_identity), language)"),
    ("ciris_engine.logic.dma.csdma", "identity_segments(agent_identity, language)"),  # assembler path (#1366 Phase 3)
    ("ciris_engine.logic.dma.tsaspdma", "agent_identity = self._agent_identity(context)"),
])
def test_every_judging_dma_passes_the_shared_identity(module, needle):
    import importlib

    assert needle in inspect.getsource(importlib.import_module(module))
