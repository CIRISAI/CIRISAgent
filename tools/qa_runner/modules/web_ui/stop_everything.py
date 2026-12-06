"""The client's "Stop everything" button, pressed for real and checked from outside (five-platform gate).

What the button is (Eric, 2026-12-05: "That is the correct stop everything for client"): the top-bar control opens a
confirm sheet, and the confirm sends the agent a session-authenticated forced shutdown,
``POST /v1/system/shutdown {reason, confirm: true, force: true}``. It is the day-zero owner stop. It holds nothing:
the next start runs. (The node-composed, signed stop is for a remote agent and is not the client's at day zero.)

The check that counts is made from OUTSIDE the app: before the press the agent's health answers 200; after it the
agent stops answering. What the sheet says afterwards (state_stop_stopped, state_stop_still_running or
state_stop_not_confirmed) is recorded beside it and not asserted: on a desktop install the node is folded into the
agent's process, so the app loses its backend with the press, and an older client draws only state_stop_sent.

This step ENDS the agent. It is the last step of a leg.

The tags are the client's as built (StopSheet.kt, CirclesNav.STOP_TAG), hand-placed: CSD-145 is not card-derived yet,
so they are not in the CSD/5 export. They are literals here, counted in csd5/literal_tags_baseline.json, until it is.
"""

from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable, List, Optional, Tuple

import httpx
from pydantic import BaseModel, Field

OPEN_TAG = "btn_stop_everything"
CONFIRM_TAG = "btn_stop_confirm"
#: The sheet of an install with no agent. On a with-AI leg its presence is a failure: the app thinks nothing runs.
NOTHING_RUNNING_TAG = "stop_nothing_running"
#: The sheet's final words after a press (CIRISClient, 2026-12-06: after an accepted press it re-reads the agent's
#: health for up to 10 s). Earlier client builds draw only state_stop_sent and state_stop_not_confirmed.
FINAL_OUTCOME_TAGS = ("state_stop_stopped", "state_stop_still_running", "state_stop_not_confirmed")
OUTCOME_TAGS = FINAL_OUTCOME_TAGS + ("state_stop_sent",)
#: How long the sheet is read after the agent stopped, for its own verdict (it re-reads for 10 s).
SHEET_READ_S = 14.0

#: How long the agent has to stop answering after the confirm. The route arms a 5 s grace; 3.1 s was measured on
#: linux (agent d2b65ab8, server 0.6 5e85048f). Not widened to make a slow leg pass.
STOP_DEADLINE_S = 45.0


class StopEverythingResult(BaseModel):
    """What one press did."""

    health_before: str = Field(..., description="The agent's health before the press: a status code or an error name")
    stopped: bool = Field(..., description="The agent stopped answering 200 within the deadline")
    seconds_to_stop: Optional[float] = Field(None, description="From the confirm to the first non-200 health read")
    health_after: str = Field(..., description="The last health read: a status code or an error name")
    sheet_outcome: Optional[str] = Field(None, description="The outcome state the sheet drew, when it could be read")
    samples: List[Tuple[float, str]] = Field(default_factory=list, description="(seconds since confirm, health)")


async def read_health(api_base: str, timeout: float = 3.0) -> str:
    """The agent's health as a word: the status code, or the exception's name when nothing answered."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            return str((await client.get(f"{api_base}/v1/system/health")).status_code)
    except Exception as exc:  # noqa: BLE001 - "nothing answered" is the observation, whatever raised it
        return type(exc).__name__


async def press_stop_everything(
    api_base: str,
    click: Callable[[str], Awaitable[bool]],
    wait_for: Callable[[str, int], Awaitable[bool]],
    is_present: Callable[[str], Awaitable[bool]],
    deadline_s: float = STOP_DEADLINE_S,
    health: Callable[[str], Awaitable[str]] = read_health,
) -> StopEverythingResult:
    """Open the sheet, confirm, and watch the agent's health from outside. Raises when the press could not be made."""
    before = await health(api_base)
    if before != "200":
        raise RuntimeError(f"the agent's health was {before} before the press: there is no running agent to stop")
    if not await click(OPEN_TAG):
        raise RuntimeError(f"{OPEN_TAG} could not be clicked")
    if not await wait_for(CONFIRM_TAG, 10000):
        if await is_present(NOTHING_RUNNING_TAG):
            raise RuntimeError(
                f"the sheet shows {NOTHING_RUNNING_TAG}: the app believes no agent runs, and the agent answers 200"
            )
        raise RuntimeError(f"the stop sheet did not show {CONFIRM_TAG}")
    if not await click(CONFIRM_TAG):
        raise RuntimeError(f"{CONFIRM_TAG} could not be clicked")
    started = time.monotonic()
    samples: List[Tuple[float, str]] = []
    stopped_at: Optional[float] = None
    outcome: Optional[str] = None
    while time.monotonic() - started < deadline_s:
        elapsed = round(time.monotonic() - started, 1)
        now = await health(api_base)
        samples.append((elapsed, now))
        if outcome is None:
            outcome = await _sheet_outcome(is_present)
        if now != "200":
            stopped_at = elapsed
            break
        await asyncio.sleep(1.0)
    # The sheet's own verdict, for the record: read a little past the client's 10 s re-read. Never asserted here.
    read_until = time.monotonic() + (SHEET_READ_S if stopped_at is not None else 0.0)
    while outcome not in FINAL_OUTCOME_TAGS and time.monotonic() < read_until:
        outcome = await _sheet_outcome(is_present) or outcome
        await asyncio.sleep(1.0)
    return StopEverythingResult(
        health_before=before,
        stopped=stopped_at is not None,
        seconds_to_stop=stopped_at,
        health_after=samples[-1][1] if samples else before,
        sheet_outcome=outcome,
        samples=samples,
    )


async def _sheet_outcome(is_present: Callable[[str], Awaitable[bool]]) -> Optional[str]:
    """The outcome state on the sheet, or None; never raises (the app may have lost its backend)."""
    for tag in OUTCOME_TAGS:
        try:
            if await is_present(tag):
                return tag
        except Exception:  # noqa: BLE001 - recorded as "not read", never a failure of the stop itself
            return None
    return None


__all__ = ["CONFIRM_TAG", "OPEN_TAG", "STOP_DEADLINE_S", "StopEverythingResult", "press_stop_everything", "read_health"]
