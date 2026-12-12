"""THE handle for trace capture and trace sharing. The agent reads both and writes neither.

On ciris-server 0.6 both are the owner's, on the node:

* the capture switch is node configuration, key ``traces.capture``. The owner sets it in an
  owner session (``PUT /v1/config/traces.capture``). ``capture_switch`` reads it. The agent has
  no write verb for it, and no local row stands in for it: the 0.6 engine refuses the agent's
  local attestation writes (``federation_ops_proxy_unsupported``), and CC ruled the switch node
  configuration, not a consent row the agent signs (2026-12-04);
* the grant to share is the owner's ``analyze:capacity`` grant, signed with the owner's own key.
  ``capacity_analysis_stance`` reads it.

``trace_sharing_status`` reports both. Captured and not granted is a correct state: traces seal
locally and stay there until the owner grants on the node.
"""

from __future__ import annotations

import logging
from typing import Optional

from ciris_engine.schemas.consent.trace_sharing import (
    CAPTURE_CONFIG_KEY,
    CAPTURE_CONFIG_ROUTE,
    CapacityAnalysisStance,
    CaptureSwitch,
    CaptureSwitchRefusal,
    TraceSharingConsent,
)

logger = logging.getLogger(__name__)

#: Said wherever a path reports a stance that is not ``granted``.
OWNER_GRANTS_ON_NODE = (
    "sharing traces is the owner's grant: the owner grants or revokes it on the node, signed with "
    "their own key. The agent reads the stance; it authors no grant."
)

#: Said wherever an agent path was asked to turn capture on or off.
OWNER_SWITCHES_ON_NODE = (
    f"trace capture is node configuration ({CAPTURE_CONFIG_KEY}): the owner sets it on the node, in an owner "
    f"session, with PUT {CAPTURE_CONFIG_ROUTE}. The agent reads the switch and cannot write it."
)

#: The last reading logged, so the log has one line per change of state and none per trace.
_last_logged: "dict[str, object]" = {}


def _log_reading(switch: CaptureSwitch, why: str) -> None:
    if _last_logged.get("switch") == (switch, why):
        return
    _last_logged["switch"] = (switch, why)
    if switch is CaptureSwitch.UNREADABLE:
        logger.error(
            "[CAPTURE] the node's %s could NOT be read (%s). No trace is captured until it reads on.",
            CAPTURE_CONFIG_KEY,
            why,
        )
    else:
        logger.info("[CAPTURE] the node's %s reads %s (%s)", CAPTURE_CONFIG_KEY, switch.value, why)


def _no_node_here() -> bool:
    """There is no node in this process to hold the switch (CIRIS_NODE_FOLD=false, or no ciris-server)."""
    try:
        from ciris_engine.logic.runtime.node_fold import fold_status

        return fold_status() is None
    except Exception:  # noqa: BLE001 - a fold that cannot say is not "no node"
        return False


def capture_switch() -> CaptureSwitch:
    """The owner's capture switch, read from node configuration. Cheap: one in-process read. Never raises.

    ``"true"`` is ON and ``"false"`` is OFF. No row, or no node in this process, is UNSET: the owner has said
    nothing. A read that raised (the row could not be read, or two claims stand undecided), a server with no
    ``config_value``, or any other text is UNREADABLE, and a caller captures nothing on it.
    """
    if _no_node_here():
        _log_reading(CaptureSwitch.UNSET, "no node in this process")
        return CaptureSwitch.UNSET
    try:
        import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]
    except ImportError:
        _log_reading(CaptureSwitch.UNSET, "no ciris-server in this process")
        return CaptureSwitch.UNSET
    read = getattr(ciris_server, "config_value", None)
    if read is None:
        _log_reading(CaptureSwitch.UNREADABLE, "this ciris-server has no config_value")
        return CaptureSwitch.UNREADABLE
    try:
        text = read(CAPTURE_CONFIG_KEY)
    except Exception as exc:  # noqa: BLE001 - a status read must never raise
        _log_reading(CaptureSwitch.UNREADABLE, f"{type(exc).__name__}: {exc}")
        return CaptureSwitch.UNREADABLE
    if text is None:
        _log_reading(CaptureSwitch.UNSET, "no row")
        return CaptureSwitch.UNSET
    word = text.strip() if isinstance(text, str) else None
    if word == "true":
        _log_reading(CaptureSwitch.ON, "row")
        return CaptureSwitch.ON
    if word == "false":
        _log_reading(CaptureSwitch.OFF, "row")
        return CaptureSwitch.OFF
    _log_reading(CaptureSwitch.UNREADABLE, "the row is neither true nor false")
    return CaptureSwitch.UNREADABLE


def capture_refusal(requested: Optional[bool]) -> CaptureSwitchRefusal:
    """The 409 detail of an agent route asked to turn capture on or off."""
    return CaptureSwitchRefusal(message=OWNER_SWITCHES_ON_NODE, requested=requested, switch=capture_switch())


def capacity_analysis_stance() -> Optional[CapacityAnalysisStance]:
    """The owner's ``analyze:capacity`` stance for this agent, read from the node.

    None when it cannot be read (no node in this process, the read raised, or the
    answer is not one of the known words). Unreadable is never ``granted``.
    """
    try:
        import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

        word = ciris_server.capacity_analysis_consent()
    except Exception as exc:  # noqa: BLE001 - a status read must never raise
        logger.debug("trace-consent: capacity_analysis_consent unreadable: %s: %s", type(exc).__name__, exc)
        return None
    try:
        return CapacityAnalysisStance(str(word))
    except ValueError:
        logger.warning("trace-consent: capacity_analysis_consent answered %r, not a known stance", word)
        return None


def trace_sharing_status() -> TraceSharingConsent:
    """The owner's capture switch and the owner's stance. Never raises.

    ``capture`` is the node's switch alone: True on, False off or unset, None unreadable. A harness that arms
    capture through its own process configuration while the switch is unset is not "the owner's switch is on".
    """
    switch = capture_switch()
    capture: Optional[bool] = None if switch is CaptureSwitch.UNREADABLE else switch is CaptureSwitch.ON
    return TraceSharingConsent(capture=capture, stance=capacity_analysis_stance())


def federation_consent_status() -> "dict[str, object]":
    """What stands for this agent's traces, as the Data card reports it. Never raises.

    ``capture``: the owner's capture switch on the node is on (None = unreadable).
    ``stance``: the owner's ``analyze:capacity`` stance read from the node (None = unreadable).
    ``analyze``: ``stance == "granted"`` (None when the stance is unreadable).
    ``aligned``: captured here and granted by the owner, so traces are offered for sharing.

    Both are the owner's acts on the node; nothing here authors either.
    """
    st = trace_sharing_status()
    return {
        "capture": st.capture,
        "stance": st.stance.value if st.stance else None,
        "analyze": None if st.stance is None else st.stance.value == "granted",
        "aligned": st.ships,
    }
