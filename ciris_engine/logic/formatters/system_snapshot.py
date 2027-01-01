from datetime import datetime, timezone
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ciris_engine.logic.utils.location_utils import get_user_location
from ciris_engine.schemas.processors.states import AgentState
from ciris_engine.schemas.runtime.system_context import ContinuitySummary, SystemSnapshot, TelemetrySummary

from ._localized import label_localizer
from .identity import format_agent_identity


def format_continuity_summary(continuity: ContinuitySummary, language: Optional[str] = None) -> str:
    """Format continuity awareness metrics for LLM context.

    Parameters
    ----------
    continuity : ContinuitySummary
        Continuity awareness data with startup metrics
    language : str, optional
        Locale for the labels; defaults to ``CIRIS_PREFERRED_LANGUAGE``.

    Returns
    -------
    str
        Formatted continuity block
    """
    localizer = label_localizer(language)

    lines = [f"=== {localizer('prompts.formatters.continuity_header', 'Continuity Awareness')} ==="]

    # First startup
    if continuity.first_startup:
        label = localizer("prompts.formatters.continuity_first_startup", "First Startup")
        lines.append(f"{label}: {continuity.first_startup.strftime('%Y-%m-%d %H:%M:%S UTC')}")

    # Lifetime metrics
    def format_duration(seconds: float) -> str:
        """Format seconds into human-readable duration."""
        if seconds < 60:
            return f"{seconds:.0f}s"
        elif seconds < 3600:
            return f"{seconds/60:.1f}m"
        elif seconds < 86400:
            return f"{seconds/3600:.1f}h"
        else:
            days = int(seconds / 86400)
            hours = (seconds % 86400) / 3600
            return f"{days}d {hours:.1f}h"

    total_online = localizer("prompts.formatters.continuity_total_online", "Total Time Online")
    total_offline = localizer("prompts.formatters.continuity_total_offline", "Total Time Offline")
    shutdowns = localizer("prompts.formatters.continuity_shutdowns", "Shutdowns")
    lines.append(f"{total_online}: {format_duration(continuity.total_time_online_seconds)}")
    lines.append(f"{total_offline}: {format_duration(continuity.total_time_offline_seconds)}")
    lines.append(f"{shutdowns}: {continuity.total_shutdowns}")

    # Averages
    if continuity.total_shutdowns > 0:
        avg_online = localizer("prompts.formatters.continuity_avg_online", "Average Time Online")
        avg_offline = localizer("prompts.formatters.continuity_avg_offline", "Average Time Offline")
        lines.append(f"{avg_online}: {format_duration(continuity.average_time_online_seconds)}")
        lines.append(f"{avg_offline}: {format_duration(continuity.average_time_offline_seconds)}")

    # Current session
    if continuity.current_session_start:
        started = localizer("prompts.formatters.continuity_session_started", "Current Session Started")
        duration = localizer("prompts.formatters.continuity_session_duration", "Current Session Duration")
        lines.append(f"{started}: {continuity.current_session_start.strftime('%Y-%m-%d %H:%M:%S UTC')}")
        lines.append(f"{duration}: {format_duration(continuity.current_session_duration_seconds)}")

    # Last shutdown
    if continuity.last_shutdown:
        last = localizer("prompts.formatters.continuity_last_shutdown", "Last Shutdown")
        lines.append(f"{last}: {continuity.last_shutdown.strftime('%Y-%m-%d %H:%M:%S UTC')}")
        if continuity.last_shutdown_reason:
            reason = localizer("prompts.formatters.continuity_last_shutdown_reason", "Last Shutdown Reason")
            lines.append(f"{reason}: {continuity.last_shutdown_reason}")

    return "\n".join(lines)


def _where_the_person_lives(utc: str) -> str:
    """The person's own clock: "at six" and "tomorrow" go by it. Nothing when they haven't said where they live."""
    zone = get_user_location().timezone
    try:
        now = datetime.fromisoformat(utc.replace("Z", "+00:00"))
        here = (now if now.tzinfo else now.replace(tzinfo=timezone.utc)).astimezone(ZoneInfo(zone or ""))
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return ""
    return f"  {zone} (where the person lives): {here:%A} {here.isoformat(timespec='seconds')}"


def is_waking_up(cognitive_state: Optional[str]) -> bool:
    return (cognitive_state or "").lower() == AgentState.WAKEUP.value.lower()


def _health_line(health: Dict[str, bool]) -> str:
    if not health:
        return "not read"
    failing = sorted(name for name, healthy in health.items() if not healthy)
    if not failing:
        return f"all {len(health)} healthy"
    return f"{len(health) - len(failing)} of {len(health)} healthy; not healthy: {', '.join(failing)}"


def _breaker_line(breakers: Dict[str, str]) -> str:
    if not breakers:
        return "not read"
    others = sorted(f"{name} is {state}" for name, state in breakers.items() if state != "CLOSED")
    if not others:
        return f"all {len(breakers)} CLOSED"
    return f"{len(breakers) - len(others)} of {len(breakers)} CLOSED; {', '.join(others)}"


def _telemetry_line(telemetry: Optional[TelemetrySummary]) -> str:
    if telemetry is None:
        return "not read"
    return (
        f"uptime {telemetry.uptime_seconds:.0f} s, error rate {telemetry.error_rate_percent:.1f} %; in the last hour "
        f"{telemetry.errors_current_hour} errors and {telemetry.tokens_last_hour:.0f} tokens; "
        f"{sum(telemetry.service_calls.values())} service calls, {sum(telemetry.service_errors.values())} of them failed"
    )


def _state_while_waking(snapshot: SystemSnapshot) -> List[str]:
    """What the wakeup's second and third step ask the agent to read, by the names they call it (wakeup_processor.py).

    Until 3.1.6 most of these figures were collected nowhere and shown nowhere, while the second step told the agent
    that they were there. Two models said so when the new wording asked them what they see (2026-12-31). A figure that
    could not be read says so. English in every language, like the steps.
    """
    counts = snapshot.system_counts
    total, pending, completed = (
        counts.get(f"{which}_tasks", "not read") for which in ("total", "pending", "completed")
    )
    return [
        "=== State of this agent, read from the running system ===",
        f"service_health: {_health_line(snapshot.service_health)}",
        f"circuit_breaker_status: {_breaker_line(snapshot.circuit_breaker_status)}",
        f"system_counts: tasks in all {total}, pending {pending}, completed {completed}",
        f"telemetry_summary: {_telemetry_line(snapshot.telemetry_summary)}",
        f"resource_alerts: {len(snapshot.resource_alerts) or 'none'}",
        f"secrets_filter_version: {snapshot.secrets_filter_version}, total_secrets_stored: {snapshot.total_secrets_stored}",
        f"agent_version: {snapshot.agent_version or 'not read'}, agent_codename: {snapshot.agent_codename or 'not read'}, "
        f"agent_code_hash: {snapshot.agent_code_hash or 'none in this build'}",
        "",
    ]


def format_system_snapshot(system_snapshot: SystemSnapshot, language: Optional[str] = None) -> str:
    """Summarize core system counters for LLM prompt context.

    Parameters
    ----------
    system_snapshot : dict
        Mapping of counters such as ``pending_tasks`` and ``active_thoughts``.
    language : str, optional
        Locale for the labels; defaults to ``CIRIS_PREFERRED_LANGUAGE``.

    Returns
    -------
    str
        Compact block ready to append after task context.
    """
    localizer = label_localizer(language)

    lines = [f"=== {localizer('prompts.formatters.system_snapshot_header', 'System Snapshot')} ==="]

    # LICENSE DISCLOSURE - MUST appear first per FSD-001
    if hasattr(system_snapshot, "license_disclosure_text") and system_snapshot.license_disclosure_text:
        severity = (getattr(system_snapshot, "license_disclosure_severity", "INFO") or "INFO").upper()
        if severity == "CRITICAL":
            critical = localizer("prompts.formatters.license_critical", "CRITICAL LICENSE DISCLOSURE")
            lines.append(f"🚨🚨🚨 {critical} 🚨🚨🚨")
        elif severity == "WARNING":
            warning = localizer("prompts.formatters.license_warning", "LICENSE DISCLOSURE")
            lines.append(f"⚠️ {warning} ⚠️")
        else:
            info = localizer("prompts.formatters.license_info", "LICENSE DISCLOSURE")
            lines.append(f"📋 {info}")
        lines.append(system_snapshot.license_disclosure_text)
        # Add attestation summary if available
        if hasattr(system_snapshot, "attestation_summary") and system_snapshot.attestation_summary:
            verification = localizer("prompts.formatters.license_verification", "Verification")
            lines.append(f"{verification}: {system_snapshot.attestation_summary}")
        lines.append("")  # Empty line for separation

    # Time of System Snapshot
    if hasattr(system_snapshot, "current_time_utc") and system_snapshot.current_time_utc:
        lines.append(f"{localizer('prompts.formatters.time_header', 'Time of System Snapshot')}:")
        lines.append(f"  UTC: {system_snapshot.current_time_utc}")
        if own := _where_the_person_lives(str(system_snapshot.current_time_utc)):
            lines.append(own)
        if hasattr(system_snapshot, "current_time_chicago") and system_snapshot.current_time_chicago:
            lines.append(f"  Chicago: {system_snapshot.current_time_chicago}")
        if hasattr(system_snapshot, "current_time_tokyo") and system_snapshot.current_time_tokyo:
            lines.append(f"  Tokyo: {system_snapshot.current_time_tokyo}")
        lines.append("")  # Empty line for separation

    # CRITICAL: Check for resource alerts FIRST
    if hasattr(system_snapshot, "resource_alerts") and system_snapshot.resource_alerts:
        alerts_start = localizer("prompts.formatters.resource_alerts_start", "CRITICAL RESOURCE ALERTS")
        alerts_end = localizer("prompts.formatters.resource_alerts_end", "END CRITICAL ALERTS")
        lines.append(f"🚨🚨🚨 {alerts_start} 🚨🚨🚨")
        for alert in system_snapshot.resource_alerts:
            lines.append(alert)
        lines.append(f"🚨🚨🚨 {alerts_end} 🚨🚨🚨")
        lines.append("")  # Empty line for emphasis

    # Constitutional halt that has ended: one informational line, no action asked
    # (CC 4.2.1.1). Never under the CRITICAL banner — it is not an alert.
    pause_notice = getattr(system_snapshot, "accord_pause_notice", None)
    if pause_notice:
        lines.append(pause_notice)
        lines.append("")

    if is_waking_up(getattr(system_snapshot, "cognitive_state", None)):
        lines.extend(_state_while_waking(system_snapshot))

    # System counts if available
    if hasattr(system_snapshot, "system_counts") and system_snapshot.system_counts:
        counts = system_snapshot.system_counts
        if "pending_tasks" in counts:
            label = localizer("prompts.formatters.pending_tasks", "Pending Tasks")
            lines.append(f"{label}: {counts['pending_tasks']}")
        if "pending_thoughts" in counts:
            label = localizer("prompts.formatters.pending_thoughts", "Pending Thoughts")
            lines.append(f"{label}: {counts['pending_thoughts']}")
        if "total_tasks" in counts:
            label = localizer("prompts.formatters.total_tasks", "Total Tasks")
            lines.append(f"{label}: {counts['total_tasks']}")
        if "total_thoughts" in counts:
            label = localizer("prompts.formatters.total_thoughts", "Total Thoughts")
            lines.append(f"{label}: {counts['total_thoughts']}")

    # Continuity Awareness Summary
    if hasattr(system_snapshot, "continuity_summary") and system_snapshot.continuity_summary:
        lines.append("")
        lines.append(format_continuity_summary(system_snapshot.continuity_summary, language))

    # Telemetry/Resource Usage Summary
    if hasattr(system_snapshot, "telemetry_summary") and system_snapshot.telemetry_summary:
        telemetry = system_snapshot.telemetry_summary
        lines.append("")
        lines.append(f"=== {localizer('prompts.formatters.resource_usage_header', 'Resource Usage')} ===")

        # Current hour usage
        if telemetry.tokens_last_hour > 0:
            label = localizer("prompts.formatters.tokens_last_hour", "Tokens (Last Hour)")
            lines.append(
                f"{label}: {int(telemetry.tokens_last_hour):,} tokens, ${telemetry.cost_last_hour_cents/100:.2f}, {telemetry.carbon_last_hour_grams:.1f}g CO2, {telemetry.energy_last_hour_kwh:.3f} kWh"
            )

        # 24h usage
        if telemetry.messages_processed_24h > 0 or telemetry.thoughts_processed_24h > 0:
            # Note: We only have actual last hour data, not 24h totals
            messages_24h = localizer("prompts.formatters.messages_24h", "Messages Processed (24h)")
            thoughts_24h = localizer("prompts.formatters.thoughts_24h", "Thoughts Processed (24h)")
            tasks_24h = localizer("prompts.formatters.tasks_completed_24h", "Tasks Completed (24h)")
            lines.append(f"{messages_24h}: {telemetry.messages_processed_24h}")
            lines.append(f"{thoughts_24h}: {telemetry.thoughts_processed_24h}")
            lines.append(f"{tasks_24h}: {telemetry.tasks_completed_24h}")

        # Activity metrics
        if telemetry.messages_processed_24h > 0:
            label = localizer("prompts.formatters.messages_processed", "Messages Processed")
            lines.append(
                f"{label}: {telemetry.messages_current_hour} (current hour), {telemetry.messages_processed_24h} (24h)"
            )
        if telemetry.thoughts_processed_24h > 0:
            label = localizer("prompts.formatters.thoughts_processed", "Thoughts Processed")
            lines.append(
                f"{label}: {telemetry.thoughts_current_hour} (current hour), {telemetry.thoughts_processed_24h} (24h)"
            )

        # Error rate if significant
        if telemetry.error_rate_percent > 1.0:
            label = localizer("prompts.formatters.error_rate", "Error Rate")
            lines.append(f"⚠️ {label}: {telemetry.error_rate_percent:.1f}% ({telemetry.errors_24h} errors in 24h)")

        # Service breakdown if available
        if telemetry.service_calls:
            lines.append("")
            lines.append(f"{localizer('prompts.formatters.service_usage', 'Service Usage')}:")
            for service, count in sorted(telemetry.service_calls.items(), key=lambda x: x[1], reverse=True)[:5]:
                lines.append(f"  - {service}: {count} calls")

    # Context Enrichment Results (pre-run tool results for context-aware action selection)
    if hasattr(system_snapshot, "context_enrichment_results") and system_snapshot.context_enrichment_results:
        enrichment_header = localizer(
            "prompts.formatters.context_enrichment_header",
            "Context Enrichment (Pre-fetched Tool Results)",
        )
        lines.append("")
        lines.append(f"=== {enrichment_header} ===")
        import logging

        ctx_logger = logging.getLogger(__name__)
        ctx_logger.info(
            f"[CONTEXT BUILDER] Formatting {len(system_snapshot.context_enrichment_results)} enrichment results"
        )
        for tool_key, result in system_snapshot.context_enrichment_results.items():
            lines.append(f"--- {tool_key} ---")
            ctx_logger.debug(f"[CONTEXT BUILDER] Processing enrichment result: {tool_key}")
            if isinstance(result, dict):
                if "error" in result:
                    lines.append(f"  Error: {result['error']}")
                    ctx_logger.info(f"[CONTEXT BUILDER] {tool_key} had error: {result['error']}")
                else:
                    # How many there are, for tuning. Which ones stand in a home is not for the log.
                    if "entities" in result:
                        ctx_logger.info(
                            f"[CONTEXT BUILDER] {tool_key} has {result.get('count', len(result['entities']))} entities"
                        )

                    # Pretty-printed and bounded: the one rendering IRIS-G's record is shown too.
                    from ciris_engine.logic.formatters.context_enrichment import (
                        MAX_ENRICHMENT_OUTPUT_CHARS,
                        TRUNCATED_MARK,
                        enrichment_output_text,
                    )

                    result_str = enrichment_output_text(result)
                    if result_str.endswith(TRUNCATED_MARK):
                        ctx_logger.info(
                            f"[CONTEXT BUILDER] {tool_key} truncated to {MAX_ENRICHMENT_OUTPUT_CHARS} chars"
                        )
                    for line in result_str.split("\n"):
                        lines.append(f"  {line}")
            else:
                lines.append(f"  {result}")

    # Legacy fields for backward compatibility. The key literals stay AT the
    # call site (not in the tuple) so the research-override scanner, which only
    # follows literal keys, still sees all four.
    fields = [
        ("active_tasks", localizer("prompts.formatters.active_tasks", "Active Tasks")),
        ("active_thoughts", localizer("prompts.formatters.active_thoughts", "Active Thoughts")),
        ("queue_depth", localizer("prompts.formatters.queue_depth", "Queue Depth")),
        ("error_rate", localizer("prompts.formatters.error_rate", "Error Rate")),
    ]

    for key, label in fields:
        if hasattr(system_snapshot, key):
            val = getattr(system_snapshot, key)
            if val is not None:
                lines.append(f"{label}: {val}")

    return "\n".join(lines)
