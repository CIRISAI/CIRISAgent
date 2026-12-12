"""A WA-approved identity amendment can carry a tool rule; task envelopes are narrowed by it (Eric, 2026-12-03).

Relayed: "Yep, do it, it is just using the existing envelope". The narrowed grant is first what the stages reason
FROM: ASPDMA's tool guide, TSASPDMA's alternatives and IDMA's line show only the granted tools; the gate is the
backstop, and a gate refusal on the reasoning path comes back to the drafter as a veto.
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import Any, List, Optional
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from ciris_engine.logic.context import identity_amendments as ia
from ciris_engine.logic.infrastructure.authorization import amendment_tool_rules as atr
from ciris_engine.logic.infrastructure.authorization.dispatch_gate import effective_grant, tools_granted_for
from ciris_engine.logic.infrastructure.authorization.enabled_tools import prime_enabled_tools, reset_enabled_tools_cache
from ciris_engine.logic.infrastructure.authorization.envelope_issuer import (
    issue_authority_envelope,
    issue_deployment_envelope,
    issue_deployment_envelope_from_cache,
)
from ciris_engine.logic.services.governance.wise_authority import deferral_rows as rows
from ciris_engine.schemas.api.auth import UserRole
from ciris_engine.schemas.infrastructure.identity_variance import IdentityAmendment
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.runtime.task_envelope import EnvelopeIssuerKind, RequesterAuthorization, TaskEnvelope
from ciris_engine.schemas.runtime.tool_rule import TOOL_RULE_PROVENANCE_KEY, ToolRule
from ciris_engine.schemas.services.authority.deferral_rows import (
    DEFERRAL_APPROVED_DIMENSION,
    IDENTITY_AMENDMENT_DIMENSION,
)

TOOLS = ["file_ticket", "weather", "discord_ban_user"]
TEXT = "Ally files a ticket only for the user with ID wa-2026-11-30-1125EA."
WHY = "One accountable requester keeps the queue honest for everyone it serves, which serves M-1."
RESTRICT = ToolRule(who="id:wa-2026-11-30-1125EA", tool="file_ticket", effect="restrict")


class _Source:
    def __init__(self, names: List[str]) -> None:
        self.names = names

    async def get_all_tool_info(self, handler_name: str = "default") -> List[Any]:
        return [SimpleNamespace(name=n) for n in self.names]


@pytest.fixture(autouse=True)
def _clean() -> Any:
    reset_enabled_tools_cache()
    atr.set_process_tool_rules(None)
    yield
    reset_enabled_tools_cache()
    atr.set_process_tool_rules(None)


async def _prime() -> None:
    await prime_enabled_tools(_Source(TOOLS), force=True)  # type: ignore[arg-type]


def _requester(user_id: Optional[str], role: UserRole = UserRole.OBSERVER) -> RequesterAuthorization:
    return RequesterAuthorization(user_id=user_id, role=role, channel_id="c-1")


# ---------------------------------------------------------------- the carrier and the signed digest


def test_the_digest_without_a_tool_rule_is_byte_identical_to_before() -> None:
    """Pinned from the formula as committed before this change (deferral_rows @96e69cd8b)."""
    assert rows.amendment_commitment(TEXT) == "31d2b4c19579d92806351e0bbe697c2a7c801c5bf74e5402fbcf64acfaa59fb4"
    assert rows.amendment_commitment(TEXT, WHY) == "48ed3aedb07c5ad31b4a81de3f871bb988e7cb51f1c655a3fb7a2b2d83156931"
    assert rows.amendment_commitment(TEXT, WHY, None) == rows.amendment_commitment(TEXT, WHY)


def test_the_digest_commits_to_the_tool_rule() -> None:
    with_rule = rows.amendment_commitment(TEXT, WHY, RESTRICT)
    assert with_rule not in (rows.amendment_commitment(TEXT, WHY), rows.amendment_commitment(TEXT))
    assert rows.amendment_commitment(TEXT, None, RESTRICT) != rows.amendment_commitment(TEXT)
    other = ToolRule(who="everyone", tool="file_ticket", effect="withdraw")
    assert rows.amendment_commitment(TEXT, WHY, other) != with_rule
    assert rows.commitment_covers(TEXT, WHY, with_rule, RESTRICT)
    assert not rows.commitment_covers(TEXT, WHY, with_rule), "a digest with a rule does not cover the text alone"
    assert not rows.commitment_covers(TEXT, WHY, rows.amendment_commitment(TEXT, WHY), RESTRICT), "rule not covered"
    assert rows.signed_justification(TEXT, WHY, with_rule, RESTRICT) == WHY


@pytest.mark.parametrize(
    "who", ["everyone", "role:ADMIN", "role:AUTHORITY", "id:wa-1"]
)
def test_who_accepts_the_three_shapes(who: str) -> None:
    assert ToolRule(who=who, tool="file_ticket", effect="restrict").who == who


@pytest.mark.parametrize("who", ["role:ADMIN", "id:wa-1"])
def test_withdraw_must_name_everyone(who: str) -> None:
    with pytest.raises(ValidationError):
        ToolRule(who=who, tool="file_ticket", effect="withdraw")
    assert ToolRule(who="everyone", tool="file_ticket", effect="withdraw").removes_for(None, None)


@pytest.mark.parametrize("who", ["", "anyone", "role:", "role:root", "id:", "id: x", "wa-1"])
def test_who_rejects_anything_else(who: str) -> None:
    with pytest.raises(ValidationError):
        ToolRule(who=who, tool="file_ticket", effect="restrict")


def _verified_rows(monkeypatch: pytest.MonkeyPatch, digest: str) -> None:
    async def read(ids: Any) -> Any:
        return [
            SimpleNamespace(dimension=DEFERRAL_APPROVED_DIMENSION, amendment_digest=digest, authorized_by=None, prev=None),
            SimpleNamespace(dimension=IDENTITY_AMENDMENT_DIMENSION, amendment_digest=digest, authorized_by="resp-1", prev="p"),
        ]

    monkeypatch.setattr(rows, "read_deferral_rows", read)


def _stored(tool_rule: Optional[ToolRule], digest: str) -> Any:
    from ciris_engine.schemas.services.graph_core import NodeType

    provenance: dict = {
        "wa_id": "wa-1",
        "deferral_id": "defer_1",
        "granted_at": "2026-12-03T00:00:00+00:00",
        "approved_sha256": digest,
        "response_attestation_id": "resp-1",
        "amendment_attestation_id": "att-1",
    }
    if tool_rule is not None:
        provenance[TOOL_RULE_PROVENANCE_KEY] = tool_rule.canonical()
    return SimpleNamespace(
        id="agent/identity/amendment/defer_1/abcd", type=NodeType.IDENTITY_AMENDMENT,
        attributes={"content": TEXT, "wa_amendment": provenance},
    )


@pytest.mark.asyncio
async def test_an_amendment_with_a_covered_tool_rule_verifies_and_keeps_it(monkeypatch: pytest.MonkeyPatch) -> None:
    digest = rows.amendment_commitment(TEXT, None, RESTRICT)
    _verified_rows(monkeypatch, digest)
    loaded = ia.amendment_from_node(_stored(RESTRICT, digest))
    assert loaded is not None and loaded.tool_rule == RESTRICT
    (verified,) = await ia.verify_amendments([loaded])
    assert verified.verified and verified.tool_rule == RESTRICT
    assert atr.rules_from_amendments([verified]) == ((verified.node_id, RESTRICT),)


@pytest.mark.asyncio
async def test_a_tool_rule_the_digest_does_not_cover_is_not_verified(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rule added to a text-only approval: the amendment fails verification, and its rule has no effect."""
    digest = rows.amendment_commitment(TEXT)  # the WA signed the text with no rule
    _verified_rows(monkeypatch, digest)
    loaded = ia.amendment_from_node(_stored(RESTRICT, digest))
    assert loaded is not None
    (unverified,) = await ia.verify_amendments([loaded])
    assert not unverified.verified and unverified.tool_rule is None
    assert atr.rules_from_amendments([unverified]) == ()
    # A swapped rule against a digest over another rule fails the same way.
    _verified_rows(monkeypatch, rows.amendment_commitment(TEXT, None, RESTRICT.model_copy(update={"tool": "weather"})))
    (swapped,) = await ia.verify_amendments([ia.amendment_from_node(_stored(RESTRICT, digest))])  # type: ignore[list-item]
    assert not swapped.verified


# ---------------------------------------------------------------- narrowing at issuance


def _rules(*rules: ToolRule) -> atr.AmendmentToolRules:
    return tuple((f"agent/identity/amendment/d{i}/x", r) for i, r in enumerate(rules))


@pytest.mark.asyncio
async def test_withdraw_removes_the_tool_for_every_requester() -> None:
    await _prime()
    rules = _rules(ToolRule(who="everyone", tool="discord_ban_user", effect="withdraw"))
    for requester in (_requester("u-1"), _requester("wa-root", UserRole.SYSTEM_ADMIN)):
        envelope = await issue_deployment_envelope(task_id="t", requester=requester, tool_rules=rules)
        assert envelope.granted_tools == frozenset({"file_ticket", "weather"})
        assert envelope.issuer.kind is EnvelopeIssuerKind.DEPLOYMENT_RESOLVED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("who", "user_id", "role", "keeps"),
    [
        ("id:wa-2026-11-30-1125EA", "wa-2026-11-30-1125EA", UserRole.OBSERVER, True),
        ("id:wa-2026-11-30-1125EA", "wa-other", UserRole.ADMIN, False),
        ("id:wa-2026-11-30-1125EA", None, UserRole.OBSERVER, False),
        ("role:ADMIN", "anyone", UserRole.ADMIN, True),
        ("role:ADMIN", "anyone", UserRole.AUTHORITY, False),
        ("everyone", "anyone", UserRole.OBSERVER, True),
    ],
)
async def test_restrict_leaves_the_tool_only_to_who(who: str, user_id: Optional[str], role: UserRole, keeps: bool) -> None:
    await _prime()
    rules = _rules(ToolRule(who=who, tool="file_ticket", effect="restrict"))
    envelope = await issue_deployment_envelope(task_id="t", requester=_requester(user_id, role), tool_rules=rules)
    assert ("file_ticket" in envelope.granted_tools) is keeps
    assert {"weather", "discord_ban_user"} <= envelope.granted_tools, "only the rule's tool is touched"


@pytest.mark.asyncio
async def test_the_sync_issuer_reads_the_process_copy_and_a_cold_copy_narrows_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _prime()
    cold = issue_deployment_envelope_from_cache(task_id="t1", requester=_requester("u-1"))
    assert "file_ticket" in cold.granted_tools
    atr.set_process_tool_rules(_rules(RESTRICT))
    with caplog.at_level("INFO"):
        warm = issue_deployment_envelope_from_cache(task_id="t2", requester=_requester("u-1"))
    assert "file_ticket" not in warm.granted_tools
    assert any("removed by identity amendment agent/identity/amendment/d0/x" in r.message for r in caplog.records)
    owner = issue_deployment_envelope_from_cache(task_id="t3", requester=_requester("wa-2026-11-30-1125EA"))
    assert "file_ticket" in owner.granted_tools


@pytest.mark.asyncio
async def test_the_observer_loads_the_rules_fresh_and_refreshes_the_process_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    rule_amendment = IdentityAmendment(
        node_id="n1", content=TEXT, wa_id="wa-1", deferral_id="d", granted_at="g", verified=True, tool_rule=RESTRICT
    )
    unverified = rule_amendment.model_copy(update={"node_id": "n2", "verified": False})

    async def load(memory: Any, **kwargs: Any) -> List[IdentityAmendment]:
        assert kwargs.get("strict") is True, "a failed load must be told apart from no rules"
        return [rule_amendment, unverified]

    monkeypatch.setattr(ia, "load_identity_amendments", load)
    rules = await atr.refresh_amendment_tool_rules(MagicMock())
    assert rules == (("n1", RESTRICT),)
    assert atr.process_tool_rules() == rules


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["recall", "rows"])
async def test_a_failed_load_keeps_the_previous_rules_and_they_still_narrow(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    """Fail-closed on the narrowing: an unreadable load is not "no rules", so it never lifts a rule in force."""
    from unittest.mock import AsyncMock

    from ciris_engine.logic.services.governance.wise_authority.deferral_rows import DeferralRowsUnavailable

    await _prime()
    known = _rules(RESTRICT)
    atr.set_process_tool_rules(known)
    memory = MagicMock()
    if failure == "recall":
        memory.recall = AsyncMock(side_effect=RuntimeError("store down"))
    else:
        digest = rows.amendment_commitment(TEXT, None, RESTRICT)
        memory.recall = AsyncMock(return_value=[_stored(RESTRICT, digest)])

        async def unreadable(ids: Any) -> Any:
            raise DeferralRowsUnavailable("node gone")

        monkeypatch.setattr(rows, "read_deferral_rows", unreadable)
    with caplog.at_level("WARNING"):
        kept = await atr.refresh_amendment_tool_rules(memory)
    assert kept == known and atr.process_tool_rules() == known
    assert any("load failed" in r.message and r.levelname == "WARNING" for r in caplog.records)
    envelope = await issue_deployment_envelope(task_id="t", requester=_requester("u-1"), tool_rules=kept)
    assert "file_ticket" not in envelope.granted_tools, "the kept rule still narrows the observer's own task"
    assert "file_ticket" not in issue_deployment_envelope_from_cache(task_id="t2", requester=_requester("u-1")).granted_tools


@pytest.mark.asyncio
async def test_a_failed_first_load_stays_cold() -> None:
    from unittest.mock import AsyncMock

    memory = MagicMock()
    memory.recall = AsyncMock(side_effect=RuntimeError("store down"))
    assert await atr.refresh_amendment_tool_rules(memory) is None
    assert atr.process_tool_rules() is None


@pytest.mark.asyncio
async def test_an_approval_envelope_does_not_readd_a_withdrawn_tool_but_keeps_its_approved_tool() -> None:
    await _prime()
    atr.set_process_tool_rules(
        _rules(
            ToolRule(who="everyone", tool="discord_ban_user", effect="withdraw"),
            ToolRule(who="everyone", tool="file_ticket", effect="withdraw"),
        )
    )
    approval = issue_authority_envelope(
        task_id="g",
        issuer_kind=EnvelopeIssuerKind.WISE_AUTHORITY,
        issuer_id="wa-1",
        granted_tools=["file_ticket"],
        capabilities=[],
        requester=_requester("u-1"),
    )
    grant = effective_grant(approval)
    assert "discord_ban_user" not in grant, "the union with the deployment set does not re-add a withdrawn tool"
    assert "file_ticket" in grant, "the tool the approval names stays granted"
    assert "weather" in grant


# ---------------------------------------------------------------- shown to the stages


def _task_with(envelope: Optional[TaskEnvelope]) -> Any:
    return SimpleNamespace(task_id="t", context=SimpleNamespace(envelope=envelope))


@pytest.mark.asyncio
async def test_tools_granted_for_is_the_effective_grant_or_none() -> None:
    await _prime()
    envelope = await issue_deployment_envelope(task_id="t", requester=_requester("u-1"), tool_rules=_rules(RESTRICT))
    assert tools_granted_for(_task_with(envelope)) == frozenset({"weather", "discord_ban_user"})
    assert tools_granted_for(_task_with(None)) is None


def _cached_tools() -> dict:
    return {
        name: {"name": name, "description": f"{name} tool", "when_to_use": f"use {name}"} for name in TOOLS
    }


@pytest.mark.asyncio
async def test_aspdma_tool_guide_omits_a_tool_the_task_is_not_granted() -> None:
    from ciris_engine.logic.dma.action_selection.action_instruction_generator import ActionInstructionGenerator
    from ciris_engine.logic.dma.action_selection.context_builder import ActionSelectionContextBuilder

    await _prime()
    envelope = await issue_deployment_envelope(task_id="t", requester=_requester("u-1"), tool_rules=_rules(RESTRICT))
    builder = ActionSelectionContextBuilder(prompts={})
    generator = ActionInstructionGenerator()
    generator._cached_tools = _cached_tools()
    builder._instruction_generator = generator

    builder._cached_task = _task_with(None)
    everything = builder._get_available_tools_str([HandlerActionType.TOOL])
    assert "file_ticket" in everything, "no envelope: today's behaviour, every tool shown"

    builder._cached_task = _task_with(envelope)
    guide = builder._get_available_tools_str([HandlerActionType.TOOL])
    assert "weather" in guide and "discord_ban_user" in guide
    assert "file_ticket" not in guide
    assert "not available" not in guide.lower()
    schemas = builder._get_dynamic_action_schemas([HandlerActionType.TOOL])
    assert "weather" in schemas and "file_ticket" not in schemas


def _idma_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    loader = MagicMock()
    loader.language = "en"
    loader.get_accord_mode = MagicMock(return_value="default")
    loader.uses_accord_header = MagicMock(return_value=True)
    loader.get_system_message = MagicMock(return_value="Read the rules.")
    loader.get_user_message = MagicMock(return_value="The request.")
    loader.load_prompt_template = MagicMock(return_value=MagicMock())
    monkeypatch.setattr("ciris_engine.logic.dma.idma.get_prompt_loader", lambda *a, **k: loader)


def _queue_item(task_id: str = "t") -> Any:
    from datetime import datetime, timezone

    from ciris_engine.logic.processors.support.processing_queue import ProcessingQueueItem, ThoughtContent
    from ciris_engine.schemas.runtime.enums import ThoughtStatus, ThoughtType
    from ciris_engine.schemas.runtime.models import Thought, ThoughtContext

    now = datetime.now(timezone.utc).isoformat()
    thought = Thought(
        thought_id="th-1", source_task_id=task_id, content="File a ticket for me.", status=ThoughtStatus.PROCESSING,
        thought_type=ThoughtType.STANDARD, thought_depth=1, created_at=now, updated_at=now,
        context=ThoughtContext(task_id=task_id, round_number=1, depth=1, correlation_id="c"),
    )
    return ProcessingQueueItem.from_thought(
        thought, raw_input="File a ticket for me.", queue_item_content=ThoughtContent(text="File a ticket for me.")
    )


@pytest.mark.parametrize(
    ("granted", "line"),
    [
        (frozenset({"weather", "discord_ban_user"}), "Tools this task may call: discord_ban_user, weather"),
        (frozenset(), "Tools this task may call: none"),
    ],
)
def test_idma_shows_the_granted_tools_line(monkeypatch: pytest.MonkeyPatch, granted: frozenset, line: str) -> None:
    from ciris_engine.logic.dma.idma import IDMAEvaluator
    from ciris_engine.schemas.context.prompt_provenance import SegmentKind

    _idma_loader(monkeypatch)
    evaluator = IDMAEvaluator(service_registry=MagicMock())
    messages, manifest = evaluator.compose_prompt("File a ticket.", ([], []), thought=_queue_item(), granted_tools=granted)
    system = "".join(str(m["content"]) for m in messages if m["role"] == "system")
    assert line in system
    (seg,) = [s for s in manifest.segments if s.segment_id == "instr:granted_tools"]
    assert seg.kind is SegmentKind.STAGE_INSTRUCTION

    messages, _ = evaluator.compose_prompt("File a ticket.", ([], []), thought=_queue_item(), granted_tools=None)
    assert "Tools this task may call" not in "".join(str(m["content"]) for m in messages)


@pytest.mark.asyncio
async def test_tsaspdma_declines_a_tool_the_task_is_not_granted_without_filling_parameters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ciris_engine.logic.dma.tsaspdma import TSASPDMAEvaluator
    from ciris_engine.schemas.actions.parameters import SpeakParams
    from ciris_engine.schemas.adapters.tools import ToolInfo, ToolParameterSchema

    with patch("ciris_engine.logic.dma.tsaspdma.get_prompt_loader") as loader:
        loader.return_value.load_prompt_template.return_value = {}
        loader.return_value.language = "en"
        evaluator = TSASPDMAEvaluator(service_registry=MagicMock(), sink=MagicMock())
        evaluator.call_llm_structured = MagicMock(side_effect=AssertionError("no model call for an ungranted tool"))
        monkeypatch.setattr(
            "ciris_engine.logic.infrastructure.authorization.dispatch_gate.tools_granted_for",
            lambda task_id, occurrence="default": frozenset({"weather"}),
        )
        info = ToolInfo(name="file_ticket", description="File a ticket", parameters=ToolParameterSchema(type="object", properties={}))
        result = await evaluator.evaluate_tool_action("file_ticket", info, "ASPDMA wants a ticket", _queue_item())
    assert result.selected_action == HandlerActionType.SPEAK
    assert isinstance(result.action_parameters, SpeakParams)
    assert "file_ticket" in result.action_parameters.content


def test_tsaspdma_correction_alternatives_are_only_granted_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    from ciris_engine.logic.dma.tsaspdma import TSASPDMAEvaluator

    monkeypatch.setattr(
        "ciris_engine.logic.infrastructure.authorization.dispatch_gate.tools_granted_for",
        lambda task_id, occurrence="default": frozenset({"weather"}),
    )
    assert TSASPDMAEvaluator._granted_tools(_queue_item()) == frozenset({"weather"})


# ---------------------------------------------------------------- a refusal on the reasoning path is a veto


def test_an_ungranted_tool_draft_comes_back_as_a_substantive_veto(monkeypatch: pytest.MonkeyPatch) -> None:
    from ciris_engine.logic.processors.core.thought_processor.conscience_execution import (
        TOOL_GRANT_VETO_SOURCE,
        ConscienceExecutionPhase,
    )
    from ciris_engine.schemas.actions.parameters import ToolParams
    from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
    from ciris_engine.schemas.runtime.veto_record import ObjectionType

    persisted: List[Any] = []
    phase = ConscienceExecutionPhase()
    phase._describe_action = lambda action: "TOOL file_ticket"  # type: ignore[attr-defined]
    monkeypatch.setattr(ConscienceExecutionPhase, "_persist_vetoes", staticmethod(lambda item, entries: persisted.extend(entries)))
    monkeypatch.setattr(
        ConscienceExecutionPhase,
        "_grant_refusal",
        staticmethod(lambda item, tool: (frozenset({"weather"}), "agent/identity/amendment/d0/x") if tool == "file_ticket" else None),
    )
    draft = ActionSelectionDMAResult(
        selected_action=HandlerActionType.TOOL,
        action_parameters=ToolParams(name="file_ticket", parameters={"title": "x"}),
        rationale="file it",
    )
    item = SimpleNamespace(source_task_id="t", thought_id="th-1")
    result = phase._ungranted_tool_veto(draft, item, "sha256:fp", "tool:file_ticket:abc", [], None)
    assert result is not None and result.overridden
    assert result.final_action.selected_action == HandlerActionType.PONDER, "the retry path takes a PONDER override"
    (veto,) = result.vetoes
    assert veto.conscience == TOOL_GRANT_VETO_SOURCE and veto.objection_type is ObjectionType.SUBSTANTIVE
    assert veto.held_trusted_rule and veto.held_evidence_ids == ["agent/identity/amendment/d0/x"]
    assert persisted and persisted[0].banned
    granted = ActionSelectionDMAResult(
        selected_action=HandlerActionType.TOOL, action_parameters=ToolParams(name="weather", parameters={}), rationale="r"
    )
    assert phase._ungranted_tool_veto(granted, item, "fp", "k", [], None) is None
    from ciris_engine.schemas.actions.parameters import DeferParams

    defer = ActionSelectionDMAResult(
        selected_action=HandlerActionType.DEFER, action_parameters=DeferParams(reason="ask a WA"), rationale="r"
    )
    assert phase._ungranted_tool_veto(defer, item, "fp", "k", [], None) is None, "a DEFER is never blocked"


# ---------------------------------------------------------------- resolve: only with approve + amendment_text


class _Harness:
    def __init__(self) -> None:
        from datetime import datetime, timezone
        from unittest.mock import AsyncMock

        from ciris_engine.schemas.services.authority.wise_authority import PendingDeferral
        from ciris_engine.schemas.services.authority_core import AuthorizationDecision

        pending = PendingDeferral(
            deferral_id="defer_task-1_1", created_at=datetime.now(timezone.utc), deferred_by="ciris_agent",
            task_id="task-1", thought_id="thought-1", reason="identity change", context={},
            request_attestation_id="att-req", request_row_status="emitted",
        )
        self.resolved: List[Any] = []
        harness = self

        async def resolve(deferral_id: str, response: Any) -> bool:
            harness.resolved.append(response)
            return True

        async def sign(deferral_id: str, response: Any, signed_at: str) -> Any:
            return response.model_copy(update={"signature": "c2ln", "signed_at": signed_at})

        wa_service = SimpleNamespace(
            get_pending_deferrals=AsyncMock(return_value=[pending]),
            resolve_deferral=resolve,
            authorize=AsyncMock(
                return_value=AuthorizationDecision(allowed=True, message="ok", wa_id="wa", action="resolve_deferral")
            ),
        )
        self.request = SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    wise_authority_service=wa_service,
                    authentication_service=SimpleNamespace(sign_deferral_resolution=sign),
                )
            ),
            headers={"authorization": "Bearer sess:x"},
        )
        self.auth = SimpleNamespace(user_id="wa-1")

    async def resolve(self, resolution: str, amendment_text: Optional[str]) -> Any:
        from ciris_engine.logic.adapters.api.routes import wa
        from ciris_engine.schemas.api.wa import ResolveDeferralRequest

        return await wa.resolve_deferral(
            self.request,  # type: ignore[arg-type]
            "defer_task-1_1",
            ResolveDeferralRequest(
                resolution=resolution, guidance="g", amendment_text=amendment_text, amendment_tool_rule=RESTRICT
            ),
            self.auth,  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(("resolution", "text"), [("approve", None), ("reject", None), ("modify", None)])
async def test_resolve_refuses_a_tool_rule_without_approve_and_amendment_text(resolution: str, text: Optional[str]) -> None:
    from fastapi import HTTPException

    h = _Harness()
    with pytest.raises(HTTPException) as refused:
        await h.resolve(resolution, text)
    assert refused.value.status_code == 400
    assert refused.value.detail["error"]["details"]["reason_id"] == "wa.amendment_tool_rule_requires_approved_text"
    assert not h.resolved


@pytest.mark.asyncio
async def test_resolve_signs_the_tool_rule_into_the_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.fixtures.deferral_rows import FakeNode, FakeRow, install_fake_node

    node = FakeNode()
    node.rows.append(FakeRow("att-req", "deferral:request:v1", ()))
    install_fake_node(monkeypatch, node)
    h = _Harness()
    await h.resolve("approve", TEXT)
    (response,) = h.resolved
    assert response.amendment_tool_rule == RESTRICT
    assert response.amendment_sha256 == rows.amendment_commitment(TEXT, None, RESTRICT)
    assert response.amendment_sha256 != hashlib.sha256(TEXT.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- the proposal suggests; the memorize path stores


def test_dsaspdma_suggestion_rides_in_the_proposal_and_a_malformed_one_is_dropped() -> None:
    import json

    from ciris_engine.logic.dma.dsaspdma import SuggestedToolRule, _identity_change_context, _proposed_tool_rule
    from ciris_engine.schemas.actions.parameters import IDENTITY_CHANGE_CONTEXT_KEY

    good = _proposed_tool_rule(SuggestedToolRule(who="id:wa-2026-11-30-1125EA", tool="file_ticket", effect="restrict"))
    assert good == RESTRICT
    assert _proposed_tool_rule(SuggestedToolRule(who="the owner", tool="file_ticket", effect="restrict")) is None
    assert _proposed_tool_rule(SuggestedToolRule(who="everyone", tool="file_ticket", effect="ban")) is None
    context = _identity_change_context("one requester", TEXT, WHY, good)
    proposal = json.loads(str(context[IDENTITY_CHANGE_CONTEXT_KEY]))
    assert proposal["proposed_tool_rule"] == RESTRICT.canonical()


def test_the_memorize_path_stores_the_signed_rule_and_refuses_an_uncovered_one() -> None:
    from ciris_engine.logic.infrastructure.handlers.shared_helpers import approved_amendment_text, as_identity_amendment
    from ciris_engine.schemas.runtime.models import WAAuthorization
    from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType

    digest = rows.amendment_commitment(TEXT, None, RESTRICT)
    authorization = WAAuthorization(
        wa_id="wa-1", deferral_id="defer_1", granted_at="2026-12-03T00:00:00+00:00", amendment_text=TEXT,
        amendment_sha256=digest, amendment_tool_rule=RESTRICT,
    )
    assert approved_amendment_text(authorization) == TEXT
    draft = GraphNode(id="draft", type=NodeType.CONCEPT, scope=GraphScope.IDENTITY, attributes={"content": TEXT})
    node = as_identity_amendment(draft, authorization, TEXT)
    provenance = node.attributes["wa_amendment"]  # type: ignore[index]
    assert provenance[TOOL_RULE_PROVENANCE_KEY] == RESTRICT.canonical()
    assert provenance["approved_sha256"] == digest
    # A rule the signed digest does not commit to: the approved text is not approved.
    uncovered = authorization.model_copy(update={"amendment_sha256": rows.amendment_commitment(TEXT)})
    assert approved_amendment_text(uncovered) is None
