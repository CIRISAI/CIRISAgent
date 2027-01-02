"""A Wise Authority's "no" is an answer, and the person who asked hears it (CIRISAgent#1549, #1206).

Before, ``resolve_deferral`` made the follow-up task only for an approval. A rejected deferral closed the deferred
task and nothing followed: the person had been told that somebody would look at it, and never learned the outcome. A
"modify" is stored as not approved as well, so the guidance a Wise Authority wrote with it was lost.

The follow-up of a "no" approves nothing: it carries no Wise Authority grant and no approval envelope.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock

import pytest

from ciris_engine.logic.infrastructure.authorization.envelope_issuer import issue_deployment_envelope_from_cache
from ciris_engine.logic.infrastructure.authorization.envelope_reader import resolve_envelope_for_task_id
from ciris_engine.logic.infrastructure.authorization.tool_approval import (
    PENDING_TOOL_APPROVAL_KEY,
    TOOL_APPROVAL_DETAIL_KEY,
    encode_tool_approval_detail,
    envelope_approves_tool,
)
from ciris_engine.schemas.runtime.enums import TaskStatus
from ciris_engine.schemas.runtime.task_envelope import EnvelopeIssuerKind
from ciris_engine.schemas.services.authority_core import DeferralRequest, DeferralResponse, resolution_without_a_reason
from tests.ciris_engine.logic.services.governance.test_wise_authority_service import (  # noqa: F401 - fixtures
    _insert_task_via_persist,
    auth_service,
    temp_db,
    time_service,
    wise_authority_service,
)

WA = "wa-2025-06-24-AUTH01"
TOOL = "shell_command"


async def _deferred(service: Any, time_service: Any, *, context: Optional[Dict[str, Any]] = None, **task: Any) -> str:
    await service.start()
    now = time_service.now().isoformat()
    _insert_task_via_persist(
        task_id="task-deferred",
        channel_id="test-channel",
        description="may I run the clean-up?",
        status="active",
        priority=5,
        created_at_iso=now,
        updated_at_iso=now,
        context={"correlation_id": "corr-1549", "user_id": "person-1", **(task.get("task_context") or {})},
    )
    deferral_id = await service.send_deferral(
        DeferralRequest(
            task_id="task-deferred",
            thought_id="thought-deferred",
            reason="unsure",
            defer_until=time_service.now() + timedelta(hours=1),
            context=context or {},
        )
    )
    # Signed: a resolution without a signature is refused. Only the cryptographic check is stubbed.
    service.auth_service.verify_deferral_resolution = AsyncMock(return_value=True)
    return str(deferral_id)


def _answer(approved: bool, reason: Optional[str]) -> DeferralResponse:
    return DeferralResponse(
        approved=approved,
        reason=reason,
        wa_id=WA,
        signature="dmVyaWZpZWQ=",
        signed_at="2026-12-04T00:00:00+00:00",
        signing_key_id="node-key",
    )


def _follow_ups() -> List[Any]:
    from ciris_engine.logic.persistence.models.tasks import _list_with_filter

    return [t for t in _list_with_filter({"agent_occurrence_id": "default"}) if t.parent_task_id == "task-deferred"]


def _context_of(task_id: str) -> Dict[str, Any]:
    import json

    from ciris_engine.logic.persistence.models.graph import get_persist_engine

    row = json.loads(get_persist_engine().task_get(task_id))
    context = row.get("context")
    return json.loads(context) if isinstance(context, str) else dict(context or {})


@pytest.mark.asyncio
async def test_a_no_makes_the_task_that_tells_the_person(wise_authority_service: Any, time_service: Any) -> None:
    deferral_id = await _deferred(wise_authority_service, time_service)

    assert await wise_authority_service.resolve_deferral(deferral_id, _answer(False, "not while backups run")) is True

    (follow_up,) = _follow_ups()
    assert follow_up.status is TaskStatus.PENDING
    assert follow_up.channel_id == "test-channel"
    assert "may I run the clean-up?" in follow_up.description
    assert "WA Response: Not approved. not while backups run" in follow_up.description
    assert "Let the person who asked know the answer." in follow_up.description


@pytest.mark.asyncio
async def test_a_no_without_a_reason_shows_no_invented_one(wise_authority_service: Any, time_service: Any) -> None:
    """The API writes "Resolved by <id>" where the Wise Authority wrote nothing; that is no reason to pass on."""
    deferral_id = await _deferred(wise_authority_service, time_service)

    assert await wise_authority_service.resolve_deferral(deferral_id, _answer(False, resolution_without_a_reason(WA)))

    (follow_up,) = _follow_ups()
    assert "WA Response: Not approved.\n" in follow_up.description
    assert "Resolved by" not in follow_up.description
    assert WA not in follow_up.description


def test_the_signed_default_reason_is_what_it_always_was() -> None:
    assert resolution_without_a_reason("wa-1") == "Resolved by wa-1"


@pytest.mark.asyncio
async def test_a_no_approves_nothing(wise_authority_service: Any, time_service: Any) -> None:
    """The deferral asked for a tool. Refused, the follow-up holds the deployment's envelope and no grant: the gate
    refuses the tool again, exactly as before the Wise Authority was asked."""
    deferral_id = await _deferred(
        wise_authority_service,
        time_service,
        context={PENDING_TOOL_APPROVAL_KEY: TOOL, TOOL_APPROVAL_DETAIL_KEY: encode_tool_approval_detail(None, TOOL)},
    )

    assert await wise_authority_service.resolve_deferral(deferral_id, _answer(False, "use the dry run instead"))

    (follow_up,) = _follow_ups()
    context = _context_of(follow_up.task_id)
    assert "wa_authorization" not in context
    assert getattr(follow_up.context, "wa_authorization", None) is None
    envelope = resolve_envelope_for_task_id(follow_up.task_id)
    assert envelope is not None and envelope.task_id == follow_up.task_id
    assert envelope.issuer.kind is not EnvelopeIssuerKind.WISE_AUTHORITY
    assert envelope_approves_tool(envelope, TOOL) is False
    # What the Wise Authority wrote with a "modify" goes on as their answer.
    assert "use the dry run instead" in follow_up.description


@pytest.mark.asyncio
async def test_an_approval_of_the_same_deferral_does_grant(wise_authority_service: Any, time_service: Any) -> None:
    """The other side of the test above, so that it cannot pass because nothing is ever granted."""
    deferral_id = await _deferred(
        wise_authority_service,
        time_service,
        context={PENDING_TOOL_APPROVAL_KEY: TOOL, TOOL_APPROVAL_DETAIL_KEY: encode_tool_approval_detail(None, TOOL)},
    )

    assert await wise_authority_service.resolve_deferral(deferral_id, _answer(True, "go ahead"))

    (guidance,) = _follow_ups()
    envelope = resolve_envelope_for_task_id(guidance.task_id)
    assert envelope is not None and envelope.issuer.kind is EnvelopeIssuerKind.WISE_AUTHORITY
    assert envelope_approves_tool(envelope, TOOL) is True
    assert "Not approved" not in guidance.description


@pytest.mark.asyncio
async def test_a_no_passes_on_no_earlier_grant(wise_authority_service: Any, time_service: Any) -> None:
    """The deferred task may itself be a guidance task holding a grant and a Wise Authority's envelope."""
    earlier = issue_deployment_envelope_from_cache(task_id="task-deferred").model_dump(mode="json")
    earlier["issuer"] = {"kind": "wise_authority", "issuer_id": WA}
    deferral_id = await _deferred(
        wise_authority_service,
        time_service,
        task_context={
            "envelope": earlier,
            "wa_authorization": {"wa_id": WA, "deferral_id": "older", "granted_at": "2026-12-01T00:00:00+00:00"},
        },
    )

    assert await wise_authority_service.resolve_deferral(deferral_id, _answer(False, "no"))

    (follow_up,) = _follow_ups()
    context = _context_of(follow_up.task_id)
    assert "wa_authorization" not in context
    assert context["envelope"]["envelope_id"] != earlier["envelope_id"]
    assert context["envelope"]["task_id"] == follow_up.task_id
    assert context["resolved_deferral_id"] == deferral_id
    assert context["original_task_id"] == "task-deferred"


@pytest.mark.asyncio
async def test_a_follow_up_that_cannot_be_made_leaves_the_no_recorded(
    wise_authority_service: Any, time_service: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    deferral_id = await _deferred(wise_authority_service, time_service)

    def _fails(**_: Any) -> None:
        raise RuntimeError("no room")

    monkeypatch.setattr(wise_authority_service, "_follow_up_on_a_no", _fails)

    assert await wise_authority_service.resolve_deferral(deferral_id, _answer(False, "no")) is True
    assert _follow_ups() == []
