"""The report on a person says how often they asked the agent something, and nothing that nobody counts."""

from datetime import datetime, timezone
from typing import Any

import pytest

from ciris_engine.logic.persistence import add_task
from ciris_engine.logic.services.governance.consent import ConsentService
from ciris_engine.logic.services.governance.consent.dsar_automation import DSARAutomationService
from ciris_engine.logic.services.lifecycle.time import TimeService
from ciris_engine.schemas.runtime.enums import TaskStatus
from ciris_engine.schemas.runtime.models import Task, TaskContext

ANA, BEN = "wa-2026-12-27-AAAAAA", "wa-2026-12-27-BBBBBB"


def _asks(person: str, channel: str, number: int) -> None:
    now = datetime.now(timezone.utc).isoformat()
    about = TaskContext(
        channel_id=channel,
        user_id=person,
        correlation_id=f"c{number}",
        parent_task_id=None,
        agent_occurrence_id="default",
    )
    add_task(
        Task(
            task_id=f"t{number}", channel_id=channel, description="d", status=TaskStatus.COMPLETED, context=about,
            created_at=now, updated_at=now,
        )  # fmt: skip
    )


@pytest.mark.asyncio
async def test_what_somebody_asked_is_counted_by_channel(persist_engine: Any) -> None:
    """It was 0 for everybody: the number came from summaries that were looked for where there are none. The examples of
    what they had contributed were three invented sentences, the same for everybody."""
    for number, (person, channel) in enumerate(
        [(ANA, "api_ana"), (BEN, "api_ben"), (ANA, "discord_1"), (ANA, "api_ana")]
    ):
        _asks(person, channel, number)
    consent = ConsentService(time_service=TimeService())
    await consent.they_wrote(ANA)
    report = await consent.get_impact_report(ANA)
    assert report.total_interactions == 3
    assert (report.patterns_contributed, report.users_helped, report.example_contributions) == (0, 0, [])
    service = DSARAutomationService(time_service=TimeService(), consent_service=consent)
    assert await service._get_interaction_summary(ANA) == {"api_ana": 2, "discord_1": 1, "total": 3}
    assert await service._get_interaction_summary("wa-nobody") == {"total": 0}
