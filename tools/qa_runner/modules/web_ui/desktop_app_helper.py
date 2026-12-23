"""
Desktop App Helper for CIRIS Desktop UI Testing

Communicates with the TestAutomationServer embedded in the CIRIS Desktop app
to interact with UI elements via testTag identifiers.

Replaces browser-based testing with native Compose Desktop automation.
"""

import asyncio
import re
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import time
import httpx
import os

from .shell_nav import Shell, detect_shell, row_tag, shell_composed, surface_for_screen, walk_circles


@dataclass
class DesktopAppConfig:
    """Configuration for desktop app helper."""

    # Test automation server URL
    server_url: str = "http://localhost:8091"

    # Timeouts
    timeout_ms: int = 30000  # Default timeout for operations
    poll_interval_ms: int = 100  # Interval for polling operations

    # Screenshot directory (for any screenshots taken)
    screenshot_dir: str = "desktop_app_qa_reports"

    # Seconds to wait after a successful /input before the next one. ZERO ON
    # DESKTOP, non-zero on Android/iOS.
    #
    # KMP TextField binds its value through a StateFlow, and /input answers as
    # soon as the request is POSTED -- the field applies it when it next
    # collects. A StateFlow keeps only the latest value, so back-to-back inputs
    # race that commit and the earlier ones are dropped, every call still
    # reporting success. apps/ios/CLAUDE.md has recorded this for a while as
    # "Text input needs 2-second delay between fields", and login() has slept
    # between fields for exactly this reason.
    #
    # It lives HERE rather than at the call sites because the setup wizard did
    # not know to do it: you_step types username -> password -> confirm
    # back-to-back, the password was the one that vanished, and Android stopped
    # on "Password is required" with btn_next disabled -- every input
    # acknowledged (five-platform runs 33708152999 through the 09-03 nightly).
    # One field on the config fixes every present and future caller.
    input_settle_s: float = 0.0

    # Send each HTTP request in ONE write. The iOS automation server is a
    # hand-rolled POSIX server that does a single recv() into an 8 KB buffer and
    # parses whatever arrived (TestAutomationServer.ios.kt L142-150). httpx
    # writes headers and body separately, so a POST body lands in a second
    # segment the server never reads; it then decodes an empty body and returns
    # the kotlinx error text as the response. Every POST fails, every GET works
    # (five-platform run 33780331440). A workaround for CIRISClient#33 -- one
    # Ktor server in commonMain -- and it goes when that lands.
    one_segment_http: bool = False


@dataclass
class Screenshot:
    """Screenshot capture result."""

    name: str
    path: str
    timestamp: datetime
    full_page: bool = False


@dataclass
class ElementInfo:
    """Information about a UI element from the desktop app."""

    test_tag: str
    x: int
    y: int
    width: int
    height: int
    center_x: int
    center_y: int
    text: Optional[str] = None
    #: ciris-client 0.5.206+ reports whether the element is ON SCREEN, which is
    #: NOT the same as being in the tree: `testableClickable` registers with no
    #: DisposableEffect, so /tree lists everything ever composed. We were
    #: dropping this field on parse and then asking "is it in the tree?" while
    #: calling it "is it visible?". None = an older client that does not send it.
    visible: Optional[bool] = None



def _surface_id(screen_name: str) -> str:
    """`LayerLocalCommunity` -> `layer-local-community` (EpistemicNav.kt surface ids)."""
    return re.sub(r"(?<!^)(?=[A-Z])", "-", screen_name).lower()


def surface_tag(screen_name: str) -> str:
    """The sidebar row tag for a screen, by EpistemicSidebar.kt's own rule."""
    return "nav_epistemic_" + _surface_id(screen_name).replace("-", "_")


#: Child surfaces are rendered only while their parent row is expanded
#: (EpistemicNav.kt: LayerFamily.children = [Delegation];
#: LayerGlobalCommunities.children = [Participate];
#: LayerGlobalCommons.children = [EnvironmentGraph, Constitutional]).
NESTED_SURFACE_PARENT = {
    "delegation": "LayerFamily",
    "participate": "LayerGlobalCommunities",
    "environment-graph": "LayerGlobalCommons",
    "constitutional": "LayerGlobalCommons",
}


class DesktopAppHelper:
    """
    Communicates with the TestAutomationServer in the CIRIS Desktop app.

    Provides methods for:
    - App lifecycle management
    - Element interaction via testTag
    - Screen navigation
    - Waiting for elements
    """

    def __init__(self, config: Optional[DesktopAppConfig] = None):
        self.config = config or DesktopAppConfig()
        self._client: Optional[httpx.AsyncClient] = None
        self._screenshots: List[Screenshot] = []
        self._current_screen: str = "unknown"

        # Ensure screenshot directory exists
        Path(self.config.screenshot_dir).mkdir(parents=True, exist_ok=True)

    @property
    def screenshots(self) -> List[Screenshot]:
        """Get list of captured screenshots."""
        return self._screenshots.copy()

    @property
    def current_screen(self) -> str:
        """Get current screen name."""
        return self._current_screen

    async def start(self) -> "DesktopAppHelper":
        """Initialize the HTTP client and verify connection to test server."""
        transport = _OneSegmentTransport() if self.config.one_segment_http else None
        if transport is not None:
            print("    (one-segment HTTP transport in use: the iOS test server reads one segment -- CIRISClient#33)")
        self._client = httpx.AsyncClient(
            transport=transport,
            base_url=self.config.server_url,
            timeout=self.config.timeout_ms / 1000.0,
        )

        # Verify connection
        if not await self.is_connected():
            raise RuntimeError(
                f"Cannot connect to desktop app test server at {self.config.server_url}\n"
                "Make sure the desktop app is running with CIRIS_TEST_MODE=true"
            )

        return self

    async def reconnect(self) -> bool:
        """Re-open the HTTP client after the app restarted (factory reset relaunches
        the process on Android/iOS, and the test server with it). True once /health
        answers again; False otherwise -- never raises, the caller owns the deadline."""
        try:
            if self._client:
                await self._client.aclose()
        except Exception:  # noqa: BLE001 -- the old socket is gone either way
            pass
        self._client = None
        try:
            await self.start()
            return True
        except Exception:  # noqa: BLE001
            self._client = None
            return False

    async def stop(self) -> None:
        """Close the HTTP client."""
        if self._client:
            await self._client.aclose()
            self._client = None

    async def is_connected(self) -> bool:
        """Check if connected to the test automation server."""
        if not self._client:
            return False

        try:
            response = await self._client.get("/health")
            return response.status_code == 200
        except Exception:
            return False

    async def get_screen(self) -> str:
        """Get the current screen name."""
        if not self._client:
            raise RuntimeError("Not connected. Call start() first.")

        response = await self._client.get("/screen")
        data = _json(response)
        self._current_screen = data.get("screen", "unknown")
        return self._current_screen

    async def get_elements(self) -> List[ElementInfo]:
        """Get all UI elements currently visible."""
        if not self._client:
            raise RuntimeError("Not connected. Call start() first.")

        response = await self._client.get("/tree")
        data = _json(response)
        self._current_screen = data.get("screen", "unknown")

        elements = []
        for elem in data.get("elements", []):
            elements.append(
                ElementInfo(
                    test_tag=elem["testTag"],
                    x=elem["x"],
                    y=elem["y"],
                    width=elem["width"],
                    height=elem["height"],
                    center_x=elem["centerX"],
                    center_y=elem["centerY"],
                    text=elem.get("text"),
                    visible=elem.get("visible"),
                )
            )
        return elements

    async def get_element(self, test_tag: str) -> Optional[ElementInfo]:
        """Get info about a specific element by testTag."""
        if not self._client:
            raise RuntimeError("Not connected. Call start() first.")

        response = await self._client.get(f"/element/{test_tag}")
        if response.status_code == 404:
            return None
        data = _json(response)
        if "error" in data:
            raise RuntimeError(f"get_element '{test_tag}' failed: {data['error']}")
        return ElementInfo(
            test_tag=data["testTag"],
            x=data["x"],
            y=data["y"],
            width=data["width"],
            height=data["height"],
            center_x=data["centerX"],
            center_y=data["centerY"],
            text=data.get("text"),
            visible=data.get("visible"),
        )

    async def scroll_into_view(self, test_tag: str, per_direction: int = 40, amount: int = 300) -> bool:
        """Scroll a composed-but-off-screen element onto the screen. Best effort.

        From ciris-client 0.5.206 a positioned element must also be ON SCREEN for
        /wait, /click and /input to accept it (CIRISClient#33). That is the right
        rule -- it is what turns a coordinate gamble into a refusal -- but it means
        anything below the fold of a long form is undrivable until something
        scrolls.

        PLATFORM HISTORY. 0.5.206 had no Android /scroll route at all, so this was
        a no-op there (CIRISClient#33); 0.5.207 added it. 0.5.208 then answered 200
        without moving anything, because dispatch went to the most recently composed
        scrollable rather than one with overflow (CIRISClient#44). The fix makes a
        200 mean the screen MOVED and carries the offsets, and a refusal name why.

        THE BUDGET MUST COVER THE SURFACE, NOT A GUESS AT IT. `per_direction` was
        12, i.e. 3600px, and iOS Settings is 7041px tall: on run 34308760845 the
        scroll walked `600 -> 2099 of 7041`, ran out, and the caller reported
        `btn_logout` as unreachable on a screen that simply continues below the
        fold. 40 x 300px = 12000px covers every surface we drive today, and costs
        nothing when the element is near the top: a refusal ("already at the
        bottom") ends the direction the moment there is no more travel, so the cap
        is only ever reached on a surface that really is that long.

        EXHAUST ONE DIRECTION, THEN THE OTHER -- do not split the budget up front.
        The previous version fixed half the attempts to each direction, so on a
        3142px form it went 900px down and then turned around, never reaching a
        field near the bottom. The refusal contract makes a fixed split
        unnecessary: `already at the bottom` ends the downward phase exactly when
        there is no more travel, so the budget is spent on real movement instead of
        being rationed against a direction we may not need at all.

        Returns True once the element reports ON SCREEN. Never raises: the caller's
        own wait produces the real, message-carrying failure.
        """
        if not self._client:
            return False
        if await self.is_element_visible(test_tag):
            return True
        for direction in ("down", "up"):
            for _ in range(per_direction):
                try:
                    resp = await self._client.post(
                        "/scroll", json={"testTag": test_tag, "direction": direction, "amount": amount}
                    )
                except Exception:  # noqa: BLE001 -- a missing endpoint is not this call's problem to raise
                    return False
                # ONLY 200 MEANS IT SCROLLED (ciris-client 0.5.207+). A refusal is a
                # 404 carrying a reason -- no overflow, already at the end, or an
                # unroutable endpoint on that platform -- and each of those means
                # THIS direction is finished. Surface it: it is the app telling us
                # why, and the caller's own failure will not repeat it.
                if resp.status_code != 200:
                    reason = ""
                    try:
                        body = resp.json()
                        reason = str(body.get("error") or body.get("reason") or "")
                    except Exception:  # noqa: BLE001
                        reason = (resp.text or "").strip()[:160]
                    print(
                        f"    (scroll {direction} for '{test_tag}' refused: HTTP {resp.status_code}"
                        + (f" — {reason}" if reason else "")
                        + ")"
                    )
                    break
                # A 200 CARRIES WHAT IT DID (CIRISClient#44): "down:300 moved
                # 0→300 of 1400". The whole cost of #44 was that an accepted-but-
                # inert scroll looked identical to a working one until a later step
                # failed for an apparently unrelated reason.
                moved = ""
                try:
                    moved = str((resp.json() or {}).get("text") or "").strip()
                except Exception:  # noqa: BLE001
                    moved = ""
                if moved:
                    print(f"    (scroll '{test_tag}' {direction}: {moved})")
                await asyncio.sleep(0.25)
                if await self.is_element_visible(test_tag):
                    return True
        return False

    async def click(self, test_tag: str, timeout: Optional[int] = None) -> bool:
        """
        Click an element by testTag.

        Returns:
            True if clicked successfully, False if element not found
        """
        from tools.qa_runner.harness_screen import ROUTER_YES, ROUTER_YES_ENV

        if test_tag in ROUTER_YES and os.environ.get(ROUTER_YES_ENV) != "1":
            raise RuntimeError(f"refused: {test_tag} opens a port on the router of whoever runs this")
        if not self._client:
            raise RuntimeError("Not connected. Call start() first.")

        # Wait for element first if timeout specified
        if timeout:
            if not await self.wait_for_element(test_tag, timeout=timeout):
                return False

        response = await self._client.post(
            "/click",
            json={"testTag": test_tag},
        )
        data = _json(response)
        if not data.get("success", False):
            error = str(data.get("error", "unknown error"))
            # OFF SCREEN IS RECOVERABLE, AND THE APP SAYS SO. From 0.5.206 /click
            # refuses a positioned element that is not on screen rather than firing
            # a handler nobody could have reached. Scroll to it once and retry;
            # anything else is a real failure and goes straight up.
            if "off screen" in error.lower():
                if await self.scroll_into_view(test_tag):
                    response = await self._client.post("/click", json={"testTag": test_tag})
                    data = _json(response)
                    if data.get("success", False):
                        return True
                    error = str(data.get("error", "unknown error"))
            raise RuntimeError(f"Click '{test_tag}' failed: {error} (response: {data})")
        return True

    async def input_text(
        self,
        test_tag: str,
        text: str,
        clear_first: bool = True,
        timeout: Optional[int] = None,
        verify: bool = True,
    ) -> bool:
        """
        Input text to an element by testTag.

        Args:
            test_tag: The testTag of the input element
            text: Text to input
            clear_first: Whether to clear existing text first
            timeout: Optional timeout to wait for element

        Returns:
            True if input successful, False if element not found
        """
        if not self._client:
            raise RuntimeError("Not connected. Call start() first.")

        # Wait for element first if timeout specified
        if timeout:
            if not await self.wait_for_element(test_tag, timeout=timeout):
                return False

        response = await self._client.post(
            "/input",
            json={
                "testTag": test_tag,
                "text": text,
                "clearFirst": clear_first,
            },
        )
        data = _json(response)
        if not data.get("success", False):
            error = str(data.get("error", "unknown error"))
            # Same recovery as click(): from 0.5.206 /input refuses a positioned
            # element that is off screen, and a login form below the fold is as
            # ordinary as a wizard step. Scroll once, retry, and let anything else
            # surface unchanged.
            if "off screen" in error.lower() and await self.scroll_into_view(test_tag):
                response = await self._client.post(
                    "/input",
                    json={"testTag": test_tag, "text": text, "clearFirst": clear_first},
                )
                data = _json(response)
                if not data.get("success", False):
                    error = str(data.get("error", "unknown error"))
                    raise RuntimeError(f"Input '{test_tag}' failed after scrolling: {error} (response: {data})")
            else:
                raise RuntimeError(f"Input '{test_tag}' failed: {error} (response: {data})")
        if self.config.input_settle_s:
            await asyncio.sleep(self.config.input_settle_s)
        if verify and not _looks_secret(test_tag):
            await self._verify_input_landed(test_tag, text)
        return True

    async def _verify_input_landed(self, test_tag: str, text: str, budget_s: float = 3.0) -> None:
        """success:true means the request was POSTED, not that the field changed.

        On Android and iOS, /input drops a TextInputRequest onto a StateFlow
        and answers success immediately; the Compose field applies it when it
        next collects. A StateFlow keeps only the latest value, so three
        inputs in quick succession can leave the first two applied to nothing
        -- every call acknowledged, the wizard refusing to advance because a
        required field is empty (five-platform run 33708152999, you_step).
        Desktop races too through client 0.5.231 (CIRISClient#240: its /input
        answers after a fixed 100 ms), and its setup fields expose no text, so
        there this read-back is unverifiable and the caller's settle time is
        what protects the next input.

        So read the field back. The client's tree exposes each element's text;
        wait for it to equal what was typed. A field that exposes no text at
        all is reported as unverifiable rather than failed -- but a field that
        reports a DIFFERENT value is the exact defect this exists to catch.
        """
        deadline = time.monotonic() + budget_s
        seen: Optional[str] = None
        exposes_text = False
        while time.monotonic() < deadline:
            el = await self.get_element(test_tag)
            if el is not None:
                if el.text is None:
                    # STRUCTURAL, NOT SLOW. A client that omits `text` for input
                    # elements will omit it however long we poll, so burning the
                    # whole budget per field buys nothing and costs real time --
                    # three fields in the setup wizard, on the platform that is
                    # already the slowest. Conclude on the first clean read.
                    print(f"    (input '{test_tag}' unverifiable: element exposes no text)")
                    return
                exposes_text = True
                seen = el.text
                if seen == text:
                    return
            await asyncio.sleep(0.1)
        if not exposes_text:
            print(f"    (input '{test_tag}' unverifiable: element never appeared)")
            return
        raise RuntimeError(
            f"Input '{test_tag}' was acknowledged but {budget_s:.0f}s later the field holds "
            f"{seen!r}, not {text!r} — the client reported success for input it never applied"
        )

    async def wait_for_element(self, test_tag: str, timeout: Optional[int] = None) -> bool:
        """
        Wait for an element to appear.

        Args:
            test_tag: The testTag to wait for
            timeout: Timeout in milliseconds (default: config.timeout_ms)

        Returns:
            True if the element appeared.

        Raises:
            RuntimeError: if it did not. THIS NEVER RETURNS FALSE — the
                annotation says ``bool`` because it is always ``True``.

        Every ``if not await wait_for_element(...)`` in this package is therefore
        a DEAD BRANCH, and one of them mattered: the setup wizard's AI step used
        it to detect "this is a node-client build with no AI screen, carry on",
        and instead the run failed on the client that has no such screen. Use
        :meth:`wait_for_optional_element` when absence is a legitimate answer.
        """
        if not self._client:
            raise RuntimeError("Not connected. Call start() first.")

        timeout_ms = timeout or self.config.timeout_ms

        response = await self._client.post(
            "/wait",
            json={
                "testTag": test_tag,
                "timeoutMs": timeout_ms,
            },
            timeout=timeout_ms / 1000.0 + 5,  # Add 5s buffer
        )
        data = _json(response)
        if not data.get("success", False):
            error = str(data.get("error", "unknown error"))
            # OFF SCREEN IS THE ONE RECOVERABLE TIMEOUT (0.5.206). The element is
            # there and composed; it is simply below the fold, which for a long
            # form is the normal case rather than an error. Scroll once and ask
            # again — every other timeout means what it says and is raised with
            # the app's own message, which now names what IS drivable.
            if "off screen" in error.lower() and await self.scroll_into_view(test_tag):
                retry_ms = min(timeout_ms, 5000)
                retry = await self._client.post(
                    "/wait",
                    json={"testTag": test_tag, "timeoutMs": retry_ms},
                    timeout=retry_ms / 1000.0 + 5,
                )
                if _json(retry).get("success", False):
                    return True
            raise RuntimeError(f"Wait for element '{test_tag}' timed out after {timeout_ms}ms: {error}")
        return True

    async def wait_for_optional_element(self, test_tag: str, timeout: Optional[int] = None) -> bool:
        """Wait for an element that MAY legitimately not exist.

        Returns True if it appeared, False if it did not. The distinction that
        :meth:`wait_for_element` cannot express: there, absence is a failure; here
        it is data. Use this only where the caller genuinely handles both — an
        optional wait on a required element hides a real break.
        """
        try:
            return await self.wait_for_element(test_tag, timeout=timeout)
        except RuntimeError:
            return False

    async def act(
        self,
        test_tag: str,
        action: str,
        text: Optional[str] = None,
        clear_first: bool = True,
        wait_ms: int = 500,
        filter_tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Combined action + view endpoint. Performs action, waits, returns UI state.

        This is the preferred method for automation as it reduces 3 HTTP calls to 1.

        Args:
            test_tag: Target element's testTag
            action: "click", "input", or "wait"
            text: Text to input (for "input" action)
            clear_first: Clear existing text before input (default: True)
            wait_ms: Milliseconds to wait after action before reading tree (default: 500)
            filter_tags: Optional list of substrings to filter returned elements

        Returns:
            Dict with actionResult, screen, elements, elementCount

        Example:
            result = await helper.act("btn_login_submit", "click", wait_ms=1000)
            print(f"Now on screen: {result['screen']}")

            result = await helper.act(
                "input_skill_md", "input",
                text="---\\nname: My Skill\\n---",
                filter_tags=["skill", "preview"]
            )
        """
        if not self._client:
            raise RuntimeError("Not connected. Call start() first.")

        payload: Dict[str, Any] = {
            "testTag": test_tag,
            "action": action,
            "waitMs": wait_ms,
        }
        if text is not None:
            payload["text"] = text
        payload["clearFirst"] = clear_first
        if filter_tags:
            payload["filterTags"] = filter_tags

        response = await self._client.post("/act", json=payload)
        data = _json(response)

        # Update current screen from response
        self._current_screen = data.get("screen", "unknown")

        # Check if action succeeded
        action_result = data.get("actionResult", {})
        if not action_result.get("success", False):
            error = action_result.get("error", "unknown error")
            raise RuntimeError(f"Act '{action}' on '{test_tag}' failed: {error}")

        return data

    async def wait_for_screen(self, screen_name: str, timeout: Optional[int] = None) -> bool:
        """
        Wait for a specific screen to be displayed.

        Args:
            screen_name: The screen name to wait for (e.g., "Interact", "Login")
            timeout: Timeout in milliseconds

        Returns:
            True if screen found, False if timeout
        """
        timeout_ms = timeout or self.config.timeout_ms
        start = datetime.now()

        while True:
            current = await self.get_screen()
            if current == screen_name:
                return True

            elapsed_ms = (datetime.now() - start).total_seconds() * 1000
            if elapsed_ms >= timeout_ms:
                return False

            await asyncio.sleep(self.config.poll_interval_ms / 1000.0)

    async def is_element_present(self, test_tag: str) -> bool:
        """Is the element COMPOSED — does this build/screen have it at all.

        TWO PREDICATES, TWO NAMES. Until 42e1d172a this method's body WAS
        is_element_visible, and every call site in the harness was written
        against it: "does the login screen show the form or a button", "does
        this build render the fed-ID field", "are we still on the YOU step while
        the age band exists". Those are presence questions, and a control that
        has merely scrolled off the screen must still answer yes — the first
        Android run after the split typed no fed-ID label at all, because the
        field was composed below the fold and the guard now read "not on screen"
        (run #34162161554: "Enter a name for your federation ID to continue").

        Only scroll_into_view and the CSD flow runner need the on-screen answer.
        Everything else asks this. A click or input on a present-but-off-screen
        element self-recovers by scrolling; a guard that skips it does not.
        """
        return await self.get_element(test_tag) is not None

    async def reveal_sidebar_row(self, tag: str) -> Optional[str]:
        """Bring an EpistemicSidebar row on screen: drawer, collapsed group, fold.
        None once it is drivable, else why not.

        Three things hide a row, and every one of them has cost a leg:
        the drawer is closed (mobile chrome); its group is collapsed (iOS run
        34291675402 -- `nav_epistemic_agent_settings` absent while `nav_group_manage`,
        `nav_group_node` and `nav_group_safety` were the only groups on screen, so
        logout failed on an authenticated app); or the row is below the sidebar's
        fold (run 34255952177 at 1200x800). Presence in `/tree` proves none of it --
        the registry never forgets -- so every check here is the on-screen predicate.
        """
        if await self.is_element_visible(tag):
            return None
        if await self.is_element_visible("btn_nav_drawer_open"):
            await self.click("btn_nav_drawer_open")
            await asyncio.sleep(0.5)
        if await self.is_element_visible(tag) or await self.scroll_into_view(tag):
            return None
        groups = sorted(e.test_tag for e in await self.get_elements() if e.test_tag.startswith("nav_group_"))
        for group in groups:
            if not await self.scroll_into_view(group):
                continue
            await self.click(group)
            await asyncio.sleep(0.3)
            if await self.scroll_into_view(tag):
                return None
            await self.scroll_into_view(group)
            await self.click(group)  # wrong group: restore it, or the next toggle inverts
            await asyncio.sleep(0.2)
        return f"{tag!r} is not on screen after opening each sidebar group ({groups or 'no nav_group_* rows'})"

    async def shell(self) -> Shell:
        """Which navigation shell this install renders (shell_nav.detect_shell)."""
        return detect_shell([e.test_tag for e in await self.get_elements()])

    async def reach_surface(self, surface: str) -> Optional[str]:
        """Open the surface `surface` (an EpistemicNav id, e.g. `account`, `nodes`)
        through whichever shell is on screen. None on success, else why not.

        The one navigation entry point (CIRISAgent#1181): the circles shell
        (ciris-client 0.5.224+) walks shell_nav's route; the old rail reveals
        the `nav_epistemic_<id>` row -- drawer, collapsed group, fold -- and
        clicks it, exactly as every call site did before.
        """
        tags = [e.test_tag for e in await self.get_elements()]
        if not shell_composed(tags):
            return "no navigation shell on screen yet (neither the circles nor the rail chrome is composed)"
        if detect_shell(tags) == Shell.CIRCLES:
            return await walk_circles(self, surface)
        tag = row_tag(surface)
        reveal_err = await self.reveal_sidebar_row(tag)
        if reveal_err:
            return reveal_err
        try:
            if not await self.click(tag):
                return f"click on {tag!r} did not succeed"
        except RuntimeError as e:
            return f"click on {tag!r} failed: {e}"
        return None

    async def navigate_to_surface(self, screen_name: str, timeout_ms: int = 8000) -> Optional[str]:
        """Reach `screen_name` through the app's navigation. None on success, else why not.

        On the circles shell (0.5.224+) this is shell_nav's route for the
        screen's surface; everything below is the old rail's walk, unchanged.

        This is how a CSD flow gets to its starting screen: the flow's first
        `requires: screen:` names where it starts, and this walks there so the
        flow never encodes the hop (FSD/CSD_STANDARD.md §5). Every tag used is
        the client's OWN rule, not a guess -- EpistemicSidebar.kt derives the row
        tag as `nav_epistemic_<surface id, '-' -> '_'>` and the group toggle as
        `nav_group_<group.id>`; `/screen` reports the Kotlin class name, and the
        surface id is that name in kebab case (EpistemicNav.kt: `LayerFamily` is
        `layer-family`). Groups other than the active one start COLLAPSED, and a
        toggle on an expanded group collapses it, so a group is opened only
        until the row appears and closed again if it was the wrong one. A child
        surface (Constitutional under LayerGlobalCommons) is rendered only while
        its parent is expanded; the parent is reached first, which expands it.
        """
        current = await self.get_screen()
        if current == screen_name:
            return None
        if await self.shell() == Shell.CIRCLES:
            err = await walk_circles(self, surface_for_screen(screen_name))
            if err:
                return err
            if not await self.wait_for_screen(screen_name, timeout=timeout_ms):
                return f"walked the circles route to {screen_name!r} but the screen is {await self.get_screen()!r}"
            return None
        tag = surface_tag(screen_name)
        if not await self.is_element_visible(tag):
            parent = NESTED_SURFACE_PARENT.get(_surface_id(screen_name))
            if parent and parent != current:
                err = await self.navigate_to_surface(parent, timeout_ms=timeout_ms)
                if err:
                    return f"{screen_name} sits under {parent}, which could not be reached: {err}"
        reveal_err = await self.reveal_sidebar_row(tag)
        if reveal_err:
            return reveal_err
        if not await self.click(tag):
            return f"click on {tag!r} did not succeed"
        if not await self.wait_for_screen(screen_name, timeout=timeout_ms):
            return f"clicked {tag!r} but the screen is {await self.get_screen()!r}, not {screen_name!r}"
        return None

    async def is_element_visible(self, test_tag: str) -> bool:
        """Is the element ON SCREEN — not merely composed.

        THIS USED TO RETURN `elem is not None`, which is "does the app remember
        composing this", and under registry-never-forgets that is true forever.
        The cost was not theoretical: scroll_into_view checks this after each
        scroll to decide whether to stop, so it ALWAYS stopped after the first
        one. On Android's YOU step that meant scrolling 300px of a 3142px form
        and reporting success, which then surfaced as /input refusing an element
        we had just declared visible (run #34157933301).

        `visible` is reported by ciris-client 0.5.206+. When it is absent -- an
        older client -- fall back to geometry rather than to presence: a
        zero-sized rect is not on screen either, and that is the shape the
        zero-width age bands had (CIRISClient#42).
        """
        elem = await self.get_element(test_tag)
        if elem is None:
            return False
        if elem.visible is not None:
            return bool(elem.visible)
        return elem.width > 0 and elem.height > 0

    async def get_element_list(self) -> Dict[str, ElementInfo]:
        """Get all elements as a dict keyed by testTag."""
        elements = await self.get_elements()
        return {e.test_tag: e for e in elements}

    # =========================================================================
    # High-level action methods with built-in polling
    # =========================================================================

    async def click_and_wait_for_screen(self, test_tag: str, expected_screen: str, timeout_ms: int = 5000) -> bool:
        """
        Click an element and wait for screen to change.

        Args:
            test_tag: Element to click
            expected_screen: Screen name to wait for
            timeout_ms: Timeout in milliseconds

        Returns:
            True if screen changed to expected, False on timeout
        """
        if not await self.click(test_tag):
            return False

        return await self.wait_for_screen(expected_screen, timeout=timeout_ms)

    async def click_and_wait_for_element(self, test_tag: str, wait_for_tag: str, timeout_ms: int = 5000) -> bool:
        """
        Click an element and wait for another element to appear.

        Args:
            test_tag: Element to click
            wait_for_tag: Element to wait for after click
            timeout_ms: Timeout in milliseconds

        Returns:
            True if element appeared, False on timeout
        """
        if not await self.click(test_tag):
            return False

        return await self.wait_for_element(wait_for_tag, timeout=timeout_ms)

    async def input_and_verify(self, test_tag: str, text: str, clear_first: bool = True) -> bool:
        """
        Input text and verify the element received it.

        Args:
            test_tag: Element to input text into
            text: Text to input
            clear_first: Whether to clear existing text

        Returns:
            True if input successful
        """
        return await self.input_text(test_tag, text, clear_first=clear_first)

    async def login(
        self,
        username: str = "admin",
        password: str = "qa_test_password_12345",
        timeout_ms: int = 10000,
    ) -> bool:
        """
        Perform login flow and wait for Interact screen.

        Args:
            username: Username to login with
            password: Password to login with
            timeout_ms: Timeout for screen transition

        Returns:
            True if login successful and reached Interact screen
        """
        # Wait for login screen
        if not await self.wait_for_screen("Login", timeout=timeout_ms):
            # Maybe already logged in?
            current = await self.get_screen()
            if current == "Interact":
                return True
            return False

        # The Login screen is a landing page with sign-in-method tiles
        # (btn_google_signin / btn_apple_signin, btn_local_login) and the
        # username/password fields are revealed only after btn_local_login is
        # chosen.
        #
        # This comment used to say the chooser was iOS/Android only and that
        # "Desktop's Login shows input_username directly". That is true of LINUX
        # desktop and FALSE of WINDOWS desktop, where the tree is
        # btn_google_signin / btn_local_login / btn_login_reset_device / ... and
        # carries no input_username until the tile is clicked. The probe below
        # was already platform-agnostic and handled it correctly; the comment
        # was not, and it sent the step-by-step desktop-login flow down a path
        # that assumed the form was always present.
        is_mobile_login = False
        if not await self.is_element_present("input_username"):
            if await self.is_element_present("btn_local_login"):
                is_mobile_login = True
                await self.click("btn_local_login")
                # Wait briefly for the local-credentials panel to render
                await self.wait_for_element("input_username", timeout=3000)

        # Input credentials. On iOS/Android, KMP TextField uses a StateFlow
        # for the bound value — text entered via /input doesn't reach the
        # view model synchronously, and back-to-back inputs race the
        # StateFlow commit (documented in apps/ios/CLAUDE.md as
        # "Text input needs 2-second delay between fields"). Insert that
        # delay only on mobile; desktop's Compose state updates are
        # synchronous and don't need it.
        if not await self.input_text("input_username", username):
            return False
        if is_mobile_login:
            await asyncio.sleep(2.0)
        if not await self.input_text("input_password", password):
            return False
        if is_mobile_login:
            await asyncio.sleep(2.0)

        # Click login and wait for Interact screen
        return await self.click_and_wait_for_screen("btn_login_submit", "Interact", timeout_ms=timeout_ms)

    async def navigate_to(self, screen_name: str, timeout_ms: int = 5000) -> bool:
        """
        Navigate to a screen using the EpistemicSidebar (post-2.9.4 nav chrome)
        or the legacy menu for screens not yet migrated.

        Args:
            screen_name: Screen to navigate to (e.g., "Network", "Adapters",
                "Settings")
            timeout_ms: Timeout for navigation

        Returns:
            True if navigation successful
        """
        # Map screen names to:
        #   - EpistemicSidebar nav rows (preferred for post-2.9.4 nav)
        #   - Legacy menu items / direct buttons (fallback)
        # Sidebar tags follow `nav_epistemic_<slug>` where slug = surface id
        # with hyphens normalized to underscores.
        menu_items = {
            # Sidebar-driven (2.9.4 EpistemicSidebar). The federation transport
            # hub is the Global Commons layer in the Commons group (2.9.6 deleted
            # the separate Network/Federation surfaces; this is the canonical name).
            "Global Commons": "nav_epistemic_layer_global_commons",
            # Legacy menu-driven
            "Adapters": "menu_adapters",
            "Settings": "btn_settings",  # Direct button, not in menu
            # Add more as needed
        }

        menu_tag = menu_items.get(screen_name)
        if not menu_tag:
            print(f"Unknown screen: {screen_name}")
            return False

        # Settings has a direct button (pre-sidebar legacy chrome)
        if screen_name == "Settings":
            return await self.click_and_wait_for_screen("btn_settings", "Settings", timeout_ms=timeout_ms)

        # Sidebar-driven navigation — the EpistemicSidebar is always rendered
        # post-login (no toggle). Click the nav row directly, then wait for
        # the destination's root testTag.
        if menu_tag.startswith("nav_epistemic_") and await self.shell() == Shell.CIRCLES:
            # Circles shell (0.5.224+, CIRISAgent#1181): no groups to expand;
            # the route is circle -> tab -> row, walked by shell_nav.
            if await walk_circles(self, menu_tag[len("nav_epistemic_") :].replace("_", "-")):
                return False
            if screen_name == "Global Commons":
                try:
                    return await self.wait_for_element("screen_network_hub", timeout=timeout_ms)
                except RuntimeError:
                    return False
            return await self.wait_for_screen(screen_name, timeout=timeout_ms)

        if menu_tag.startswith("nav_epistemic_"):
            # Old rail (<= 0.5.223). Each surface lives in a collapsible group; the active group is
            # expanded on render and others are collapsed. If the destination
            # row isn't visible yet, expand its group first via the
            # nav_group_<id> header (also a testableClickable).
            screen_groups = {
                # Global Commons lives in the Commons group (id "commons-layers").
                "Global Commons": "nav_group_commons-layers",
            }
            screen_roots = {
                "Global Commons": "screen_network_hub",
            }
            group_tag = screen_groups.get(screen_name)
            root_tag = screen_roots.get(screen_name)

            if not await self.is_element_present(menu_tag):
                if group_tag is not None and await self.is_element_present(group_tag):
                    await self.click(group_tag)
                    try:
                        await self.wait_for_element(menu_tag, timeout=2000)
                    except RuntimeError:
                        return False
                else:
                    return False

            if not await self.click(menu_tag):
                return False
            if root_tag is not None:
                try:
                    return await self.wait_for_element(root_tag, timeout=timeout_ms)
                except RuntimeError:
                    return False
            # No known root testTag — fall back to screen-name polling.
            return await self.wait_for_screen(screen_name, timeout=timeout_ms)

        # For legacy menu items, first open menu
        if not await self.click_and_wait_for_element("btn_menu", menu_tag, timeout_ms=2000):
            return False

        # Click menu item
        return await self.click_and_wait_for_screen(menu_tag, screen_name, timeout_ms=timeout_ms)

    async def attach_file(
        self,
        filename: str,
        media_type: str,
        data_base64: str,
        size_bytes: int,
    ) -> bool:
        """
        Inject a file attachment via test automation (bypasses native file picker).

        Args:
            filename: Display name (e.g., "photo.jpg")
            media_type: MIME type (e.g., "image/jpeg", "application/pdf")
            data_base64: Base64-encoded file content
            size_bytes: File size in bytes

        Returns:
            True if injection successful
        """
        if not self._client:
            raise RuntimeError("Not connected. Call start() first.")

        response = await self._client.post(
            "/inject-file",
            json={
                "filename": filename,
                "mediaType": media_type,
                "dataBase64": data_base64,
                "sizeBytes": size_bytes,
            },
        )
        data = _json(response)
        if not data.get("success", False):
            error = data.get("error", "unknown error")
            raise RuntimeError(f"File injection '{filename}' failed: {error} (response: {data})")
        return True

    async def attach_file_from_path(self, file_path: str) -> bool:
        """
        Read a file from disk, base64-encode it, and inject as attachment.

        Args:
            file_path: Path to the file on disk

        Returns:
            True if injection successful
        """
        import base64
        import os

        path = Path(file_path)
        if not path.exists():
            print(f"File not found: {file_path}")
            return False

        size_bytes = path.stat().st_size
        if size_bytes > 10 * 1024 * 1024:
            print(f"File too large: {size_bytes} bytes (max 10MB)")
            return False

        data = path.read_bytes()
        data_base64 = base64.b64encode(data).decode("ascii")

        # Guess MIME type from extension
        ext = path.suffix.lower()
        media_type = {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".gif": "image/gif",
            ".webp": "image/webp",
            ".pdf": "application/pdf",
            ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        }.get(ext, "application/octet-stream")

        return await self.attach_file(
            filename=path.name,
            media_type=media_type,
            data_base64=data_base64,
            size_bytes=size_bytes,
        )

    async def clear_attachments(self) -> bool:
        """Clear all file attachments via test automation."""
        if not self._client:
            raise RuntimeError("Not connected. Call start() first.")

        response = await self._client.post("/clear-attachments")
        data = _json(response)
        if not data.get("success", False):
            error = data.get("error", "unknown error")
            raise RuntimeError(f"Clear attachments failed: {error} (response: {data})")
        return True

    async def status(self) -> Dict[str, Any]:
        """
        Get current status: screen and elements.

        Returns:
            Dict with screen name and element list
        """
        elements = await self.get_elements()
        return {
            "screen": self._current_screen,
            "elements": [e.test_tag for e in elements],
            "count": len(elements),
        }

    async def poll_until(
        self,
        condition: callable,
        timeout_ms: int = 5000,
        poll_interval_ms: int = 100,
    ) -> bool:
        """
        Poll until a condition is met.

        Args:
            condition: Async callable that returns True when condition is met
            timeout_ms: Timeout in milliseconds
            poll_interval_ms: Poll interval in milliseconds

        Returns:
            True if condition met, False on timeout
        """
        start = datetime.now()
        while True:
            if await condition():
                return True

            elapsed_ms = (datetime.now() - start).total_seconds() * 1000
            if elapsed_ms >= timeout_ms:
                return False

            await asyncio.sleep(poll_interval_ms / 1000.0)



def _json(response: "httpx.Response"):
    """Parse a test-server response; tolerate a raw control character, and SAY SO.

    The iOS automation server is a hand-rolled POSIX HTTP server (CIRISClient#33)
    and, the first time it ever answered in CI, every response failed strict
    JSON parsing: "Invalid control character at: line 1 column 77" (run
    33777943107). A driver that dies on that learns nothing -- not which route,
    not which bytes. So: try strict; on a control-character failure, parse with
    strict=False (the same payload, control characters allowed inside strings)
    and print the offending bytes with the position, escaped, so the report
    upstream can quote them. Anything else stays a hard error.
    """
    import json as _json_mod

    try:
        return response.json()
    except ValueError as exc:
        text = response.text
        try:
            data = _json_mod.loads(text, strict=False)
        except ValueError:
            raise exc
        pos = getattr(exc, "pos", None)
        lo = max(0, (pos or 0) - 40)
        window = text[lo:(pos or 0) + 40].encode("unicode_escape").decode("ascii")
        print(
            f"    (test server returned invalid JSON on {response.request.method} "
            f"{response.request.url.path}: {exc}; parsed leniently. bytes around the fault: {window!r})"
        )
        return data


class _OneSegmentTransport(httpx.AsyncBaseTransport):
    """Deliver the whole request -- status line, headers, body -- in one write.

    For a server that does a single recv() and parses what it got. Minimal on
    purpose: HTTP/1.1, Connection: close, read the response to EOF, hand httpx
    the status, headers and body. Nothing else the gate needs.
    """

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        body = request.content or b""
        target = url.raw_path.decode("ascii") if isinstance(url.raw_path, (bytes, bytearray)) else str(url.raw_path)
        head = [f"{request.method} {target} HTTP/1.1", f"Host: {url.host}:{url.port or 80}", "Connection: close"]
        for k, v in request.headers.items():
            if k.lower() in ("host", "connection", "content-length", "transfer-encoding"):
                continue
            head.append(f"{k}: {v}")
        head.append(f"Content-Length: {len(body)}")
        wire = ("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + body

        reader, writer = await asyncio.open_connection(url.host, url.port or 80)
        try:
            writer.write(wire)          # ONE write: this is the entire point
            await writer.drain()
            raw = await reader.read(-1)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

        head_end = raw.find(b"\r\n\r\n")
        if head_end < 0:
            raise httpx.TransportError(f"no header terminator in response from {url}")
        head_lines = raw[:head_end].decode("latin-1").split("\r\n")
        try:
            status = int(head_lines[0].split(" ", 2)[1])
        except (IndexError, ValueError) as exc:
            raise httpx.TransportError(f"bad status line {head_lines[0]!r} from {url}") from exc
        headers = []
        for line in head_lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers.append((k.strip(), v.strip()))
        return httpx.Response(status, headers=headers, content=raw[head_end + 4:], request=request)

_SECRET_MARKERS = ("password", "secret", "token", "api_key", "apikey")


def _looks_secret(test_tag: str) -> bool:
    """Masked fields cannot be read back; do not pretend to verify them."""
    t = test_tag.lower()
    return any(m in t for m in _SECRET_MARKERS)


async def describe_test_server(server_url: str = "http://localhost:8091") -> str:
    """Say WHAT the test server answered, for a failure message worth reading.

    `check_desktop_app_running` collapses three very different situations into
    one False — nothing listening, listening but not test mode, and listening but
    answering something unexpected — and the caller then prints a single message
    naming only the second. On Android that produced "the Desktop app is not
    running with test mode enabled" moments after bring-up had reported the test
    server reachable on the same port, which reads as a contradiction and sends
    the reader after the wrong thing entirely.
    """
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(f"{server_url}/health")
    except Exception as exc:  # noqa: BLE001
        return f"nothing answered at {server_url}/health ({type(exc).__name__})"
    try:
        data = _json(response)
    except ValueError:
        return f"{server_url}/health returned {response.status_code}, not JSON: {response.text[:120]!r}"
    if data.get("status") != "ok":
        return f"{server_url}/health says status={data.get('status')!r} (payload: {data})"
    if not data.get("testMode", False):
        return (
            f"{server_url}/health is UP but testMode is {data.get('testMode')!r} — the app is "
            f"running WITHOUT test mode (payload: {data})"
        )
    return f"{server_url}/health ok, testMode enabled"


async def attribute_device_failure(
    server_url: str, backend_url: str, node_url: Optional[str] = None
) -> str:
    """Which layer died: the automation server, or the whole app process?

    On Android the automation port is reached through an adb forward, and adb
    accepts on the HOST socket before it tries the device. If the device-side
    port is gone, adb accepts and then closes — byte-identical to a live server
    whose request handler died. So the exception seen on :9091 alone cannot
    tell a dead app process from a dead accept loop.

    In run 33704781359 that ambiguity WAS the question. The automation server
    had answered /health with testMode=true seconds earlier, then returned
    RemoteProtocolError, and from the host there was no way to say whether the
    client's accept loop had died or the whole app had been killed — a
    different owner in each case.

    The sibling port settles it. The embedded Python backend is a separate
    listener, on a separate forward, inside the SAME app process:

      backend answers  -> the process is ALIVE; only the automation server
                          stopped. Client-side (the automation surface).
      backend is gone  -> the process itself died; look for an OOM/low-memory
                          kill in logcat, not for an accept-loop bug.

    THAT SECOND INFERENCE IS FALSE UNDER run-without-AI (CIRISAgent#1149). There
    the agent API on :8080 is SUPPOSED to be gone: setup/complete hands the
    process over to a ciris-server node on :4243, so "the sibling port is dead"
    is the feature working, not evidence of a process kill. Pass `node_url` and
    the node is probed before any death is declared — a live node means the
    handover succeeded and the ports say nothing about whether the app survived.
    """
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(f"{backend_url}/v1/system/health")
        alive = r.status_code in (200, 401, 403)
        detail = f"HTTP {r.status_code}"
    except Exception as exc:  # noqa: BLE001
        alive = False
        detail = type(exc).__name__

    if alive:
        return (
            f"the app PROCESS IS ALIVE — the embedded backend at {backend_url} still "
            f"answers ({detail}), so only the automation server on {server_url} stopped. "
            "Look at the automation surface, not at a process death."
        )
    if node_url:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                nr = await client.get(f"{node_url.rstrip('/')}/v1/identity")
            node_up = nr.status_code < 500
            node_detail = f"HTTP {nr.status_code}"
        except Exception as exc:  # noqa: BLE001
            node_up = False
            node_detail = type(exc).__name__
        if node_up:
            return (
                f"the agent API at {backend_url} is gone BY DESIGN — this is a run-without-AI "
                f"leg and the node at {node_url} answers ({node_detail}), so the hand-off "
                f"succeeded. The ports cannot tell you whether the app process survived; only "
                f"{server_url} stopped answering. Look at the client: after the hand-off it must "
                f"drive the NODE, and a client still polling {backend_url} will spin forever."
            )
        return (
            f"BOTH backends are unreachable — the agent API at {backend_url} ({detail}) and the "
            f"node at {node_url} ({node_detail}). On a run-without-AI leg the agent API is meant "
            f"to be gone, so the node being gone too is the real failure: the hand-off did not "
            f"land. Check the [RUN-WITHOUT-AI] lines in the agent log for the exec, then the "
            f"node's own log."
        )
    return (
        f"the app PROCESS IS GONE — the embedded backend at {backend_url} is also "
        f"unreachable ({detail}), so both listeners died together. Look for a process "
        "kill (OOM / low-memory) in logcat before suspecting the automation server."
    )


async def check_desktop_app_running(server_url: str = "http://localhost:8091") -> bool:
    """Check if the CIRIS Desktop app is running with test mode enabled."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(f"{server_url}/health")
            data = _json(response)
            return data.get("status") == "ok" and data.get("testMode", False)
    except Exception:
        return False


def ensure_desktop_app_running(server_url: str = "http://localhost:8091") -> None:
    """
    Check if desktop app is running, print instructions if not.

    Raises:
        RuntimeError if desktop app is not running
    """
    import asyncio

    async def _check():
        if not await check_desktop_app_running(server_url):
            raise RuntimeError(
                "\n"
                "❌ CIRIS Desktop app is not running with test mode enabled.\n"
                "\n"
                "To run tests, start the desktop app with test mode:\n"
                "\n"
                "  export CIRIS_TEST_MODE=true\n"
                "  cd client && ./gradlew :desktopApp:run\n"
                "\n"
                "Or in a single command:\n"
                "\n"
                "  CIRIS_TEST_MODE=true cd client && ./gradlew :desktopApp:run\n"
            )

    asyncio.get_event_loop().run_until_complete(_check())
