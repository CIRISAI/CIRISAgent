"""A guidance task carries an envelope issued to itself, never the deferred task's (#1394).

``resolve_deferral`` copies the deferred task's context. The copy kept the
``envelope`` key, so the guidance task held an envelope naming another task,
the deployment envelope was never attached, and every tool call on the guidance
task, including context enrichment's ``wallet:get_statement``, failed the
subject check and was denied ``no_subject`` (Market 4, RATCHET 46474669073).
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest

from ciris_engine.logic.infrastructure.authorization.envelope_issuer import issue_deployment_envelope_from_cache
from ciris_engine.logic.infrastructure.authorization.envelope_reader import resolve_envelope_for_task_id
from ciris_engine.schemas.runtime.task_envelope import ToolCallOrigin, ToolInvocationSubject
from ciris_engine.schemas.services.authority_core import DeferralRequest, DeferralResponse
from tests.ciris_engine.logic.services.governance.test_wise_authority_service import (  # noqa: F401 - fixtures
    _insert_task_via_persist,
    auth_service,
    temp_db,
    time_service,
    wise_authority_service,
)


@pytest.mark.asyncio
async def test_guidance_task_envelope_names_the_guidance_task(wise_authority_service: Any, time_service: Any) -> None:
    await wise_authority_service.start()
    original_envelope = issue_deployment_envelope_from_cache(task_id="task-deferred").model_dump(mode="json")
    now = time_service.now().isoformat()
    _insert_task_via_persist(
        task_id="task-deferred",
        channel_id="test-channel",
        description="needs a Wise Authority",
        status="active",
        priority=5,
        created_at_iso=now,
        updated_at_iso=now,
        context={"correlation_id": "corr-1394", "envelope": original_envelope},
    )
    deferral_id = await wise_authority_service.send_deferral(
        DeferralRequest(
            task_id="task-deferred",
            thought_id="thought-deferred",
            reason="unsure",
            defer_until=time_service.now() + timedelta(hours=1),
            context={},
        )
    )
    from unittest.mock import AsyncMock

    # Signed: a resolution without a signature is refused. Only the cryptographic check is stubbed.
    wise_authority_service.auth_service.verify_deferral_resolution = AsyncMock(return_value=True)
    response = DeferralResponse(
        approved=True, reason="go ahead", wa_id="wa-2025-06-24-AUTH01", signature="dmVyaWZpZWQ=",
        signed_at="2026-12-04T00:00:00+00:00", signing_key_id="node-key",
    )
    assert await wise_authority_service.resolve_deferral(deferral_id, response) is True

    from ciris_engine.logic.persistence.models.tasks import _list_with_filter

    (guidance,) = [t for t in _list_with_filter({"agent_occurrence_id": "default"}) if t.parent_task_id == "task-deferred"]
    envelope = resolve_envelope_for_task_id(guidance.task_id)
    assert envelope is not None, "the guidance task is issued its own envelope"
    assert envelope.task_id == guidance.task_id
    assert envelope.envelope_id != original_envelope["envelope_id"]
    # The subject context enrichment builds for this task now validates.
    ToolInvocationSubject.for_task(
        task_id=guidance.task_id,
        thought_id="th_seed_guidance",
        handler_name="context_enrichment",
        origin=ToolCallOrigin.CONTEXT_ENRICHMENT,
        envelope=envelope,
    )
