"""The history of somebody's consent holds what they changed, on a real store with two people in it."""

from datetime import datetime, timedelta, timezone
from typing import AsyncIterator

import pytest
import pytest_asyncio

from ciris_engine.logic.buses.memory_bus import MemoryBus
from ciris_engine.logic.persistence import add_graph_node
from ciris_engine.logic.registries.base import Priority, ServiceRegistry
from ciris_engine.logic.services.governance.consent import ConsentService
from ciris_engine.logic.services.governance.consent.dsar_automation import DSARAutomationService
from ciris_engine.logic.services.graph.memory_service import LocalGraphMemoryService
from ciris_engine.logic.services.lifecycle.time import TimeService
from ciris_engine.schemas.consent.core import ConsentCategory, ConsentRequest, ConsentStream
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.services.graph.memory import MemorySearchFilter
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType

ANA = "wa-2026-12-27-AAAAAA"
BEN = "wa-2026-12-27-BBBBBB"


@pytest_asyncio.fixture
async def memory(test_db: str) -> AsyncIterator[LocalGraphMemoryService]:
    service = LocalGraphMemoryService(db_path=test_db, time_service=TimeService())
    await service.start()
    yield service
    await service.stop()


@pytest.fixture
def consent(memory: LocalGraphMemoryService) -> ConsentService:
    registry = ServiceRegistry()
    registry.register_service(ServiceType.MEMORY, memory, priority=Priority.HIGH, capabilities=["search", "forget"])
    return ConsentService(time_service=TimeService(), memory_bus=MemoryBus(registry, TimeService()))


async def _chooses(consent: ConsentService, who: str, why: str) -> None:
    await consent.grant_consent(
        ConsentRequest(
            user_id=who, stream=ConsentStream.TEMPORARY, categories=[ConsentCategory.INTERACTION], reason=why
        )
    )


@pytest.mark.asyncio
async def test_everybody_reads_their_own_history(consent: ConsentService) -> None:
    await _chooses(consent, ANA, "Ana's reason")
    await _chooses(consent, BEN, "Ben's reason")

    assert [e.reason for e in await consent.get_audit_trail(ANA)] == ["Ana's reason"]
    assert [e.reason for e in await consent.get_audit_trail(BEN)] == ["Ben's reason"]
    assert await consent.get_audit_trail("wa-2026-12-27-CCCCCC") == []


@pytest.mark.asyncio
async def test_what_is_handed_out_on_request_is_their_own(consent: ConsentService) -> None:
    await _chooses(consent, ANA, "Ana's reason")
    await _chooses(consent, BEN, "Ben's reason")

    package = await DSARAutomationService(time_service=TimeService(), consent_service=consent).handle_access_request(
        BEN
    )

    assert [e.reason for e in package.consent_history] == ["Ben's reason"]


@pytest.mark.asyncio
async def test_an_old_entry_is_found_behind_many_of_others(
    consent: ConsentService, memory: LocalGraphMemoryService
) -> None:
    """The limit counts entries of the person asked for, not the newest ones of anybody."""
    await _chooses(consent, ANA, "Ana's reason")
    later = datetime.now(timezone.utc) + timedelta(minutes=1)
    for n in range(130):
        add_graph_node(
            GraphNode(
                id=f"consent_audit/of-ben-{n}",
                type=NodeType.AUDIT_ENTRY,
                scope=GraphScope.IDENTITY,
                attributes={"user_id": BEN, "service": "consent", "entry_id": f"of-ben-{n}"},
                updated_by="consent_manager",
                updated_at=later,
            ),
            TimeService(),
        )

    assert [e.reason for e in await consent.get_audit_trail(ANA)] == ["Ana's reason"]
    assert len(await consent.get_audit_trail(BEN, limit=120)) == 120


@pytest.mark.asyncio
async def test_a_search_gives_back_only_nodes_with_the_values_asked_for(memory: LocalGraphMemoryService) -> None:
    for name, colour, count in (("one", "red", 1), ("two", "red", 2), ("three", "blue", 1)):
        add_graph_node(
            GraphNode(
                id=f"memory/{name}",
                type=NodeType.CONCEPT,
                scope=GraphScope.LOCAL,
                attributes={"colour": colour, "count": count},
                updated_by="test",
            ),
            TimeService(),
        )

    async def found(**values: object) -> set[str]:
        return {n.id for n in await memory.search("", MemorySearchFilter(node_type="concept", attribute_values=values))}

    assert await found(colour="red") == {"memory/one", "memory/two"}
    assert await found(colour="red", count=1) == {"memory/one"}
    assert await found(shape="round") == set()
    assert len(await memory.search("", MemorySearchFilter(node_type="concept"))) == 3


@pytest.mark.asyncio
async def test_what_is_no_filter_asks_for_no_values(
    memory: LocalGraphMemoryService, caplog: pytest.LogCaptureFixture
) -> None:
    """The incident service looks for what its own store does not have with a type and a time (`_get_recent_incidents`)."""
    a_time_ago = datetime.now(timezone.utc) - timedelta(hours=1)
    assert await memory.search(NodeType.AUDIT_ENTRY, a_time_ago) == []  # type: ignore[arg-type]
    assert "Error searching graph" not in caplog.text
