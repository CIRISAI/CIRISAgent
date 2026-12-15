"""A DMA finds a shared coordination task from the occurrence that runs its thought.

2026-12-15 Linux desktop: SHUTDOWN_SHARED_20261215 lives under __shared__ while its seed
thought was transferred to 'default'; both DMAs logged "Task ... not found in persistence"
and reasoned without the task.
"""

from typing import Optional
from unittest.mock import MagicMock, patch

import pytest

from ciris_engine.logic.dma.base_dma import BaseDMA

# BaseDMA is abstract; a subclass with its abstract methods stubbed can be built.
_ConcreteDMA = type("_ConcreteDMA", (BaseDMA,), {name: (lambda *a, **k: None) for name in BaseDMA.__abstractmethods__})


@pytest.mark.asyncio
async def test_shared_task_is_found_from_the_running_occurrence() -> None:
    task = MagicMock(name="shared_task")

    def _get(task_id: str, occurrence_id: str = "default") -> Optional[MagicMock]:
        return task if occurrence_id == "__shared__" else None

    dma = object.__new__(_ConcreteDMA)  # only the method under test is used
    with patch("ciris_engine.logic.persistence.get_task_by_id", side_effect=_get) as get:
        got = await BaseDMA.fetch_original_task(dma, "SHUTDOWN_SHARED_20261215", "default")
    assert got is task
    assert [c.args[1] for c in get.call_args_list] == ["default", "__shared__"]


@pytest.mark.asyncio
async def test_an_occurrence_task_is_not_looked_up_twice() -> None:
    task = MagicMock(name="task")
    dma = object.__new__(_ConcreteDMA)  # only the method under test is used
    with patch("ciris_engine.logic.persistence.get_task_by_id", return_value=task) as get:
        assert await BaseDMA.fetch_original_task(dma, "t1", "default") is task
    assert get.call_count == 1
