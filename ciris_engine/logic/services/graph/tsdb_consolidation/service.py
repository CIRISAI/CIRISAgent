"""How long the agent's measurements stay.

Every value the agent records of itself is a node of the type `tsdb_data`. This service deletes those older than 14 days.

Until 3.1 it also had persist make summaries of every six hours, day, week and month. Nobody read them: the two places
that asked for them looked in scopes where there never was one.
"""

import asyncio
import logging
from datetime import timedelta
from typing import Dict, List

from ciris_engine.logic.services.base_scheduled_service import BaseScheduledService
from ciris_engine.protocols.services.graph.tsdb_consolidation import TSDBConsolidationServiceProtocol
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.services.graph_core import GraphScope, NodeType

logger = logging.getLogger(__name__)

MEASUREMENTS_KEPT = timedelta(days=14)
_EVERY = timedelta(hours=6)
#: So many go with one write, which every other write waits for.
_AT_ONCE = 500


class TSDBConsolidationService(BaseScheduledService, TSDBConsolidationServiceProtocol):
    """Lets old measurements go, every six hours."""

    def __init__(self, time_service: TimeServiceProtocol) -> None:
        # Not in the first minutes of a start: the person is looking at the screen then.
        super().__init__(
            time_service=time_service, run_interval_seconds=_EVERY.total_seconds(), first_run_delay_seconds=300.0
        )
        self._deleted = 0

    async def _run_scheduled_task(self) -> None:
        gone = await asyncio.to_thread(self._let_old_measurements_go)
        if gone:
            self._deleted += gone
            logger.info("Deleted %d measurement(s) older than %d days", gone, MEASUREMENTS_KEPT.days)

    def _let_old_measurements_go(self) -> int:
        from ciris_engine.logic.persistence.models.graph import get_persist_engine

        engine = get_persist_engine()
        before = (self._now() - MEASUREMENTS_KEPT).isoformat()
        gone = 0
        while engine is not None:
            deleted = int(
                engine.graph_delete_nodes_before(
                    GraphScope.LOCAL.value.upper(), NodeType.TSDB_DATA.value, before, _AT_ONCE
                )
            )
            gone += deleted
            if deleted < _AT_ONCE:
                break
        return gone

    def get_service_type(self) -> ServiceType:
        return ServiceType.TELEMETRY

    def _get_actions(self) -> List[str]:
        return ["delete_old_measurements"]

    def _check_dependencies(self) -> bool:
        return True

    async def get_metrics(self) -> Dict[str, float]:
        metrics = self._collect_metrics()
        metrics.update(
            {
                "tsdb_consolidations_total": float(self._task_run_count),
                "tsdb_datapoints_processed": float(self._deleted),
                "tsdb_uptime_seconds": metrics.get("uptime_seconds", 0.0),
            }
        )
        return metrics
