"""Context enrichment reads the task's grant before the cache and before dispatch (CIRISAgent#1425).

A task's envelope names the tools enabled when the task was created. An adapter loaded afterwards registers its
enrichment tools at once, and enrichment lists every tool registered now. The v3.0.1 release build failed on what
followed: enrichment attempted `sample:list_items` for a task created 1.3 s before the adapter loaded, the gate
denied it (correctly) and two ERROR lines reached the incident log for a tool call the agent never chose. And
while another task's result sat in the cache, the same ungranted task was shown it with no gate decision at all.
"""

import logging
from typing import List

import pytest

from ciris_engine.logic.context.system_snapshot_helpers import _run_context_enrichment_tools, get_enrichment_cache
from ciris_engine.schemas.api.auth import UserRole
from ciris_engine.schemas.runtime.task_envelope import (
    ALL_TOOL_CAPABILITIES,
    DeploymentScope,
    EnvelopeIssuer,
    EnvelopeIssuerKind,
    EnvironmentTier,
    RequesterAuthorization,
    TaskEnvelope,
    ToolCallOrigin,
    ToolInvocationSubject,
)

TOOL = "test_list_items"
KEY = f"test:{TOOL}"


@pytest.fixture(autouse=True)
def _clear_cache():
    get_enrichment_cache().clear()
    yield
    get_enrichment_cache().clear()


def _subject(tools: List[str], task_id: str = "task-1") -> ToolInvocationSubject:
    envelope = TaskEnvelope(
        envelope_id=f"env-{task_id}",
        task_id=task_id,
        issued_at="2026-11-18T00:00:00Z",
        issuer=EnvelopeIssuer(kind=EnvelopeIssuerKind.DEPLOYMENT_RESOLVED),
        deployment=DeploymentScope(environment_tier=EnvironmentTier.QA, agent_id="ally", template="ally"),
        requester=RequesterAuthorization(user_id="user-1", role=UserRole.OBSERVER),
        granted_tools=frozenset(tools),
        capabilities=ALL_TOOL_CAPABILITIES,
    )
    return ToolInvocationSubject(
        origin=ToolCallOrigin.CONTEXT_ENRICHMENT,
        handler_name="context_enrichment",
        task_id=task_id,
        thought_id=f"th-{task_id}",
        envelope=envelope,
    )


@pytest.mark.asyncio
async def test_a_granted_task_still_gets_the_tool(mock_runtime_with_enrichment, mock_enrichment_tool_info):
    """The control: with the tool in the envelope the run is what it was, through the gate."""
    result = await _run_context_enrichment_tools(
        mock_runtime_with_enrichment, {"test": [mock_enrichment_tool_info]}, subject=_subject([TOOL])
    )
    assert result[KEY]["count"] == 3


@pytest.mark.asyncio
async def test_a_tool_the_envelope_does_not_name_is_not_attempted_and_nothing_reaches_the_incident_log(
    mock_runtime_with_enrichment, mock_enrichment_tool_service, mock_enrichment_tool_info, caplog
):
    """The release-build failure: the task predates the adapter, so its envelope does not name the tool."""
    caplog.set_level(logging.INFO)
    result = await _run_context_enrichment_tools(
        mock_runtime_with_enrichment, {"test": [mock_enrichment_tool_info]}, subject=_subject(["some_other_tool"])
    )
    assert result == {}, "no result and no error entry is put in the thought's context"
    mock_enrichment_tool_service.execute_tool.assert_not_called()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING], [r.getMessage() for r in caplog.records]
    assert "Left out 1 tool(s) this task's envelope does not grant: test:test_list_items" in caplog.text
    assert "[TOOL_GATE] DENIED" not in caplog.text


@pytest.mark.asyncio
async def test_another_tasks_cached_result_is_not_shown_to_a_task_that_was_not_granted_the_tool(
    mock_runtime_with_enrichment, mock_enrichment_tool_service, mock_enrichment_tool_info
):
    """The cache is keyed by tool alone. A granted task fills it; an ungranted task must not read it."""
    tools = {"test": [mock_enrichment_tool_info]}
    granted = await _run_context_enrichment_tools(mock_runtime_with_enrichment, tools, subject=_subject([TOOL], "task-a"))
    assert KEY in granted and get_enrichment_cache().get(KEY) is not None, "the cache holds task-a's result"

    ungranted = await _run_context_enrichment_tools(mock_runtime_with_enrichment, tools, subject=_subject([], "task-b"))
    assert ungranted == {}
    assert mock_enrichment_tool_service.execute_tool.call_count == 1, "one execution, task-a's"

    again = await _run_context_enrichment_tools(mock_runtime_with_enrichment, tools, subject=_subject([TOOL], "task-c"))
    assert KEY in again and mock_enrichment_tool_service.execute_tool.call_count == 1, "a granted task reads the cache"


@pytest.mark.asyncio
async def test_without_a_task_envelope_the_gate_decides_as_before(
    mock_runtime_with_enrichment, mock_enrichment_tool_info, caplog
):
    """No envelope to read (no subject): the tool goes to the dispatch gate, which refuses it at ERROR as it did.
    The check added here leaves a tool out only when an envelope says the task was not granted it."""
    caplog.set_level(logging.INFO)
    result = await _run_context_enrichment_tools(
        mock_runtime_with_enrichment, {"test": [mock_enrichment_tool_info]}, subject=None
    )
    assert "error" in result[KEY]
    assert "[TOOL_GATE] DENIED" in caplog.text and "Left out" not in caplog.text
