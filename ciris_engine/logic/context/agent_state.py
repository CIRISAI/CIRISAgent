"""The state of this agent, as it is shown while the agent wakes up.

Steps 2 to 4 of the wakeup (``processors/states/wakeup_processor.py``) send the agent to figures in its snapshot, by
name. They are one observation made while the context is built, like what the devices of a home say: the drafter reads
it in its snapshot, and the judges that check a draft's claims read the same bytes
(``formatters/context_enrichment.py``). When only the drafter had them, IRIS-G took the true answer for an invented
one, twelve times in two live wakeups (run 53078618102, 2026-12-31).

Until 3.1.6 most of these figures were collected nowhere and shown nowhere, while the second step told the agent that
they were there. A figure that could not be read says so.

Only while the agent wakes up. At work nobody asks for them, and every service would be asked again for each batch of
thoughts. English in every language, like the steps.
"""

from typing import Dict, Optional, Union

from ciris_engine.schemas.processors.states import AgentState
from ciris_engine.schemas.runtime.system_context import ContinuitySummary, SystemSnapshot, TelemetrySummary

#: The observation's name, where the snapshot keeps what was observed: who observed, and what
STATE_OF_THIS_AGENT = "ciris_engine:state_of_this_agent"

NOT_READ = "not read"


def is_waking_up(cognitive_state: Optional[str]) -> bool:
    return (cognitive_state or "").lower() == AgentState.WAKEUP.value.lower()


def state_of_this_agent(snapshot: SystemSnapshot) -> Dict[str, Union[str, int]]:
    """The figures, under the names the wakeup's steps call them by."""
    counts = snapshot.system_counts
    total, pending, completed = (counts.get(f"{which}_tasks", NOT_READ) for which in ("total", "pending", "completed"))
    return {
        "service_health": _health(snapshot.service_health),
        "circuit_breaker_status": _breakers(snapshot.circuit_breaker_status),
        "system_counts": f"tasks in all {total}, pending {pending}, completed {completed}",
        "telemetry_summary": _telemetry(snapshot.telemetry_summary),
        "resource_alerts": len(snapshot.resource_alerts) or "none",
        "secrets_filter_version": snapshot.secrets_filter_version,
        "total_secrets_stored": snapshot.total_secrets_stored,
        "agent_version": snapshot.agent_version or NOT_READ,
        "agent_codename": snapshot.agent_codename or NOT_READ,
        "agent_code_hash": snapshot.agent_code_hash or "none in this build",
        "continuity_awareness": _starts(snapshot.continuity_summary),
    }


def _health(health: Dict[str, bool]) -> str:
    if not health:
        return NOT_READ
    failing = sorted(name for name, healthy in health.items() if not healthy)
    if not failing:
        return f"all {len(health)} healthy"
    return f"{len(health) - len(failing)} of {len(health)} healthy; not healthy: {', '.join(failing)}"


def _breakers(breakers: Dict[str, str]) -> str:
    if not breakers:
        return NOT_READ
    others = sorted(f"{name} is {state}" for name, state in breakers.items() if state != "CLOSED")
    if not others:
        return f"all {len(breakers)} CLOSED"
    return f"{len(breakers) - len(others)} of {len(breakers)} CLOSED; {', '.join(others)}"


def _telemetry(telemetry: Optional[TelemetrySummary]) -> str:
    if telemetry is None:
        return NOT_READ
    return (
        f"uptime {telemetry.uptime_seconds:.0f} s, error rate {telemetry.error_rate_percent:.1f} %; in the last hour "
        f"{telemetry.errors_current_hour} errors and {telemetry.tokens_last_hour:.0f} tokens; "
        f"{sum(telemetry.service_calls.values())} service calls, {sum(telemetry.service_errors.values())} of them failed"
    )


def _starts(continuity: Optional[ContinuitySummary]) -> str:
    if continuity is None or continuity.first_startup is None:
        return NOT_READ
    now = continuity.current_session_start
    return (
        f"first started {continuity.first_startup:%Y-%m-%d %H:%M:%S} UTC, "
        f"this time {f'{now:%Y-%m-%d %H:%M:%S} UTC' if now else NOT_READ}; "
        f"shut down {continuity.total_shutdowns} times before"
    )
