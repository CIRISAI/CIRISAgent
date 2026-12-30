import asyncio
import json
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

import aiofiles
from pydantic import BaseModel

if TYPE_CHECKING:
    from ciris_engine.schemas.services.core import ServiceCapabilities

from ciris_engine.constants import UTC_TIMEZONE_SUFFIX
from ciris_engine.logic.persistence import (
    delete_tasks_by_ids,
    delete_thoughts_by_ids,
    get_all_tasks,
    get_task_by_id,
    get_tasks_by_status,
    get_thoughts_by_status,
    get_thoughts_by_task_id,
    get_thoughts_older_than,
)
from ciris_engine.logic.services.base_scheduled_service import BaseScheduledService
from ciris_engine.logic.utils.halt_latch import read_halt_latch, refuse_agent_send_under_halt, run_when_first_unhalted
from ciris_engine.logic.utils.localization import get_preferred_language, get_string
from ciris_engine.protocols.services.infrastructure.database_maintenance import DatabaseMaintenanceServiceProtocol
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.runtime.accord_halt import AgentSendSurface
from ciris_engine.schemas.runtime.enums import ServiceType, TaskStatus, ThoughtStatus

logger = logging.getLogger(__name__)

#: At most this often does the service ask persist for its maintenance pass. Persist's pass on
#: SQLite is a full `VACUUM; ANALYZE;` (persist 62): it rewrites the whole store through the WAL
#: and holds the store's one writer for as long as that takes, 3.5 s for a 300 MB store on a
#: phone. It used to run 60 s after every start and then hourly, so a phone, which starts the
#: agent on every launch, rewrote its store while the person was looking at the first screen.
#: `CIRIS_PERSIST_MAINTAIN_INTERVAL_S` overrides it; 0 runs the pass on every cycle.
PERSIST_MAINTAIN_INTERVAL_SECONDS = 24 * 3600.0
_PERSIST_MAINTAIN_ENV = "CIRIS_PERSIST_MAINTAIN_INTERVAL_S"
_PERSIST_MAINTAIN_STAMP = ".persist_maintained"


def persist_maintain_interval_seconds() -> float:
    raw = os.environ.get(_PERSIST_MAINTAIN_ENV, "").strip()
    if not raw:
        return PERSIST_MAINTAIN_INTERVAL_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        logger.warning("%s=%r is not a number of seconds; using the default", _PERSIST_MAINTAIN_ENV, raw)
        return PERSIST_MAINTAIN_INTERVAL_SECONDS


def persist_maintenance_due(stamp: Path, interval_s: float, now: Optional[float] = None) -> bool:
    """Whether persist's pass is due, by the stamp file's age. The stamp outlives the process:
    an agent that restarts ten times a day still runs one pass.

    No stamp is a store this build has not yet maintained: the stamp is made and the pass
    waits one interval, since a new store has nothing to reclaim. A stamp that cannot be read
    or written means the pass runs (the old behaviour), never that it is skipped for good.
    """
    if interval_s <= 0:
        return True
    now = time.time() if now is None else now
    try:
        age = now - stamp.stat().st_mtime
    except FileNotFoundError:
        try:
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.touch()
        except OSError as exc:
            logger.warning("persist maintenance stamp %s cannot be written (%s); running the pass", stamp, exc)
            return True
        return False
    except OSError as exc:
        logger.warning("persist maintenance stamp %s cannot be read (%s); running the pass", stamp, exc)
        return True
    return age >= interval_s or age < 0  # a stamp from the future (clock set back) does not hold the pass off


class DatabaseMaintenanceService(BaseScheduledService, DatabaseMaintenanceServiceProtocol):
    """
    Service for performing database maintenance tasks like cleanup and archiving.
    """

    def __init__(
        self,
        time_service: TimeServiceProtocol,
        archive_dir_path: str = "data_archive",
        archive_older_than_hours: int = 24,
        config_service: Optional[Any] = None,
        db_path: Optional[str] = None,
        bus_manager: Optional[Any] = None,
    ) -> None:
        # Initialize BaseScheduledService with hourly maintenance interval
        # Use 60s first_run_delay to ensure adapters are registered before notifications
        super().__init__(
            time_service=time_service,
            run_interval_seconds=3600,  # Run every hour
            first_run_delay_seconds=60.0,  # Wait 60s before first run to avoid startup race conditions
        )
        self.time_service = time_service
        self.archive_dir = Path(archive_dir_path)
        self.archive_older_than_hours = archive_older_than_hours
        self.config_service = config_service
        self.db_path = db_path
        self.bus_manager = bus_manager
        self._archiving = asyncio.Lock()

        # Tracking variables for metrics
        self._cleanup_runs = 0
        self._records_deleted = 0
        self._vacuum_runs = 0
        self._archive_runs = 0
        self._last_cleanup_duration = 0.0
        self._start_time = time_service.now()

    async def _run_scheduled_task(self) -> None:
        """
        Execute scheduled maintenance tasks.

        This is called periodically by BaseScheduledService.
        """
        await self._perform_periodic_maintenance()

    async def _perform_periodic_maintenance(self) -> None:
        """Run periodic maintenance tasks including stale task cleanup."""
        logger.info("Periodic maintenance tasks starting.")
        # Increment vacuum operations counter for periodic maintenance
        self._vacuum_runs += 1

        # 2.9.0 Lane D D2: delegate generic DB maintenance (vacuum +
        # archive of expired telemetry/incident/federation_keys/secrets
        # rows) to persist's typed umbrella. The agent-specific
        # cleanups below (stale wakeup tasks, orphaned active tasks)
        # stay in this service — they're business logic over agent
        # tables, not generic DB ops.
        await self._invoke_persist_maintenance()

        # CC 4.2.1.1: under a standing constitutional halt the agent's tasks and
        # thoughts are frozen, not stale. Both sweeps below are age-based (5
        # minutes) and would complete or delete every held task — and the stale
        # notice they send is the agent speaking. Skip them; they run again on
        # the next cycle after the halt ends.
        halt = await read_halt_latch()
        if halt.halted:
            logger.info(f"Stale-task sweeps skipped: tasks are held by a constitutional halt ({halt.refusal_reason()})")
            logger.info("Periodic maintenance tasks completed.")
            return

        # Clean up stale wakeup/shutdown tasks from dead occurrences
        # This is critical for multi-occurrence deployments where an occurrence
        # may die mid-wakeup, leaving shared tasks in ACTIVE state forever
        await self._cleanup_stale_wakeup_tasks()

        # Clean up old active tasks that may have been orphaned
        await self._cleanup_old_active_tasks()

        await self._forget_people()
        await self._let_old_logs_go()

        logger.info("Periodic maintenance tasks completed.")

    async def _forget_people(self) -> None:
        """Forget everybody whose agreement has ended (consent/forgetting.py).

        The archive is read and written there too, so not while a start is still filling it.
        """
        consent = getattr(self.bus_manager, "consent_service", None)
        if consent is not None:
            try:
                async with self._archiving:
                    await consent.cleanup_expired()
            except Exception as e:  # noqa: BLE001 - the records say what is left to do; the next hour goes on with it
                logger.error(f"People whose agreement has ended are not all forgotten yet: {type(e).__name__}: {e}")

    async def _let_old_logs_go(self) -> None:
        """What people write to the agent can stand in its log, so a log file is kept 14 days."""
        from ciris_engine.logic.utils.logging_config import let_old_logs_go

        await asyncio.to_thread(let_old_logs_go, self.time_service.now())

    async def _invoke_persist_maintenance(self) -> None:
        """Call engine.maintain() — persist's umbrella for vacuum +
        archive-expired across telemetry, incidents, federation_keys,
        secrets_access_log. Idempotent; logs the stats payload at INFO so
        the maintenance window is observable.

        The call blocks until the vacuum and the archive are done, so it
        runs on a worker thread: on the event loop it stopped every API
        answer for the whole pass (2.1 s on a phone on 3.0.8, caught by
        the stall watchdog with this frame on the loop thread).

        Graceful skip if persist engine isn't wired yet (e.g., early
        boot or test fixtures that bypass initialize_database).
        """
        from ciris_engine.logic.persistence import get_persist_engine

        engine = get_persist_engine()
        if engine is None:
            logger.debug("persist engine not wired; skipping engine.maintain()")
            return

        from ciris_engine.logic.utils.path_resolution import get_data_dir

        stamp = get_data_dir() / _PERSIST_MAINTAIN_STAMP
        interval_s = persist_maintain_interval_seconds()
        if not persist_maintenance_due(stamp, interval_s):
            logger.info("persist.maintain() not due: it runs at most every %.0f h (stamp %s)", interval_s / 3600, stamp)
            return

        try:
            import json as _json

            # engine.maintain() returns a JSON string with vacuum +
            # archive stats per module.
            blob = await asyncio.to_thread(engine.maintain)
            stats = _json.loads(blob) if isinstance(blob, str) else blob
            logger.info(
                "persist.maintain() complete: vacuum_ms=%s archive_total=%s elapsed_ms=%s",
                stats.get("vacuum", {}).get("elapsed_ms"),
                stats.get("archive", {}).get("total_removed"),
                stats.get("elapsed_ms"),
            )
            try:
                stamp.touch()
            except OSError as exc:
                logger.warning("persist maintenance stamp %s cannot be written: %s", stamp, exc)
        except Exception as exc:
            # Compacting needs as much free space as the database is big. A disk too full for that is soon too full for
            # any write: said 195 times as a warning over two weeks, until nothing could be stored (#1413).
            full = "disk is full" in str(exc) or "No space left" in str(exc)
            logger.log(
                logging.ERROR if full else logging.WARNING,
                "persist.maintain() failed (%s): %s",
                "the disk is too full to compact the database" if full else "non-fatal: agent cleanup still runs",
                exc,
            )

    async def _on_stop(self) -> None:
        """Stop hook for cleanup."""
        await self._final_cleanup()

    async def _final_cleanup(self) -> None:
        """Final cleanup before shutdown."""
        logger.info("Final maintenance cleanup executed.")

    def _get_archive_size_mb(self) -> float:
        """Calculate archive directory size in MB."""
        if not self.archive_dir.exists():
            return 0.0
        total_size = sum(f.stat().st_size for f in self.archive_dir.rglob("*") if f.is_file())
        return total_size / (1024 * 1024)

    def _time_until_next_run(self) -> int:
        """Calculate seconds until next scheduled run."""
        if hasattr(self, "_next_run_time") and self._next_run_time:
            delta = (self._next_run_time - self.time_service.now()).total_seconds()
            return max(0, int(delta))
        return 0

    async def perform_startup_cleanup(self, time_service: Optional[TimeServiceProtocol] = None) -> None:
        """
        Performs database cleanup at startup:
        1. Removes orphaned active tasks and thoughts.
        2. Archives tasks and thoughts older than the configured threshold.
        3. Cleans up thoughts with invalid context.
        Logs actions taken.
        """
        from datetime import datetime, timedelta, timezone

        # Use provided time_service or fallback to instance time_service
        ts = time_service or self.time_service
        logger.info("Starting database cleanup")
        self.archive_dir.mkdir(parents=True, exist_ok=True)

        # --- Reclaim thoughts left PROCESSING by a dead process (#1018) ---
        # FIRST, deliberately: every later step reads thought status, and a
        # stranded PROCESSING row is what makes the rest of them wrong.
        await self._reclaim_orphaned_processing_thoughts()

        # --- Clean up thoughts with invalid/malformed context ---
        await self._cleanup_invalid_thoughts()

        # --- Clean up runtime-specific configuration from previous runs ---
        await self._cleanup_runtime_config()

        # --- Dedupe adapter configs with identical settings ---
        await self._dedupe_adapter_configs()

        # --- Clean up adapter configs without persist=True ---
        await self._cleanup_non_persistent_adapters()

        # --- Check for legacy covenant_metrics config (renamed to accord_metrics in 2.0.2) ---
        await self._check_legacy_covenant_config()

        # --- Clean up stale wakeup tasks from interrupted startups ---
        await self._cleanup_stale_wakeup_tasks()

        # --- Clean up old active tasks from previous runs ---
        await self._sweep_old_active_tasks_at_startup()

        # --- Clean up duplicate temporal edges (v1.5.6 PostgreSQL bug) ---
        await self._cleanup_duplicate_temporal_edges()

        # --- 1. Remove orphaned active tasks and thoughts ---
        orphaned_tasks_deleted_count = 0
        orphaned_thoughts_deleted_count = 0

        active_tasks = get_tasks_by_status(TaskStatus.ACTIVE)
        task_ids_to_delete: List[Any] = []

        for task in active_tasks:
            if not hasattr(task, "task_id"):
                logger.error(f"Item in active_tasks is not a Task object, it's a {type(task)}: {task}")
                continue  # Skip this item

            # CRITICAL: Multi-occurrence race condition protection
            # Skip tasks created within last 2 minutes to prevent deleting tasks
            # created by another occurrence that just started up
            task_created_at = datetime.fromisoformat(task.created_at.replace("Z", "+00:00"))
            task_age = ts.now() - task_created_at
            if task_age < timedelta(minutes=2):
                logger.debug(
                    f"Skipping orphan check for recent task {task.task_id} (age: {task_age}). "
                    "Will check in next cleanup cycle if still orphaned."
                )
                continue

            is_orphan = False
            if task.task_id.startswith("shutdown_") and task.parent_task_id is None:
                pass  # Shutdown tasks are valid root tasks
            elif task.parent_task_id:
                # CRITICAL: Pass task's own occurrence_id to find parent in same namespace
                # This prevents shared tasks from being marked as orphans in multi-occurrence setups
                parent_task = get_task_by_id(task.parent_task_id, task.agent_occurrence_id)
                if not parent_task or parent_task.status not in [TaskStatus.ACTIVE, TaskStatus.COMPLETED]:
                    is_orphan = True
            elif task.parent_task_id is None:
                # Root tasks without parents are allowed
                pass

            if is_orphan:
                logger.info(
                    f"Orphaned active task found: {task.task_id} ('{task.description}'). Parent missing or not active/completed. Marking for deletion."
                )
                task_ids_to_delete.append(task.task_id)

        if task_ids_to_delete:
            orphaned_tasks_deleted_count = delete_tasks_by_ids(task_ids_to_delete)
            logger.info(
                f"Deleted {orphaned_tasks_deleted_count} orphaned active tasks (and their thoughts via cascade)."
            )

        pending_thoughts = get_thoughts_by_status(ThoughtStatus.PENDING)
        processing_thoughts = get_thoughts_by_status(ThoughtStatus.PROCESSING)
        all_potentially_orphaned_thoughts = pending_thoughts + processing_thoughts
        thought_ids_to_delete_orphan: List[Any] = []

        for thought in all_potentially_orphaned_thoughts:
            # CRITICAL: Pass thought's own occurrence_id to find task in same namespace
            source_task = get_task_by_id(thought.source_task_id, thought.agent_occurrence_id)
            if not source_task or source_task.status != TaskStatus.ACTIVE:
                logger.info(
                    f"Orphaned thought found: {thought.thought_id} (Task: {thought.source_task_id} not found or not active). Marking for deletion."
                )
                thought_ids_to_delete_orphan.append(thought.thought_id)

        if thought_ids_to_delete_orphan:
            unique_thought_ids_to_delete = list(set(thought_ids_to_delete_orphan))
            count = delete_thoughts_by_ids(unique_thought_ids_to_delete)
            orphaned_thoughts_deleted_count += count
            logger.info(f"Deleted {count} additional orphaned active/processing thoughts.")

        logger.info(
            f"Orphan cleanup: {orphaned_tasks_deleted_count} tasks, {orphaned_thoughts_deleted_count} thoughts removed."
        )

        # Increment cleanup operations counter
        self._cleanup_runs += 1

        # --- 2. Archive thoughts older than configured hours ---
        # Tasks are now managed by TSDB consolidator, not archived here
        logger.info("Task archival skipped - tasks are now managed by TSDB consolidator")
        async with self._archiving:
            archived_thoughts_count = await self._archive_old_thoughts(ts.now())

        logger.info(f"Archival: 0 tasks, {archived_thoughts_count} thoughts archived and removed.")
        logger.info("Database cleanup completed")

    async def _archive_old_thoughts(self, now: datetime) -> int:
        """Move thoughts older than the configured hours into a file of the archive. Returns how many."""
        older_than_timestamp = (now - timedelta(hours=self.archive_older_than_hours)).isoformat()
        thoughts_to_archive = get_thoughts_older_than(older_than_timestamp)
        if not thoughts_to_archive:
            logger.info(f"No thoughts older than {self.archive_older_than_hours} hours found for archiving.")
            return 0

        thought_archive_file = self.archive_dir / f"archive_thoughts_{now.strftime('%Y%m%d_%H%M%S')}.jsonl"
        async with aiofiles.open(thought_archive_file, "w", encoding="utf-8") as f:
            for thought in thoughts_to_archive:
                await f.write(thought.model_dump_json() + "\n")
        archived = delete_thoughts_by_ids([thought.thought_id for thought in thoughts_to_archive])
        logger.info(
            f"Archived and deleted {archived} thoughts older than {self.archive_older_than_hours} hours "
            f"to {thought_archive_file}."
        )
        return archived

    async def _reclaim_orphaned_processing_thoughts(self) -> None:
        """Fail thoughts this occurrence left PROCESSING when it died (#1018).

        A process that is starting up cannot have anything genuinely in flight,
        so every ``PROCESSING`` row owned by THIS occurrence is by definition
        orphaned. Nothing reclaimed them before, and the consequence compounds:

          * The parent task stays ``ACTIVE`` forever.
          * ``get_tasks_needing_recovery_thought`` only recovers tasks with NO
            pending/processing thoughts — so the stuck row *suppresses the very
            recovery that would fix it*. A permanently-stuck thought is
            indistinguishable from a healthy in-flight one, and the longer it
            sits the healthier it looks.

        Of the shutdown seed thoughts in the reporting database, exactly one had
        ever reached ``completed``; every interrupted shutdown since January left
        a permanent artifact.

        FAILED, not PENDING. The thought died at an unknown point with unknown
        side effects already committed, so re-running it can duplicate them — and
        for a ``SHUTDOWN_SHARED_*`` seed that means re-executing a shutdown the
        operator asked for days ago. Failing states the outcome plainly and, by
        clearing the pending/processing set, restores the task's eligibility for
        the normal recovery path.

        SCOPED TO THIS OCCURRENCE. Another occurrence's ``PROCESSING`` rows may be
        genuinely in flight right now; reclaiming those would abort live work on
        a peer. This is the one claim a booting process can make safely, and it
        makes it only about itself.
        """
        from ciris_engine.logic.persistence.models.thoughts import get_thoughts_by_status, update_thought_status
        from ciris_engine.logic.utils.occurrence_utils import get_current_occurrence_id
        from ciris_engine.schemas.runtime.enums import ThoughtStatus

        try:
            occurrence_id = get_current_occurrence_id()
            stranded = get_thoughts_by_status(ThoughtStatus.PROCESSING, occurrence_id)
            if not stranded:
                logger.info("Orphan reclaim: no PROCESSING thoughts held by occurrence %r at startup.", occurrence_id)
                return

            reclaimed = 0
            for thought in stranded:
                try:
                    if update_thought_status(thought.thought_id, ThoughtStatus.FAILED, occurrence_id):
                        reclaimed += 1
                        logger.warning(
                            "Orphan reclaim: thought %s (task %s) was left PROCESSING by a dead process "
                            "-> FAILED. It cannot have been in flight: this process is still starting.",
                            thought.thought_id,
                            thought.source_task_id,
                        )
                except Exception as e:  # noqa: BLE001 - one bad row must not block boot
                    logger.error("Orphan reclaim: could not fail thought %s: %s", thought.thought_id, e)

            # Loud, with the denominator. "0 reclaimed" over 7 stranded rows is a
            # different fact from "0 stranded", and the two must not read alike.
            logger.warning(
                "Orphan reclaim: %d/%d stranded PROCESSING thoughts failed for occurrence %r. "
                "Their tasks are now eligible for recovery again.",
                reclaimed,
                len(stranded),
                occurrence_id,
            )
        except Exception as e:  # noqa: BLE001 - diagnostics must never block startup
            logger.error("Orphan reclaim failed (non-fatal, startup continues): %s", e)

    async def _cleanup_invalid_thoughts(self) -> None:
        """Clean up thoughts with invalid or malformed context.

        A thought is "invalid" when its persisted context can't be
        materialized into a ThoughtContext — an empty/NULL context, or one
        missing `task_id`/`correlation_id`. This is the same criteria the
        pre-2.9.0 raw-SQL pass used; `_persist_row_to_thought` yields
        `context is None` for exactly those rows.

        Deletion routes through persist's `thought_delete` (available since
        persist v1.5.20; the CIRISPersist#60 that once blocked this landed
        2026-05) via `delete_thoughts_by_ids`, which removes each thought
        leaves-first to satisfy the `parent_thought_id` self-FK.
        """
        from ciris_engine.logic.persistence.models.graph import get_persist_engine
        from ciris_engine.logic.persistence.models.thoughts import _list_with_filter, delete_thoughts_by_ids

        if get_persist_engine() is None:
            logger.debug("persist engine not wired; skipping _cleanup_invalid_thoughts")
            return

        logger.info("Cleaning up thoughts with invalid context...")
        try:
            all_thoughts = _list_with_filter({})
        except Exception as e:
            logger.error(
                f"Failed to enumerate thoughts for invalid-context cleanup: {e}",
                exc_info=True,
            )
            return

        # A thought is invalid when its context can't be materialized —
        # `_persist_row_to_thought` leaves `context is None` for exactly the
        # empty/NULL/missing-task_id/missing-correlation_id rows the legacy
        # SQL targeted. delete_thoughts_by_ids removes each leaves-first.
        invalid_ids = [t.thought_id for t in all_thoughts if t.context is None]

        total = 0
        if invalid_ids:
            try:
                total = delete_thoughts_by_ids(invalid_ids)
            except Exception as e:
                logger.error(
                    f"Failed to delete invalid thoughts: {e}",
                    exc_info=True,
                )

        if total:
            logger.info(f"Deleted {total} thought(s) with invalid context")
        else:
            logger.info("No thoughts with invalid context found")

    # Config patterns that should be cleaned up on startup (unless preserved)
    _ADAPTER_CONFIG_PREFIX = "adapter."
    _RUNTIME_CONFIG_PATTERNS = (_ADAPTER_CONFIG_PREFIX, "runtime.", "session.", "temp.")

    def _should_preserve_config(self, key: str, config_node: Any) -> tuple[bool, str]:
        """Check if a config should be preserved during cleanup.

        Args:
            key: The config key
            config_node: The config node object with updated_by attribute

        Returns:
            Tuple of (should_preserve, reason) where reason is logged if preserved
        """
        # Preserve configs created by system_bootstrap (essential configs)
        if config_node.updated_by == "system_bootstrap":
            return True, f"Preserving bootstrap config: {key}"

        # Adapter configs are handled separately by _cleanup_non_persistent_adapters
        # This method doesn't need to check them - they're deleted based on persist flag
        if key.startswith(self._ADAPTER_CONFIG_PREFIX) and config_node.updated_by == "runtime_adapter_manager":
            # Don't delete here - let _cleanup_non_persistent_adapters handle it
            return True, f"Adapter config handled by persist check: {key}"

        return False, ""

    async def _cleanup_runtime_config(self) -> None:
        """Clean up runtime-specific configuration from previous runs."""
        if not self.config_service:
            logger.warning("Cannot clean up runtime config - config service not available")
            return

        try:
            all_configs = await self.config_service.list_configs()
            deleted_count = await self._delete_ephemeral_configs(all_configs)
            self._log_cleanup_result(deleted_count)
        except Exception as e:
            logger.error(f"Failed to clean up runtime config: {e}", exc_info=True)

    async def _delete_ephemeral_configs(self, all_configs: Dict[str, Any]) -> int:
        """Delete ephemeral configs that should not persist across restarts.

        Args:
            all_configs: Dictionary of all config entries

        Returns:
            Count of deleted configs

        Note: Caller must ensure config_service is not None before calling.
        """
        assert self.config_service is not None  # Guaranteed by caller
        deleted_count = 0

        for key in all_configs:
            if not self._is_runtime_config(key):
                continue

            config_node = await self.config_service.get_config(key)
            if not config_node:
                continue

            should_preserve, reason = self._should_preserve_config(key, config_node)
            if should_preserve:
                logger.debug(reason)
                continue

            # Delete the ephemeral config
            graph_node = config_node.to_graph_node()
            await self.config_service.graph.forget(graph_node)
            deleted_count += 1
            logger.debug(f"Deleted runtime config node: {key}")

        return deleted_count

    def _is_runtime_config(self, key: str) -> bool:
        """Check if a config key matches runtime config patterns."""
        return any(key.startswith(pattern) for pattern in self._RUNTIME_CONFIG_PATTERNS)

    def _log_cleanup_result(self, deleted_count: int) -> None:
        """Log the result of config cleanup."""
        if deleted_count > 0:
            logger.info(f"Cleaned up {deleted_count} runtime-specific configuration entries from previous runs")
        else:
            logger.info("No runtime-specific configuration entries to clean up")

    def _find_adapter_ids_from_configs(self, all_configs: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        """Extract adapter IDs from config keys matching adapter.{id}.type pattern."""
        adapter_instances: Dict[str, Dict[str, Any]] = {}
        for key in all_configs:
            if key.endswith(".type") and key.startswith(self._ADAPTER_CONFIG_PREFIX):
                parts = key.split(".")
                if len(parts) == 3:
                    adapter_instances[parts[1]] = {"type_key": key}
        return adapter_instances

    async def _fetch_adapter_details(self, adapter_id: str, info: Dict[str, Any]) -> None:
        """Fetch and populate adapter details including config hash.

        Note: Caller must ensure config_service is not None before calling.
        """
        import hashlib
        import json

        assert self.config_service is not None  # Guaranteed by caller
        type_node = await self.config_service.get_config(f"{self._ADAPTER_CONFIG_PREFIX}{adapter_id}.type")
        config_node = await self.config_service.get_config(f"{self._ADAPTER_CONFIG_PREFIX}{adapter_id}.config")
        occurrence_node = await self.config_service.get_config(
            f"{self._ADAPTER_CONFIG_PREFIX}{adapter_id}.occurrence_id"
        )

        info["adapter_type"] = self._extract_config_value(type_node)
        info["config"] = self._extract_config_value(config_node)
        info["occurrence_id"] = self._extract_config_value(occurrence_node) or "default"
        info["created_at"] = getattr(type_node, "created_at", None) if type_node else None

        # Added since the last start, it is still the object it was written as; the store gives back plain values.
        config = info["config"]
        plain = config.model_dump(mode="json") if isinstance(config, BaseModel) else config
        config_str = json.dumps(plain, sort_keys=True) if plain else ""
        info["config_hash"] = hashlib.sha256(config_str.encode()).hexdigest()[:16]

    def _group_adapters_by_signature(
        self, adapter_instances: Dict[str, Dict[str, Any]]
    ) -> Dict[tuple[str, str, str], List[str]]:
        """Group adapters by (type, occurrence_id, config_hash) for deduplication."""
        groups: Dict[tuple[str, str, str], List[str]] = {}
        for adapter_id, info in adapter_instances.items():
            if not info.get("adapter_type"):
                continue
            group_key = (info["adapter_type"], info["occurrence_id"], info["config_hash"])
            groups.setdefault(group_key, []).append(adapter_id)
        return groups

    async def _delete_duplicate_adapters_in_group(
        self, group_key: tuple[str, str, str], adapter_ids: List[str], adapter_instances: Dict[str, Dict[str, Any]]
    ) -> int:
        """Delete all but the newest adapter in a duplicate group. Returns count deleted.

        IMPORTANT: Multi-occurrence safety - only processes groups belonging to the current occurrence.
        """
        if len(adapter_ids) <= 1:
            return 0

        # MULTI-OCCURRENCE SAFETY: Only process groups belonging to the current occurrence
        from ciris_engine.logic.utils.occurrence_utils import get_current_occurrence_id

        adapter_type, occurrence_id, _ = group_key
        current_occurrence_id = get_current_occurrence_id()

        if occurrence_id != current_occurrence_id:
            logger.debug(
                f"Skipping dedupe for adapter group (type={adapter_type}, occurrence={occurrence_id}) - "
                f"belongs to different occurrence than current ({current_occurrence_id})"
            )
            return 0

        adapter_ids_sorted = sorted(
            adapter_ids,
            key=lambda aid: adapter_instances[aid].get("created_at") or "",
            reverse=True,
        )
        to_delete = adapter_ids_sorted[1:]

        for adapter_id in to_delete:
            # skip_occurrence_check=True since we already verified the group belongs to current occurrence
            await self._delete_adapter_config_entries(adapter_id, skip_occurrence_check=True)
            logger.info(
                f"Deleted duplicate adapter config: {adapter_id} (type={adapter_type}, occurrence={occurrence_id})"
            )

        return len(to_delete)

    async def _dedupe_adapter_configs(self) -> None:
        """Remove duplicate adapter configs with identical settings.

        Keeps only the newest entry per (adapter_type, occurrence_id, config_hash).
        Adapters with DIFFERENT configs are preserved (valid multi-instance use case).
        """
        if not self.config_service:
            logger.debug("Cannot dedupe adapter configs - config service not available")
            return

        try:
            all_configs = await self.config_service.list_configs(prefix=self._ADAPTER_CONFIG_PREFIX)
            if not all_configs:
                return

            adapter_instances = self._find_adapter_ids_from_configs(all_configs)
            if not adapter_instances:
                return

            for adapter_id, info in adapter_instances.items():
                await self._fetch_adapter_details(adapter_id, info)

            groups = self._group_adapters_by_signature(adapter_instances)

            deleted_count = 0
            for group_key, adapter_ids in groups.items():
                deleted_count += await self._delete_duplicate_adapters_in_group(
                    group_key, adapter_ids, adapter_instances
                )

            if deleted_count > 0:
                logger.info(f"Deduped {deleted_count} duplicate adapter config(s)")

        except Exception as e:
            logger.error(f"Error deduping adapter configs: {e}", exc_info=True)

    async def _is_adapter_persistent(self, adapter_id: str) -> bool:
        """Check if an adapter has persist=True in its config.

        Note: Caller must ensure config_service is not None before calling.
        """
        assert self.config_service is not None  # Guaranteed by caller
        persist_node = await self.config_service.get_config(f"{self._ADAPTER_CONFIG_PREFIX}{adapter_id}.persist")
        persist_value = self._extract_config_value(persist_node)
        return persist_value is True

    async def _delete_non_persistent_adapters(self, adapter_ids: set[str]) -> int:
        """Delete adapter configs that are not marked for persistence.

        Args:
            adapter_ids: Set of adapter IDs to check

        Returns:
            Count of deleted adapters
        """
        deleted_count = 0
        for adapter_id in adapter_ids:
            if await self._is_adapter_persistent(adapter_id):
                logger.debug(f"Adapter {adapter_id} marked for persistence, keeping")
                continue

            logger.info(f"Deleting non-persistent adapter config: {adapter_id}")
            await self._delete_adapter_config_entries(adapter_id)
            deleted_count += 1

        return deleted_count

    async def _cleanup_non_persistent_adapters(self) -> None:
        """Remove adapter configs that don't have persist=True.

        On startup, delete adapter configs that were not marked for persistence.
        Only adapters with adapter.{adapter_id}.persist = True survive restart.
        """
        if not self.config_service:
            logger.debug("Cannot cleanup non-persistent adapters - config service not available")
            return

        try:
            all_configs = await self.config_service.list_configs(prefix=self._ADAPTER_CONFIG_PREFIX)
            if not all_configs:
                return

            adapter_instances = self._find_adapter_ids_from_configs(all_configs)
            if not adapter_instances:
                return

            deleted_count = await self._delete_non_persistent_adapters(set(adapter_instances.keys()))

            if deleted_count > 0:
                logger.info(f"Cleaned up {deleted_count} non-persistent adapter config(s)")

        except Exception as e:
            logger.error(f"Error cleaning up non-persistent adapters: {e}", exc_info=True)

    async def _check_legacy_covenant_config(self) -> None:
        """Check for legacy ciris_covenant_metrics config and log migration warning.

        In CIRIS 2.0.2, ciris_covenant_metrics was renamed to ciris_accord_metrics.
        This method detects old config entries and warns users to reconfigure.
        """
        if not self.config_service:
            return

        try:
            # Check for any config with the old adapter name
            old_configs = await self.config_service.list_configs(prefix="adapter.ciris_covenant_metrics.")
            if old_configs:
                logger.warning("=" * 70)
                logger.warning("[WARN] LEGACY CONFIG DETECTED: ciris_covenant_metrics")
                logger.warning("   This adapter was renamed to ciris_accord_metrics in CIRIS 2.0.2")
                logger.warning("   Please reconfigure the adapter through the setup wizard or update")
                logger.warning("   your .env file to use CIRIS_ACCORD_METRICS_* environment variables.")
                logger.warning(f"   Found {len(old_configs)} legacy config entries.")
                logger.warning("=" * 70)
        except Exception as e:
            logger.debug(f"Error checking legacy covenant config: {e}")

    # Ordered list of ConfigValue typed field names to check
    _CONFIG_VALUE_FIELDS: tuple[str, ...] = (
        "string_value",
        "dict_value",
        "int_value",
        "bool_value",
        "list_value",
        "float_value",
    )

    def _extract_typed_value(self, val: Any) -> tuple[bool, Any]:
        """Extract typed value from a ConfigValue structure.

        Args:
            val: A ConfigValue object with typed value fields

        Returns:
            Tuple of (found, value) where found is True if a typed value was extracted
        """
        for field_name in self._CONFIG_VALUE_FIELDS:
            if hasattr(val, field_name):
                field_value = getattr(val, field_name)
                if field_value is not None:
                    return True, field_value
        return False, None

    def _extract_config_value(self, config_node: Any) -> Any:
        """Extract the actual value from a ConfigNode."""
        if config_node is None:
            return None

        if not hasattr(config_node, "value"):
            return config_node

        val = config_node.value
        found, typed_value = self._extract_typed_value(val)
        return typed_value if found else val

    async def _delete_adapter_config_entries(self, adapter_id: str, skip_occurrence_check: bool = False) -> None:
        """Delete all config entries for an adapter instance.

        IMPORTANT: Multi-occurrence safety - only deletes configs belonging to the current occurrence
        unless skip_occurrence_check is True (used when we've already verified ownership).
        This prevents cross-contamination in shared database deployments.

        Args:
            adapter_id: The adapter ID to delete configs for
            skip_occurrence_check: If True, skip occurrence validation (caller already verified)
        """
        if not self.config_service:
            return

        # MULTI-OCCURRENCE SAFETY: Check occurrence ownership before deletion
        if not skip_occurrence_check:
            from ciris_engine.logic.utils.occurrence_utils import get_current_occurrence_id

            current_occurrence_id = get_current_occurrence_id()

            # Get the adapter's occurrence_id from the graph
            occurrence_key = f"adapter.{adapter_id}.occurrence_id"
            occurrence_node = await self.config_service.get_config(occurrence_key)
            saved_occurrence_id = self._extract_config_value(occurrence_node)

            # If there's a saved occurrence_id and it doesn't match current, refuse to delete
            if saved_occurrence_id is not None and saved_occurrence_id != current_occurrence_id:
                logger.warning(
                    f"MULTI-OCCURRENCE SAFETY: Refusing to delete adapter config for {adapter_id} - "
                    f"adapter belongs to occurrence '{saved_occurrence_id}', current is '{current_occurrence_id}'. "
                    f"This prevents cross-contamination in shared database deployments."
                )
                return

        keys_to_delete = [
            f"adapter.{adapter_id}.type",
            f"adapter.{adapter_id}.config",
            f"adapter.{adapter_id}.occurrence_id",
        ]

        # Also find any additional keys like adapter.{id}.{setting}
        all_configs = await self.config_service.list_configs(prefix=f"adapter.{adapter_id}.")
        for key in all_configs:
            if key not in keys_to_delete:
                keys_to_delete.append(key)

        for key in keys_to_delete:
            try:
                config_node = await self.config_service.get_config(key)
                if config_node:
                    graph_node = config_node.to_graph_node()
                    await self.config_service.graph.forget(graph_node)
            except Exception as e:
                logger.debug(f"Could not delete config {key}: {e}")

    async def _cleanup_old_active_tasks(self) -> None:
        """Mark old active tasks from previous runs as completed."""
        try:
            from ciris_engine.logic.persistence import update_task_status

            logger.info("Checking for old PENDING/ACTIVE tasks from previous runs")

            # Get current time
            current_time = self.time_service.now()

            # Routed through persist substrate (CIRISAgent#763). Persist's
            # task_list filter is equality-only, so iterate PENDING and
            # ACTIVE separately across the known occurrence set. Production
            # runs `default` and `__shared__` plus occasionally
            # `occurrence-<id>` for multi-occurrence deployments — we list
            # the full union via persist's task_list with each status
            # filter, then aggregate.
            from ciris_engine.logic.persistence.models.graph import get_persist_engine
            from ciris_engine.logic.persistence.models.tasks import _persist_row_to_task

            engine = get_persist_engine()
            if engine is None:
                logger.warning("persist engine not initialized — skipping old-active-task cleanup")
                return

            stale_tasks: List[Any] = []
            seen_task_ids: set[str] = set()

            for status_val in (TaskStatus.PENDING.value, TaskStatus.ACTIVE.value):
                # task_list with cursor-pagination over ALL occurrences:
                # leave occurrence filter unset to scan globally.
                last_ts = "9999-12-31T23:59:59Z"
                last_id = ""
                while True:
                    cursor_json = json.dumps({"version": "v1", "last_ts": last_ts, "last_id": last_id})
                    raw = engine.task_list(json.dumps({"status": status_val}), cursor_json, 200)
                    parsed = json.loads(raw) if isinstance(raw, str) else raw
                    items = (parsed.get("items") if isinstance(parsed, dict) else None) or []
                    if not items:
                        break
                    for row in items:
                        if not isinstance(row, dict):
                            continue
                        tid = str(row.get("task_id", ""))
                        if tid in seen_task_ids:
                            continue
                        seen_task_ids.add(tid)
                        try:
                            stale_tasks.append(_persist_row_to_task(row))
                        except Exception as inner_e:
                            logger.warning("Failed to materialize task %s during cleanup: %s", tid, inner_e)
                        last_ts = str(row.get("created_at", last_ts))
                        last_id = tid
                    if len(items) < 200:
                        break

            old_task_ids = []

            for task in stale_tasks:
                if not hasattr(task, "task_id"):
                    continue

                # Skip wakeup and shutdown tasks (handled by _cleanup_stale_wakeup_tasks)
                if (
                    task.task_id.startswith("WAKEUP_")
                    or task.task_id.startswith("VERIFY_IDENTITY_")
                    or task.task_id.startswith("VALIDATE_INTEGRITY_")
                    or task.task_id.startswith("EVALUATE_RESILIENCE_")
                    or task.task_id.startswith("ACCEPT_INCOMPLETENESS_")
                    or task.task_id.startswith("EXPRESS_GRATITUDE_")
                    or task.task_id.startswith("shutdown_")
                ):
                    continue

                # Check task age
                if isinstance(task.created_at, str):
                    task_created = datetime.fromisoformat(task.created_at.replace("Z", UTC_TIMEZONE_SUFFIX))
                else:
                    task_created = task.created_at

                # "From a previous run" means created before this process
                # started. The hourly periodic pass reuses this cleanup, and
                # the age test alone completed tasks THIS run was still
                # working on, then told their channel the agent had
                # restarted (#1264).
                if isinstance(self._start_time, datetime) and task_created >= self._start_time:
                    continue

                task_age = current_time - task_created
                # Mark tasks older than 5 minutes as completed
                is_old = task_age.total_seconds() > 300  # 5 minutes

                if is_old:
                    logger.info(
                        f"Found old active task from previous run: {task.task_id} (age: {task_age.total_seconds():.0f}s) - marking as completed"
                    )
                    old_task_ids.append(task.task_id)

            # Mark old tasks as completed and notify channels
            if old_task_ids:
                for task in stale_tasks:
                    if task.task_id in old_task_ids:
                        # CRITICAL: Use task's own occurrence_id, not hardcoded "default"
                        update_task_status(
                            task.task_id,
                            TaskStatus.COMPLETED,
                            task.agent_occurrence_id,
                        )
                        # Create audit entry for auto-completion
                        await self._audit_task_auto_complete(task)
                        # Send notification to the channel that the task was auto-completed
                        await self._notify_stale_task_completed(task)
                logger.info(f"Marked {len(old_task_ids)} old active tasks as completed")
            else:
                logger.info("No old PENDING/ACTIVE tasks found")

        except Exception as e:
            logger.error(f"Failed to clean up old active tasks: {e}", exc_info=True)

    async def _sweep_old_active_tasks_at_startup(self) -> None:
        """The startup old-task sweep, deferred while the halt latch cannot be read clear.

        CC 4.2.1.1: after a restart under a standing halt these "old" tasks are
        the held ones, waiting to re-deliberate. The node is usually not
        answering yet when startup cleanup runs, so read the latch: with no halt
        standing the sweep runs now, as it always did; otherwise it waits for
        the first reading that finds none, and is skipped if a halt was seen on
        the way. The stale WAKEUP/shutdown sweep is not deferred — it must run
        before a fresh wakeup (#1069) and touches only ceremony tasks.
        """
        if not (await read_halt_latch()).halted:
            await self._cleanup_old_active_tasks()
            return
        run_when_first_unhalted(self._deferred_old_task_sweep)
        logger.info("Old-task sweep deferred until the constitutional-halt latch reads clear")

    async def _deferred_old_task_sweep(self, halt_seen: bool) -> None:
        """The startup old-task sweep, run once the latch first reads clear."""
        if halt_seen:
            logger.info("Old-task sweep skipped: those tasks were held by a constitutional halt, not abandoned")
            return
        await self._cleanup_old_active_tasks()

    async def _notify_stale_task_completed(self, task: Any) -> None:
        """Send a notification to the channel that a stale task was auto-completed due to restart."""
        if not self.bus_manager:
            logger.debug("No bus_manager available - skipping stale task notification")
            return

        channel_id = getattr(task, "channel_id", None)
        if not channel_id:
            logger.debug(f"Task {task.task_id} has no channel_id - skipping notification")
            return

        # Skip internal/system channels
        if channel_id.startswith("__") or channel_id == "system":
            return

        # Check if communication service is available (prevents race condition during startup)
        if not self.bus_manager.communication.has_service_for_channel(channel_id):
            logger.debug(
                f"No communication service available for channel {channel_id} - "
                "skipping stale task notification (adapter may not be initialized yet)"
            )
            return

        # CC 4.2.1.1: the notice is the agent speaking, from a maintenance loop.
        if await refuse_agent_send_under_halt(AgentSendSurface.STALE_TASK_NOTICE, channel_id):
            return

        try:
            from ciris_engine.logic.infrastructure.authorization.reasoning_scope import reasoning_scope

            lang = get_preferred_language()
            msg = get_string(lang, "agent.restarted_stale_task")
            # Sent under the stale task's scope: the API adapter delivers a
            # message only to a request its own task owns. Unscoped, it went
            # FIFO to whatever request was waiting on the channel, and a
            # live question was answered with "I was restarted" (#1264).
            with reasoning_scope(task_id=task.task_id, thought_id=None, phase="stale_task_notice"):
                await self.bus_manager.communication.send_message_sync(
                    channel_id=channel_id,
                    content=msg,
                    handler_name="DatabaseMaintenanceService",
                )
            logger.info(f"Sent stale task notification to channel {channel_id}")
        except Exception as e:
            logger.warning(f"Failed to send stale task notification to {channel_id}: {e}")

    async def _audit_task_auto_complete(self, task: Any) -> None:
        """Create an audit entry for a task that was auto-completed by maintenance service.

        This creates a proper audit trail entry indicating the task was automatically
        completed due to being stale (older than 5 minutes from a previous run),
        rather than being completed by the TASK_COMPLETE handler.
        """
        if not self.bus_manager:
            logger.debug("No bus_manager available - skipping auto-complete audit")
            return

        if not hasattr(self.bus_manager, "audit_service") or not self.bus_manager.audit_service:
            logger.warning("No audit_service available - skipping auto-complete audit")
            return

        try:
            # Calculate task age for the audit record
            current_time = self.time_service.now()
            if isinstance(task.created_at, str):
                from datetime import datetime

                task_created = datetime.fromisoformat(task.created_at.replace("Z", UTC_TIMEZONE_SUFFIX))
            else:
                task_created = task.created_at
            task_age_seconds = (current_time - task_created).total_seconds()

            # Create audit event with all relevant task details
            await self.bus_manager.audit_service.log_event(
                event_type="handler_action_task_complete",
                event_data={
                    "handler_name": "DatabaseMaintenanceService",
                    "task_id": task.task_id,
                    "thought_id": None,  # No thought associated with auto-complete
                    "action": "task_complete",
                    "outcome": "auto_completed",
                    "completion_reason": "maintenance_auto_complete",
                    "auto_complete_reason": f"Task was stale (age: {task_age_seconds:.0f}s, threshold: 300s)",
                    "task_age_seconds": task_age_seconds,
                    "channel_id": getattr(task, "channel_id", None),
                    "agent_occurrence_id": getattr(task, "agent_occurrence_id", "default"),
                    "wa_authorized": False,  # Not authorized by WA, done by maintenance
                },
            )
            logger.debug(f"Created audit entry for auto-completed task {task.task_id}")
        except Exception as e:
            logger.warning(f"Failed to create audit entry for auto-completed task {task.task_id}: {e}")

    def _is_wakeup_or_shutdown_task(self, task_id: str) -> bool:
        """Check if a task ID matches wakeup or shutdown patterns."""
        prefixes = (
            "WAKEUP_",
            "VERIFY_IDENTITY_",
            "VALIDATE_INTEGRITY_",
            "EVALUATE_RESILIENCE_",
            "ACCEPT_INCOMPLETENESS_",
            "EXPRESS_GRATITUDE_",
            "shutdown_",
            "SHUTDOWN_",
        )
        return any(task_id.startswith(prefix) for prefix in prefixes)

    def _get_task_age_seconds(self, task: Any, current_time: Any) -> float:
        """Get task age in seconds, handling string timestamps."""
        if isinstance(task.created_at, str):
            from datetime import datetime

            task_created = datetime.fromisoformat(task.created_at.replace("Z", UTC_TIMEZONE_SUFFIX))
        else:
            task_created = task.created_at
        return float((current_time - task_created).total_seconds())

    def _collect_stale_items_from_task(
        self, task: Any, stale_task_ids: List[str], stale_thought_ids: List[str]
    ) -> None:
        """Collect stale thought IDs and task IDs from an old task."""
        thoughts = get_thoughts_by_task_id(task.task_id, task.agent_occurrence_id)
        for thought in thoughts:
            if thought.status in [ThoughtStatus.PENDING, ThoughtStatus.PROCESSING]:
                logger.info(
                    f"Found stale wakeup thought from old task {task.task_id}: "
                    f"{thought.thought_id} (status: {thought.status})"
                )
                stale_thought_ids.append(thought.thought_id)

        if task.status in [TaskStatus.PENDING, TaskStatus.ACTIVE]:
            logger.info(f"Found stale {task.status} wakeup task from previous run: {task.task_id}")
            stale_task_ids.append(task.task_id)

    async def _cleanup_stale_wakeup_tasks(self) -> None:
        """
        Clean up stale wakeup and shutdown thoughts from previous runs while preserving completed tasks for history.

        This prevents infinite loops where old PENDING/ACTIVE shutdown tasks with completed thoughts
        get reused on restart, causing the shutdown processor to wait forever for an LLM response.
        """
        try:
            logger.info("Checking for stale wakeup and shutdown tasks from previous runs")
            current_time = self.time_service.now()

            # Get all wakeup and shutdown related tasks from __shared__ occurrence
            all_tasks = get_all_tasks("__shared__")
            stale_tasks = [
                task
                for task in all_tasks
                if hasattr(task, "task_id") and self._is_wakeup_or_shutdown_task(task.task_id)
            ]

            stale_task_ids: List[str] = []
            stale_thought_ids: List[str] = []

            for task in stale_tasks:
                if self._get_task_age_seconds(task, current_time) > 300:  # 5 minutes
                    self._collect_stale_items_from_task(task, stale_task_ids, stale_thought_ids)

            if stale_thought_ids:
                deleted_thoughts = delete_thoughts_by_ids(stale_thought_ids)
                logger.info(f"Deleted {deleted_thoughts} stale wakeup thoughts from previous runs")

            if stale_task_ids:
                # CLEAR THE TASK'S OWN CHILDREN FIRST (CIRISAgent#1070).
                #
                # The delete was failing on `FOREIGN KEY constraint failed`
                # every boot, because the collected `stale_thought_ids` are the
                # thoughts this scan judged stale — not necessarily EVERY thought
                # holding a reference to the task. Any one it missed pins the
                # task, and the stale WAKEUP task then survives forever, which is
                # the state #1069's spinning agents boot into.
                #
                # Asking for the task's thoughts by task id removes the guesswork.
                for task_id in stale_task_ids:
                    child_ids = [th.thought_id for th in get_thoughts_by_task_id(task_id)]
                    if child_ids:
                        freed = delete_thoughts_by_ids(child_ids)
                        logger.info(
                            "Deleted %d child thought(s) still referencing stale wakeup task %s",
                            freed,
                            task_id,
                        )

                deleted_tasks = delete_tasks_by_ids(stale_task_ids)
                if deleted_tasks:
                    logger.info(f"Deleted {deleted_tasks} stale active wakeup task(s) from interrupted startups")
                else:
                    logger.error(
                        "Could NOT delete %d stale active wakeup task(s): %s — they remain ACTIVE and "
                        "a fresh wakeup will find them again on the next boot",
                        len(stale_task_ids),
                        stale_task_ids,
                    )

            if not stale_task_ids and not stale_thought_ids:
                logger.info("No stale wakeup tasks or thoughts found")

        except Exception as e:
            logger.error(f"Failed to clean up stale wakeup tasks: {e}", exc_info=True)

    async def _cleanup_duplicate_temporal_edges(self) -> None:
        """No-op shim — the v1.5.5 Postgres dedupe cleanup is no longer
        needed on 2.9.0 deployments.

        The original code targeted a placeholder-bug in persist v1.5.5
        edge_manager that produced duplicate TEMPORAL_NEXT/PREV edges on
        Postgres. CIRISAgent 2.9.0 pins persist >=1.6.0 which has the bug
        fixed for many minor versions. Any deployment that needed this
        cleanup ran it long ago when persist was on a 1.5.x line.

        The raw SQL (GROUP BY HAVING + per-source iteration + DELETE IN)
        was the last remaining `get_db_connection` consumer in
        database_maintenance. Removing it eliminates that touchpoint.
        Future dedupe runs (if needed) should ship as a one-off
        `tools/ops/` script, not runtime maintenance.
        """
        logger.debug("_cleanup_duplicate_temporal_edges: no-op on 2.9.0 (v1.5.5 dedupe shim)")

    def get_capabilities(self) -> "ServiceCapabilities":
        """Get service capabilities."""
        from ciris_engine.schemas.services.core import ServiceCapabilities

        return ServiceCapabilities(
            service_name="DatabaseMaintenanceService",
            actions=["cleanup", "archive", "maintenance"],
            version="1.0.0",
            dependencies=["TimeService"],
            metadata=None,
        )

    def get_service_type(self) -> ServiceType:
        """Get the service type enum value."""
        return ServiceType.MAINTENANCE

    def _get_actions(self) -> List[str]:
        """Get list of actions this service provides."""
        return ["cleanup", "archive", "maintenance"]

    def _check_dependencies(self) -> bool:
        """Check if all required dependencies are available."""
        return self.time_service is not None

    def _collect_custom_metrics(self) -> Dict[str, float]:
        """Collect database maintenance metrics."""
        metrics = super()._collect_custom_metrics()

        # Calculate database size
        db_size_mb = 0.0
        try:
            import os

            from ciris_engine.logic.persistence import get_sqlite_db_full_path

            db_path = get_sqlite_db_full_path()
            if os.path.exists(db_path):
                db_size_mb = os.path.getsize(db_path) / (1024 * 1024)
        except (OSError, IOError, ImportError):
            # Ignore file system and import errors when checking database size
            pass

        metrics.update(
            {
                "cleanup_runs": float(self._cleanup_runs),
                "records_deleted": float(self._records_deleted),
                "vacuum_runs": float(self._vacuum_runs),
                "archive_runs": float(self._archive_runs),
                "database_size_mb": db_size_mb,
                "last_cleanup_duration_s": self._last_cleanup_duration,
                "cleanup_due": 1.0 if self._is_cleanup_due() else 0.0,
                "archive_due": 1.0 if self._is_archive_due() else 0.0,
            }
        )

        return metrics

    def _is_cleanup_due(self) -> bool:
        """Check if cleanup is due."""
        # Placeholder - implement based on schedule
        return False

    def _is_archive_due(self) -> bool:
        """Check if archive is due."""
        # Placeholder - implement based on schedule
        return False

    async def get_metrics(self) -> Dict[str, float]:
        """
        Get all database maintenance metrics including base, custom, and v1.4.3 specific.
        """
        # Get all base + custom metrics
        metrics = self._collect_metrics()
        # Calculate database size
        db_size_mb = 0.0
        try:
            import os

            from ciris_engine.logic.persistence import get_sqlite_db_full_path

            db_path = get_sqlite_db_full_path()
            if os.path.exists(db_path):
                db_size_mb = os.path.getsize(db_path) / (1024 * 1024)
        except (OSError, IOError, ImportError):
            # Ignore file system and import errors when checking database size
            pass

        # Calculate uptime in seconds
        uptime_seconds = 0.0
        if hasattr(self, "_start_time") and self._start_time is not None:
            current_time = self.time_service.now()
            uptime_delta = current_time - self._start_time
            uptime_seconds = uptime_delta.total_seconds()

        # Add v1.4.3 specific metrics
        metrics.update(
            {
                "db_vacuum_operations": float(self._vacuum_runs),
                "db_cleanup_operations": float(self._cleanup_runs),
                "db_size_mb": db_size_mb,
                "db_maintenance_uptime_seconds": uptime_seconds,
            }
        )

        return metrics
