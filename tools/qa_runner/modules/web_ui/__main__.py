#!/usr/bin/env python3
"""
Desktop App / Web UI QA Runner CLI

End-to-end UI testing for CIRIS Desktop app and web interface.

Usage:
    python -m tools.qa_runner.modules.web_ui [command] [options]

Commands:
    desktop         Test the CIRIS Desktop app (uses TestAutomationServer)
    desktop-login   Test login flow on desktop app
    desktop-chat    Test chat interaction on desktop app
    desktop-setup   Drive the NODE-CLIENT first-run wizard (announce decision,
                    gated trace opt-in, fed-ID label, age range; NO LLM step)
    desktop-catchup Drive the catch-up Add-Federation-ID flow
                    (btn_add_federation_id -> input_fed_label ->
                    toggle_announce_ownership -> btn_add_fedid_confirm)
    desktop-up      Full orchestration: wipe -> setup via API -> launch -> login
    e2e             Run full end-to-end test flow (browser-based, legacy)
    setup           Test only setup wizard steps (browser-based, agent flow)
    interact        Test only interaction steps (browser-based)
    models          Test only model listing feature (browser-based, agent flow)
    licensed_agent  First-time licensed agent flow (Portal device auth)
    list            List available tests

Examples:
    # Test desktop app (requires CIRIS_TEST_MODE=true)
    python -m tools.qa_runner.modules.web_ui desktop

    # Test desktop app login flow
    python -m tools.qa_runner.modules.web_ui desktop-login

    # Test desktop app chat
    python -m tools.qa_runner.modules.web_ui desktop-chat

    # Legacy browser-based E2E test
    python -m tools.qa_runner.modules.web_ui e2e --wipe

    # Use mock LLM (no API key needed)
    python -m tools.qa_runner.modules.web_ui e2e --mock-llm
"""

# Windows cp1252 consoles raise UnicodeEncodeError on any non-ASCII glyph, which
# takes the whole process down. main.py / cli.py / desktop_launcher already call
# this; the QA runner never did, so it crashed on Windows CI before reaching a
# single test — which is why this harness had never run there.
try:
    from ciris_engine.logic.utils import win_console as _win_console

    _win_console.setup()
except Exception:  # pragma: no cover - never let the shim stop the runner
    pass

import argparse
import asyncio
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

import requests

from tools.qa_runner.csd5.export import Csd5Export, Csd5ExportError
from tools.qa_runner.platform_procs import temp_path

from .browser_helper import BrowserConfig, ensure_playwright_installed
from .desktop_app_helper import DesktopAppConfig, DesktopAppHelper, attribute_device_failure, check_desktop_app_running
from .federation_walk_test import FederationWalkTest
from .server_manager import ServerConfig
from .shell_nav import CIRCLES_ROUTES, circles_elements, detect_shell
from .test_cases import WebUITestConfig
from .test_runner import WebUITestRunner, run_web_ui_tests

#: The setup wizard's privacy step (ciris-client 0.6); its tags come from the client's CSD/5 export.
PRIVACY_CARD = "CSD-148"
#: The 0.6 setup completion summary: its Continue is the person's to press (CIRISClient SetupScreen completeActions).
COMPLETION_CARD = "CSD-147"


def setup_is_rendered(screen: str, elements: List[object]) -> bool:
    """The Setup wizard is on screen: named Setup AND something is composed.

    The name alone is not proof (CIRISClient#149): the client can report the
    navigation target while the Startup splash -- with no drivable elements --
    is still what the user sees.
    """
    return screen == "Setup" and len(elements) > 0


@dataclass
class DesktopTestResult:
    """Result of a desktop app test."""

    name: str
    success: bool
    duration_ms: float
    error: Optional[str] = None
    screen: Optional[str] = None


class DesktopAppTestRunner:
    """
    Test runner for CIRIS Desktop app.

    Uses the embedded TestAutomationServer for native Compose automation.
    """

    def __init__(self, config: Optional[DesktopAppConfig] = None, verbose: bool = False):
        self.config = config or DesktopAppConfig()
        self.verbose = verbose
        self.helper: Optional[DesktopAppHelper] = None
        self.results: List[DesktopTestResult] = []

    async def start(self) -> "DesktopAppTestRunner":
        """Start the test runner and connect to desktop app."""
        self.helper = DesktopAppHelper(self.config)
        await self.helper.start()
        return self

    async def stop(self) -> None:
        """Stop the test runner."""
        if self.helper:
            await self.helper.stop()
            self.helper = None

    def _log(self, msg: str) -> None:
        """Log a message if verbose mode is enabled."""
        if self.verbose:
            print(f"  {msg}")

    async def _click_next(self) -> bool:
        """Press the wizard's advance button (one tag for every step)."""
        return bool(await self.helper.click("btn_next"))

    def _privacy_card(self) -> Optional[Csd5Export]:
        """The client's CSD/5 export when it carries the setup privacy card, else None (a pre-0.6 client).

        CIRIS_CSD5_EXPORT names the export the five-platform workflow fetched with the client preview. An export
        that is named but cannot be read is an error, not "no privacy step": a silent None would skip the step.
        """
        path = os.environ.get("CIRIS_CSD5_EXPORT", "").strip()
        if not path:
            return None
        export = Csd5Export.load(path)
        try:
            export.card(PRIVACY_CARD)
        except Csd5ExportError as exc:
            self._log(f"PRIVACY: {exc}")
            return None
        return export

    async def _dump_tree(self, label: str) -> None:
        """Print every testTag currently composed, for a failed element wait.

        Deliberately unconditional -- not gated on --verbose. This runs when
        something has ALREADY failed, and it is the difference between a CI log
        that says "Element not found: input_username" (which costs another full
        round trip to learn anything) and one that says which screen variant
        actually rendered. Never raises: a diagnostic that can fail replaces the
        real error with its own.
        """
        try:
            elements = await self.helper.get_elements()
            print(f"  [tree:{label}] screen={self.helper.current_screen!r} elements={len(elements)}")
            for e in elements:
                print(f"      {e.test_tag}")
            if not elements:
                print("      (nothing composed — the app rendered no tagged elements at all)")
        except Exception as exc:
            print(f"  [tree:{label}] could not read the element tree: {type(exc).__name__}: {exc}")

    async def _safe_screen(self) -> Optional[str]:
        """The current screen name, or None -- never an exception.

        run_test used to call get_screen() unguarded in BOTH branches, including
        the except branch. When the app's automation server stopped answering,
        the retry in the except branch raised httpx.ConnectError straight out of
        the harness: no [FAIL] line, no screenshot, no diagnostics, a bare stack
        trace ending in "All connection attempts failed" (iOS, 2026-09-04, right
        after join_federation had succeeded through the same server).
        """
        if not self.helper:
            return None
        try:
            return await self.helper.get_screen()
        except Exception:  # noqa: BLE001 - a screen name is decoration, not evidence
            return None

    @staticmethod
    def _is_dead_server(exc: BaseException) -> bool:
        text = f"{type(exc).__name__}: {exc}"
        return any(
            k in text
            for k in (
                "ConnectError",
                "ConnectTimeout",
                "RemoteProtocolError",
                "ReadError",
                "All connection attempts failed",
                "Connection refused",
                "Connection reset",
            )
        )

    async def _attribute_dead_server(self) -> str:
        """Which layer died: the automation server, or the whole app process.

        attribute_device_failure() already answers that by probing the embedded
        backend on its sibling port; the answer just never reached a failure
        that escaped run_test. On iOS the app-container diagnostics are gathered
        here as well, since the bring-up's failure-path collector does not run
        for a leg that came up and died later.
        """
        args = _LAST_ARGS
        try:
            server_url = str(getattr(getattr(self.helper, "_client", None), "base_url", "") or "").rstrip("/")
            api_port = getattr(args, "port", None) or 8080
            # On a run-without-AI leg :8080 is gone BY DESIGN — the agent hands the
            # process to a ciris-server node on :4243. Hand the node URL over so the
            # verdict does not report the feature working as a process death
            # (CIRISAgent#1149).
            node_url = None
            if args is not None and getattr(args, "run_without_ai", False):
                node_url = getattr(args, "node_url", None) or "http://127.0.0.1:4243"
            verdict = await attribute_device_failure(
                server_url or "http://localhost:9091", f"http://127.0.0.1:{api_port}", node_url
            )
        except Exception as exc:  # noqa: BLE001
            verdict = f"(could not attribute the dead server: {type(exc).__name__}: {exc})"
        if args is not None and getattr(args, "ios", False):
            try:
                _ios_diagnostics(
                    _ios_pick_simulator(getattr(args, "ios_udid", None)),
                    getattr(args, "ios_bundle_id", None) or "ai.ciris.mobile",
                )
            except Exception as exc:  # noqa: BLE001
                verdict += f"\n        (iOS diagnostics failed: {type(exc).__name__}: {exc})"
        return verdict

    async def run_test(self, name: str, test_fn) -> DesktopTestResult:
        """Run a single test and record result."""
        start = datetime.now()
        try:
            await test_fn()
            duration = (datetime.now() - start).total_seconds() * 1000
            result = DesktopTestResult(
                name=name,
                success=True,
                duration_ms=duration,
                screen=await self._safe_screen(),
            )
            print(f" [OK] {name} ({duration:.0f}ms)")
        except Exception as e:
            duration = (datetime.now() - start).total_seconds() * 1000
            error = str(e)
            if self._is_dead_server(e):
                # THE AUTOMATION SERVER STOPPED ANSWERING MID-FLOW. Name the layer
                # instead of letting the next probe crash the harness.
                error = (
                    f"the client's automation server stopped answering during '{name}' "
                    f"({type(e).__name__}: {e}).\n        " + await self._attribute_dead_server()
                )
            result = DesktopTestResult(
                name=name,
                success=False,
                duration_ms=duration,
                error=error,
                screen=await self._safe_screen(),
            )
            print(f" [FAIL] {name}: {error}")
        self.results.append(result)
        return result

    async def test_login_flow(
        self,
        username: str = "admin",
        password: str = "qa_test_password_12345",
        run_without_ai: bool = False,
    ) -> bool:
        """Test the login flow on the desktop app."""
        print("\n Testing Login Flow")

        if not self.helper:
            raise RuntimeError("Test runner not started")

        # A SESSION MAY ALREADY EXIST. After the run-without-AI hand-off the
        # client (0.5.212+, CIRISClient#48) auto-logs in against the node and
        # lands on Interact; waiting 30 s for a Login screen that will never
        # come marked a correct hand-off as failed. The assertion this leg
        # exists for is the CREDENTIAL login against that backend, so log out
        # and drive it rather than accepting the auto-login as the answer.
        # The home for a signed-in session depends on the mode: Interact with an
        # agent, Contacts without one (homeScreen(hasAgent), CIRISApp.kt). With
        # server 0.5.245 the post-setup claimed-session collect succeeds, so a
        # run-without-AI install lands on Contacts ALREADY SIGNED IN (CIRISClient,
        # 2026-11-10) -- treating that as "no prior session" waited 30 s for a
        # Login screen that never comes.
        async def release_auto_login():
            screen = await self.helper.get_screen()
            # Startup is transient: the client is still probing and has not
            # chosen Login or a home yet. Deciding there read "no session" on
            # Android, then the app landed on Interact signed in and the Login
            # wait timed out (run 42758326718). Let it settle first.
            settle_until = datetime.now().timestamp() + 30
            while screen == "Startup" and datetime.now().timestamp() < settle_until:
                await asyncio.sleep(0.5)
                screen = await self.helper.get_screen()
            signed_in_homes = ("Interact", "Contacts") if run_without_ai else ("Interact",)
            if screen not in signed_in_homes:
                self._log(f"no prior session (screen={screen}); the credential login is driven from here")
                return
            self._log(
                "the post-setup auto-login already established a session — logging out to exercise the credential login"
            )
            await self._logout()

        await self.run_test("release_auto_login", release_auto_login)

        # Wait for login screen
        async def wait_for_login():
            self._log("Waiting for login screen...")
            if not await self.helper.wait_for_screen("Login", timeout=30000):
                raise RuntimeError("Login screen did not appear")
            self._log(f"Current screen: {self.helper.current_screen}")

        await self.run_test("wait_for_login_screen", wait_for_login)

        # Reveal the local-credentials panel if the Login screen is a chooser.
        #
        # WINDOWS SHOWS A CHOOSER AND LINUX DOES NOT. The element tree on a
        # failing Windows run was:
        #
        #   screen='Login' elements=8
        #     btn_google_signin  btn_local_login  btn_login_reset_device
        #     btn_privacy_policy btn_server_status language_selector
        #     login_language_selector txt_owner_hint
        #
        # No input_username anywhere -- it is composed only after
        # btn_local_login is clicked. On Linux the same build lands straight on
        # the credential form, which is why this flow passed 6/6 here and failed
        # 5 of 6 there.
        #
        # desktop_app_helper.login() already probes for exactly this, but its
        # comment calls it an "iOS/Android landing page" and says "Desktop's
        # Login shows input_username directly". That is true of Linux desktop
        # and false of Windows desktop, and this step-by-step flow never had the
        # probe at all.
        async def reveal_local_login():
            if await self.helper.is_element_present("input_username"):
                self._log("Login screen shows the credential form directly")
                return
            if not await self.helper.is_element_present("btn_local_login"):
                await self._dump_tree("reveal_local_login")
                raise RuntimeError("Login screen has neither input_username nor btn_local_login")
            self._log("Login screen is a provider chooser — selecting local login")
            await self.helper.click("btn_local_login")
            await self.helper.wait_for_element("input_username", timeout=5000)

        await self.run_test("reveal_local_login", reveal_local_login)

        # Wait for username input
        async def wait_for_username_input():
            self._log("Waiting for username input...")
            # try/except, not `if not await ...`: wait_for_element RAISES on
            # timeout rather than returning False, so a truthiness check never
            # runs and the diagnostic below would be silently skipped -- which
            # is exactly what happened on the first attempt at this.
            try:
                found = await self.helper.wait_for_element("input_username", timeout=10000)
            except Exception:
                # Dump what IS on screen, then re-raise unchanged. "Element not
                # found" on its own cost a full Windows CI round trip to learn
                # nothing: the screen reported "Login" and the field was absent,
                # with no artifact saying what was actually composed. The tree
                # separates "a different screen variant rendered" from "nothing
                # rendered at all".
                await self._dump_tree("wait_for_username_input")
                raise
            if not found:
                await self._dump_tree("wait_for_username_input")
                raise RuntimeError("Username input not found")

        await self.run_test("wait_for_username_input", wait_for_username_input)

        # Enter username
        async def enter_username():
            self._log(f"Entering username: {username}")
            if not await self.helper.input_text("input_username", username):
                raise RuntimeError("Failed to enter username")

        await self.run_test("enter_username", enter_username)

        # Enter password
        async def enter_password():
            self._log(f"Entering password: {'*' * len(password)}")
            if not await self.helper.input_text("input_password", password):
                raise RuntimeError("Failed to enter password")

        await self.run_test("enter_password", enter_password)

        # Click login button
        async def click_login():
            self._log("Clicking login button...")
            if not await self.helper.click("btn_login_submit"):
                raise RuntimeError("Failed to click login button")

        await self.run_test("click_login_button", click_login)

        # Wait for next screen (Interact or Setup)
        async def wait_for_post_login():
            # THE HOME DEPENDS ON THE INSTALL, and this step asserted the agent's
            # on both. `homeScreen(hasAgent)` lands a run-without-AI install on
            # the NODE surface -- Contacts -- deliberately: "opening on a chat
            # with no brain behind it is the worse wrong guess" is the client's
            # own comment. Run 34296932220 is what taught us: the app navigated
            # to Contacts (btn_contacts_add_open, btn_contacts_back and
            # btn_contacts_refresh were drivable at the next step) while this
            # step reported "Still on Login screen after 30s" -- a message that
            # named a screen it had never checked for and sent two people
            # hunting a stall that was not happening (CIRISClient#48).
            agent_homes = ["Interact", "Setup", "Startup"]
            node_homes = ["Contacts", "Interact", "Setup", "Startup"]
            wanted = node_homes if run_without_ai else agent_homes
            self._log(f"Waiting for post-login screen (accepting {'/'.join(wanted)})...")
            start = datetime.now()
            seen = None
            while (datetime.now() - start).total_seconds() < 30:
                seen = await self.helper.get_screen()
                if seen in wanted:
                    self._log(f"Navigated to: {seen}")
                    return
                await asyncio.sleep(0.5)
            # SAY WHAT IS THERE, not what was expected to be.
            drivable = sorted(
                e.test_tag
                for e in await self.helper.get_elements()
                if (e.visible if e.visible is not None else (e.width > 0 and e.height > 0))
            )
            await self._dump_tree("wait_for_post_login")
            raise RuntimeError(
                f"30s after a successful login the screen is {seen!r}, not one of {wanted}; "
                f"on screen and drivable now: {drivable[:12]}"
            )

        await self.run_test("wait_for_post_login", wait_for_post_login)

        # Return overall success
        return all(r.success for r in self.results)

    async def test_stop_everything(self, api_port: int = 8080) -> bool:
        """Press the client's "Stop everything" and check from outside that the agent stopped. Ends the agent."""
        from tools.qa_runner.modules.web_ui.stop_everything import press_stop_everything

        print("\n Testing Stop everything (this ends the agent: last step of a leg)")
        if not self.helper:
            raise RuntimeError("Test runner not started")
        helper = self.helper
        api_base = f"http://127.0.0.1:{api_port}"

        async def press() -> None:
            result = await press_stop_everything(
                api_base,
                click=lambda tag: helper.click(tag),
                wait_for=lambda tag, timeout: helper.wait_for_element(tag, timeout=timeout),
                is_present=lambda tag: helper.is_element_present(tag),
            )
            print(f"   stop everything: {result.model_dump_json()}")
            if not result.stopped:
                raise RuntimeError(
                    f"the agent still answered health {result.health_after} "
                    f"{len(result.samples)} read(s) after the confirm; sheet outcome {result.sheet_outcome}"
                )

        outcome = await self.run_test("stop_everything_stops_the_agent", press)
        return bool(outcome.success)

    async def test_chat_flow(self, message: str = "Hello, can you hear me?") -> bool:
        """Test the chat interaction flow on the desktop app."""
        print("\n Testing Chat Flow")

        if not self.helper:
            raise RuntimeError("Test runner not started")

        # Wait for Interact screen
        async def wait_for_interact():
            self._log("Waiting for Interact screen...")
            if not await self.helper.wait_for_screen("Interact", timeout=30000):
                raise RuntimeError("Interact screen did not appear")

        await self.run_test("wait_for_interact_screen", wait_for_interact)

        # Wait for message input
        async def wait_for_input():
            self._log("Waiting for message input...")
            if not await self.helper.wait_for_element("input_message", timeout=10000):
                raise RuntimeError("Message input not found")

        await self.run_test("wait_for_message_input", wait_for_input)

        # Enter message
        async def enter_message():
            self._log(f"Entering message: {message}")
            if not await self.helper.input_text("input_message", message):
                raise RuntimeError("Failed to enter message")

        await self.run_test("enter_message", enter_message)

        # Baseline BEFORE sending: the TEXTS already on screen, not a count.
        #
        # A COUNT CANNOT ANSWER THE QUESTION. Sending adds the user's OWN message
        # bubble to the composed tree, so "the tree grew" becomes true the instant
        # the echo renders — before the agent has done anything. That is exactly
        # what shipped: a CI run passed `wait_for_response` in 1005ms against a
        # screen showing one message, the user's, still displaying its pending
        # indicator. The screenshot is the only reason anyone noticed.
        #
        # Texts, not elements, because the reply is CONTENT: something must appear
        # that we did not put there.
        def _texts(els) -> set:
            return {e.text.strip() for e in els if getattr(e, "text", None) and e.text.strip()}

        baseline_texts = _texts(await self.helper.get_elements())

        # PRE-SEND HISTORY BASELINE. Without one, "an agent row exists" is
        # satisfied by a row left over from an earlier interaction, so the
        # assertion could pass on a conversation this run never had. Captured
        # before the click, for the same reason the text baseline is.
        import httpx

        _args = _LAST_ARGS
        api_port = getattr(_args, "api_port", None) or 8080
        username = getattr(_args, "username", None) or "admin"
        password = getattr(_args, "password", None) or "qa_test_password_12345"
        api_base = f"http://127.0.0.1:{api_port}"
        if not getattr(_args, "username", None):
            self._log(f"WARNING: no --username given; falling back to '{username}'")
        self._log(f"Asserting reply via {api_base}/v1/agent/history as '{username}'")

        async def _history(client, headers):
            r = await client.get(f"{api_base}/v1/agent/history?limit=50", headers=headers)
            r.raise_for_status()
            return r.json()["data"]["messages"]

        _http = httpx.AsyncClient(timeout=30.0)
        _r = await _http.post(f"{api_base}/v1/auth/login", json={"username": username, "password": password})
        _r.raise_for_status()
        _headers = {"Authorization": f"Bearer {_r.json()['access_token']}"}
        try:
            baseline_ids = {m.get("id") for m in await _history(_http, _headers)}
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            self._log(f"pre-send history unavailable ({type(exc).__name__}); baseline empty")
            baseline_ids = set()
        self._log(f"History baseline: {len(baseline_ids)} existing message(s)")

        # Click send button
        async def click_send():
            self._log("Clicking send button...")
            if not await self.helper.click("btn_send"):
                raise RuntimeError("Failed to click send button")

        await self.run_test("click_send_button", click_send)

        async def wait_for_response():
            """The agent must actually answer — asserted through /v1/agent/history.

            WHY NOT THE SCREEN, AFTER THREE ATTEMPTS TO MAKE THE SCREEN WORK.

            `/tree` is keyed on testTag: `desktop_app_helper.get_elements()` reads
            `elem["testTag"]` for every entry, so the endpoint only reports TAGGED
            composables. The chat transcript is not tagged, so no message bubble —
            ours or the agent's — is visible to automation at all.

            That is not a theory. Run 33509242206 failed with

                Text on screen at failure: <nothing new at all — the echo did not
                render either>

            while the screenshot from that same instant shows both bubbles:

                You    Hello, can you hear me?                     12:45 PM
                CIRIS  Hello! Yes, I can hear you. How can I …     12:46 PM

            Every text-diffing version of this check was therefore measuring an
            empty set, and the two earlier "fixes" (a longer deadline, a narrower
            blocklist) were adjustments to a signal that was never there. The
            transcript being untagged is a real gap in the client's test surface
            and is filed upstream; it is not something this gate can wait out.

            So assert where the content actually is. `/v1/agent/history` returns
            ConversationMessage with `is_agent`, which is the fact under test —
            "the agent produced an answer to what the UI sent" — and it cannot be
            satisfied by chrome, by our own echo, or by a placeholder, because
            those are not agent-authored rows.

            The screenshot remains the human-facing evidence that it RENDERED;
            this is the machine-checkable evidence that it EXISTS.
            """
            sent = message.strip()

            try:
                last_seen: list = []

                async def _poll_for_reply() -> bool:
                    """One deadline's worth of polling. True if the agent answered."""
                    nonlocal last_seen
                    deadline = datetime.now() + timedelta(seconds=RESPONSE_DEADLINE_SECONDS)
                    while datetime.now() < deadline:
                        await asyncio.sleep(2.0)
                        try:
                            msgs = await _history(_http, _headers)
                        except (httpx.HTTPError, KeyError, ValueError) as exc:
                            self._log(f"history poll failed (retrying): {type(exc).__name__}: {exc}")
                            continue
                        last_seen = msgs
                        replies = [m for m in msgs if _is_new_agent_reply(m, baseline_ids, sent)]
                        if replies:
                            reply = replies[-1]["content"].strip()
                            elapsed = RESPONSE_DEADLINE_SECONDS - (deadline - datetime.now()).total_seconds()
                            self._log(f'Agent replied after {elapsed:.1f}s: "{reply[:100]}"')
                            return True
                    return False

                # ONE RETRY, FOR PROVIDER RATE LIMITING ONLY.
                #
                # Three platforms drive one OpenRouter key concurrently, and a Windows run
                # failed with exactly this and nothing else:
                #     [error] Rate limited by openai_compatible_primary. Retrying in 6.7s...
                #     [error] LLM call failed (InstructorRetryException)
                # The agent behaved correctly — it reported the provider failure instead of
                # inventing an answer — so failing the release gate there grades our
                # shipping decision on someone else's quota.
                #
                # It cannot mask a real fault: a silent agent produces no new rows and a
                # genuine DMA error carries no rate-limit text, so neither matches and both
                # still fail on the first deadline.
                if not await _poll_for_reply():
                    fresh_now = [m for m in last_seen if m.get("id") not in baseline_ids]
                    if any(
                        (
                            m.get("message_type") in ("error", "system")
                            and "rate limit" in (m.get("content") or "").lower()
                        )
                        or (_failure_notice_key(m.get("content") or "") or "").startswith("agent.error_llm_rate_limited")
                        for m in fresh_now
                    ):
                        self._log(
                            f"provider rate-limited within {RESPONSE_DEADLINE_SECONDS}s — "
                            "resending once; this is quota, not the agent"
                        )
                        # `.update()`, NOT `|=`. An augmented assignment BINDS the name in
                        # this scope, so `baseline_ids` — defined in the enclosing function
                        # — became a local read before assignment:
                        #     cannot access free variable 'baseline_ids' where it is not
                        #     associated with a value in enclosing scope
                        # which failed the Windows platform at runtime. `.update()` mutates
                        # the same set without rebinding anything.
                        baseline_ids.update(m.get("id") for m in last_seen if m.get("id"))
                        resent = await self.helper.input_text("input_message", message) and await self.helper.click(
                            "btn_send"
                        )
                        if resent and await _poll_for_reply():
                            return
                        if not resent:
                            self._log("resend failed — reporting the original result")
                else:
                    return

                fresh = [m for m in last_seen if m.get("id") not in baseline_ids]
                self._log(f"Conversation at failure: {len(last_seen)} message(s), {len(fresh)} new:")
                for m in fresh[-8:]:
                    notice = _failure_notice_key(m.get("content") or "")
                    flag = f"  <- the agent's TASK-FAILED notice {notice}, not an answer" if notice else ""
                    self._log(f"    | [{m.get('message_type', '?')}] {(m.get('content') or '')[:110]}{flag}")
                if not fresh:
                    self._log("    | <nothing new — the message never reached the agent>")
                errored = [m for m in fresh if m.get("message_type") in ("error", "system")]
                extra = (
                    f"\n        {len(errored)} error/system row(s) arrived INSTEAD of an answer —"
                    "\n        the agent was reached and failed, rather than staying silent."
                    if errored
                    else ""
                )
                raise RuntimeError(
                    f"No new agent reply within {RESPONSE_DEADLINE_SECONDS}s.{extra}\n"
                    "        The UI sent the message and /v1/agent/history shows no NEW\n"
                    "        message_type=='agent' row, so the agent did not answer.\n"
                    "        NOTE: this does NOT prove the reply rendered on screen — the\n"
                    "        transcript is absent from /tree (CIRISClient#27); the\n"
                    "        screenshot is the only client-side evidence.\n"
                    "        Check the LLM is configured and the agent log for DMA errors."
                )
            finally:
                await _http.aclose()

        await self.run_test("wait_for_response", wait_for_response)

        return all(r.success for r in self.results)

    # The message checkLlmConfig returns when state.llmApiKey is BLANK — the
    # signature of the stale-click-closure regression: the field visibly holds a
    # key, the automation clicked Test Connection, and the handler read a frozen
    # snapshot from before the key existed. If this text appears while we KNOW
    # we entered a key, the registered handler is stale, full stop.
    _BLANK_KEY_MESSAGE = "Enter an API key"

    async def _gate_verdict(self) -> str:
        """Whatever the app says about the AGENT/NODE gate, for the no-AI-screen error.

        THIS WAS A CALL WITH NO DEFINITION. Added in 2.9.42 on an error path that
        only runs when the AI screen is missing, so it never executed — until a
        client bump made an earlier step fail, and then the diagnostic built to
        explain the failure raised

            NameError: name '_gate_verdict' is not defined

        replacing the explanation with a stack trace at exactly the moment it was
        needed. An error path that never runs is not a diagnostic; it is a second
        failure waiting for the first.

        Best-effort by construction: a build exposing no gate surface must still
        get the surrounding message, so this says so rather than raising.
        """
        try:
            elements = await self.helper.get_elements()
        except Exception as exc:  # noqa: BLE001
            return f"          (could not read the UI tree: {type(exc).__name__})\n"

        prefixes = ("txt_gate", "txt_client_mode", "txt_node", "txt_agent_mode", "txt_mode")
        lines = [
            f"          {e.test_tag} = {e.text.strip()[:110]}"
            for e in elements
            if getattr(e, "text", None) and e.text.strip() and any(e.test_tag.startswith(pfx) for pfx in prefixes)
        ]
        if not lines:
            return (
                "          (the app exposed no gate/clientMode surface — either this "
                "build predates it,\n           or the screen never rendered)\n"
            )
        return "\n".join(sorted(lines)) + "\n"

    async def _llm_verdict_texts(self) -> dict:
        """testTag -> text for the AI step's verdict surfaces (txt_llm_*)."""
        assert self.helper is not None
        out = {}
        for e in await self.helper.get_elements():
            if e.test_tag.startswith("txt_llm_") and e.text:
                out[e.test_tag] = e.text
        return out

    async def _drive_llm_step_byok(
        self,
        provider: str,
        api_key: str,
        model: Optional[str],
        expect_key_rejected: bool = False,
        require_live_models: bool = False,
    ) -> None:
        """Drive the AI step's BYOK path: provider → key → Test Connection → model.

        Since 2.9.30 (#1062) the model field is adaptive. Once a valid key +
        Test Connection yields a live model list, the free-text
        ``input_llm_model_text`` is replaced by a dropdown (``input_llm_model``
        anchor + one ``menu_model_<sanitized-id>`` per model). The live list
        only appears AFTER btn_test_connection runs the shared checkLlmConfig
        probe, so we must click it (it is now testableClickable, the fix under
        test) before waiting for the dropdown. Falls back to the text field
        when no live list appears.
        """
        assert self.helper is not None

        def _model_tag(model_id: str) -> str:
            # Mirror SetupScreen.kt: menu_model_${id.replace("/","_").replace(":","_")}
            return model_id.replace("/", "_").replace(":", "_")

        async def _tags() -> set:
            return {e.test_tag for e in await self.helper.get_elements()}

        self._log(f"AI (BYOK): provider={provider} model={model or '(auto)'}")

        # 1. Provider.
        if not await self.helper.click("input_llm_provider"):
            raise RuntimeError("Failed to open LLM provider dropdown")
        if not await self.helper.wait_for_element(f"menu_provider_{provider}", timeout=4000):
            raise RuntimeError(f"menu_provider_{provider} not found in provider dropdown")
        await self.helper.click(f"menu_provider_{provider}")
        await asyncio.sleep(0.3)

        # 2. API key -- WAIT FOR THE FIELD, do not assume it. On a device that
        #    can run on-device inference the wizard defaults to it
        #    ("[AI] defaulting to on-device inference (device is capable)"), and
        #    choosing a BYOK provider recomposes the form; the key field appears
        #    a beat after the click. A fixed 0.3s let macOS type into a field
        #    that did not exist yet ("Element not found: input_api_key") while
        #    the screenshot showed the field rendered with "API key is required"
        #    (run #34181104589). Windows CI cannot run on-device inference, shows
        #    the BYOK form at once, and passed -- a platform-conditional race.
        if not await self.helper.wait_for_element("input_api_key", timeout=8000):
            raise RuntimeError(
                "input_api_key never composed after choosing the provider -- on a device that "
                "defaults to on-device inference the BYOK form is recomposed on provider choice; "
                "if it is still absent after 8s the provider click did not take"
            )
        if not await self.helper.input_text("input_api_key", api_key):
            raise RuntimeError("Failed to enter API key (input_api_key)")
        await asyncio.sleep(0.3)

        # 3. Test Connection — populates the live-model dropdown (the fix: this
        #    button is now testableClickable, so /click can fire it). Retry it a
        #    few times: on a freshly-wiped node the backend/node can still be
        #    warming when the first probe fires, so listModels throws and no
        #    dropdown appears. Each attempt re-runs the whole checkLlmConfig.
        model_tag = _model_tag(model) if model else ""
        for attempt in range(1, 6):
            if not await self.helper.click("btn_test_connection"):
                raise RuntimeError(
                    "Failed to click btn_test_connection — is the app built with the " "testableClickable fix? (#1062)"
                )
            self._log(f"AI (BYOK): Test Connection attempt {attempt}/5")
            await asyncio.sleep(3)  # let one checkLlmConfig produce its verdict rows

            verdicts = await self._llm_verdict_texts()
            blob = " | ".join(verdicts.values())
            if self._BLANK_KEY_MESSAGE in blob:
                # We ENTERED a key; the handler saw none. Do not retry — every
                # retry replays the same frozen closure and the old runner
                # "fell back to the text field" and PASSED, which is exactly how
                # this shipped. Fail loudly with the mechanism named.
                raise RuntimeError(
                    "STALE CLICK CLOSURE regression: Test Connection ran with an EMPTY api key while "
                    f"input_api_key holds one (verdict: {blob!r}). The automation registry is serving a "
                    "handler captured before the key was typed — see "
                    "TestAutomation.desktop.kt testableClickable/rememberUpdatedState."
                )
            if expect_key_rejected:
                # Synthetic-key CI mode: the PASS is the provider refusing the
                # credential — proof the key REACHED the wire. No dropdown will
                # ever appear, so return on the auth-class verdict.
                lowered = blob.lower()
                if any(w in lowered for w in ("rejected", "auth", "invalid", "key", "credit", "unauthorized")):
                    self._log(f"AI (BYOK): synthetic key correctly refused by the provider ({blob!r})")
                    return
                self._log(f"AI (BYOK): no auth verdict yet (attempt {attempt}): {blob!r}")

            # One checkLlmConfig cycle (validate + listModels) is a few seconds;
            # give it up to 18s to surface the dropdown before retrying.
            inner_deadline = time.time() + 18
            while time.time() < inner_deadline:
                tags = await _tags()
                if "input_llm_model" in tags:
                    await self.helper.click("input_llm_model")
                    # POLL, don't sleep-and-read-once. A fixed 0.6s read the tree
                    # before macOS had registered the 425 menu items and reported
                    # "0 offered" -- three nightlies running, always macOS, while the
                    # client's own log said "Listed 425 models from live". The list
                    # is there; the tree just had not caught up yet.
                    menu: list = []
                    # Wait for the REQUESTED model, not just any item: run
                    # 40503540610 read "0 offered" at 8s while the failure dump,
                    # moments later, listed the whole menu. With no pin, any item
                    # will do.
                    want = f"menu_model_{model_tag}" if model_tag else None
                    _deadline = time.time() + 25.0
                    while time.time() < _deadline:
                        menu = sorted(t for t in await _tags() if t.startswith("menu_model_"))
                        if (want in menu) if want else bool(menu):
                            break
                        await asyncio.sleep(0.25)
                    if model_tag and f"menu_model_{model_tag}" in menu:
                        await self.helper.click(f"menu_model_{model_tag}")
                        self._log(f"AI (BYOK): selected requested model {model!r} from live dropdown")
                    elif model_tag:
                        # ASKED FOR A MODEL AND IT IS NOT THERE. Silently taking
                        # another one means the run reports on a model nobody chose.
                        raise RuntimeError(
                            f"requested model {model!r} is not in the live dropdown "
                            f"({len(menu)} offered). Refusing to substitute: a gate that "
                            f"quietly tests a different model than the one pinned is "
                            f"reporting on something nobody selected."
                        )
                    elif menu:
                        # LAST RESORT, AND IT IS A REAL RISK. The list is sorted, so
                        # this takes whatever is alphabetically first — on OpenRouter
                        # that is `aion-labs/aion-2.0`, which MANDATES reasoning and
                        # answers HTTP 400 to every call CIRIS makes. A whole gate run
                        # failed that way, reporting "no reply rendered" for a model it
                        # had picked for itself.
                        #
                        # Kept for suites with no pinned model, but it now says loudly
                        # that the choice was arbitrary.
                        await self.helper.click(menu[0])
                        self._log(
                            f"AI (BYOK): no --llm-model pinned; taking {menu[0]}, the FIRST of "
                            f"{len(menu)} models in alphabetical order. This is arbitrary — if the "
                            f"run fails with provider 4xx, pin a known-good model instead."
                        )
                    else:
                        self._log("AI (BYOK): model dropdown present but empty; provider default stands")
                    return
                await asyncio.sleep(1)
            # No dropdown this cycle. Let the node warm before the next attempt.
            self._log(f"AI (BYOK): no live list on attempt {attempt}; node may be warming, retrying")
            await asyncio.sleep(4)

        if expect_key_rejected:
            raise RuntimeError(
                "expected the provider to REJECT the synthetic key, but no auth-class verdict ever "
                "rendered — either the request never reached the provider or the verdict surfaces "
                "(txt_llm_*) are missing from this build."
            )
        if require_live_models:
            # A REAL key was supplied, so the live dropdown is the contract.
            # The permissive text-fallback below is what let the stale-closure
            # regression pass CI-shaped runs silently: no dropdown, type the
            # model by hand, setup "succeeds". With a working key that fallback
            # is indistinguishable from the bug, so in strict mode it is one.
            verdicts = await self._llm_verdict_texts()
            raise RuntimeError(
                "live model dropdown never appeared with a REAL key after 5 Test Connection "
                f"attempts (verdicts: {verdicts!r}) — the BYOK path is broken; refusing the "
                "text-field fallback because it would report this as a pass."
            )

        # 4. Still no live list after retries → text fallback so setup can finish.
        tags = await _tags()
        if "input_llm_model_text" in tags and model:
            await self.helper.input_text("input_llm_model_text", model)
            self._log(f"AI (BYOK): typed model {model!r} into text field (no live list appeared)")
        else:
            self._log("AI (BYOK): no live model list appeared after retries; leaving provider/text default")

    async def _logout(self) -> None:
        """Log out, by whichever route this install actually offers.

        THE ROUTE DEPENDS ON THE INSTALL. Every route ends on Screen.Settings ->
        `btn_logout` (SettingsScreen.kt) except the agent home's governance menu:

        * the Account surface (`account`), present in BOTH modes by construction
          (CIRISClient#51; the client's `narrowingIsPurelySubtractive` rule forbids
          a surface that appears only when narrowed), so it is tried first:
            - circles shell (0.5.224+, CIRISAgent#1181): `btn_my_things` ->
              `nav_instrument_devices_keys` -> `nav_epistemic_account`;
            - old rail (0.5.216 - 0.5.223): the `nav_epistemic_account` row.
        * `btn_governance_menu` -> `menu_logout`: the old top bar, on the AGENT
          home only. A run-without-AI install lands on the node home (Contacts).
        * the agent Settings surface (`agent-settings`):
            - circles shell: `btn_my_things` -> `nav_instrument_this_node` ->
              `nav_epistemic_agent_settings` (every build's, per CirclesNav.kt);
            - old rail: pre-0.5.216, and only where `hasAgent` keeps the Agent group.

        Ordered so the newest route wins and the old ones remain drivable, because
        this harness pins a client that moves under it several times a day. The
        hops are shell_nav's (via helper.reach_surface), which picks the shell from
        what is on screen; on the old rail each row is REVEALED, not merely waited
        for (CIRISClient#39).
        """
        misses: List[str] = []

        async def _surface_to_logout(surface: str, what: str) -> bool:
            err = await self.helper.reach_surface(surface)
            if err:
                misses.append(f"{what}: {err}")
                return False
            self._log(f"logout via {what} -> btn_logout")
            # SCROLL IT ON SCREEN. Settings is a long surface and logout sits at the
            # bottom of it: on iOS (run 34306647597) the account route was taken
            # correctly and then `btn_logout` was "composed but off screen", which
            # from 0.5.206 is a refusal, not a coordinate gamble. Same rule as every
            # other tag we drive -- presence is not drivability.
            if not await self.helper.scroll_into_view("btn_logout"):
                if not await self.helper.wait_for_element("btn_logout", timeout=10000):
                    await self._dump_tree("reset:btn_logout")
                    raise RuntimeError(
                        f"btn_logout is not reachable on the surface behind {what} "
                        "(not on screen after scrolling it into view)"
                    )
            if not await self.helper.click("btn_logout"):
                raise RuntimeError("Failed to click btn_logout")
            await asyncio.sleep(1.5)
            return True

        # THE SHELL SETTLES AFTER SIGN-IN. Right after setup the app is still
        # composing: the first tree can hold no circles chrome (so shell detection
        # reads the old rail), and This node can list only the node-build rows
        # until the app sees its agent. Linux, run 43754658996: every route missed
        # once at 20:36:00 and the run failed. Try every route, and if all miss,
        # wait and try them all again until LOGOUT_SETTLE_S has passed; only a
        # route that never appears fails, with the last pass's misses.
        deadline = time.time() + LOGOUT_SETTLE_S
        attempt = 0
        while True:
            attempt += 1
            misses.clear()

            # 1. The account surface (both modes, both shells).
            if await _surface_to_logout("account", "the Account surface"):
                return

            # 2. The agent home's top bar (old rail only).
            if await self.helper.is_element_visible("btn_governance_menu"):
                self._log("logout via the governance menu: btn_governance_menu -> menu_logout")
                if not await self.helper.click("btn_governance_menu"):
                    raise RuntimeError("Failed to open the governance menu")
                if not await self.helper.wait_for_element("menu_logout", timeout=8000):
                    await self._dump_tree("reset:menu_logout")
                    raise RuntimeError("menu_logout not under btn_governance_menu — the item moved categories")
                if not await self.helper.click("menu_logout"):
                    raise RuntimeError("Failed to click menu_logout")
                await asyncio.sleep(1.5)
                return
            misses.append("btn_governance_menu: not on screen")

            # 3. Settings (circles: under This node; old rail: pre-0.5.216 Agent group).
            if await _surface_to_logout("agent-settings", "the Settings surface"):
                return

            if time.time() >= deadline:
                break
            self._log(f"no logout route yet (pass {attempt}); waiting for the shell to settle")
            await asyncio.sleep(LOGOUT_RETRY_S)

        await self._dump_tree("reset:logout")
        tags = [e.test_tag for e in await self.helper.get_elements()]
        groups = [t for t in tags if t.startswith("nav_group_")]
        raise RuntimeError(
            f"no logout route on this install after {attempt} passes over {LOGOUT_SETTLE_S:.0f}s. "
            "Looked for, circles shell (0.5.224+): "
            f"{' -> '.join(CIRCLES_ROUTES['account'])} and "
            f"{' -> '.join(CIRCLES_ROUTES['agent-settings'])}; old rail: nav_epistemic_account "
            "(0.5.216+), btn_governance_menu (the agent home's top bar), nav_epistemic_agent_settings. "
            f"Shell detected: {detect_shell(tags).value}. Circles-shell elements in the tree: "
            f"{circles_elements(tags) or 'none'}. Sidebar groups on screen: {groups or 'none'}. "
            f"Misses: {'; '.join(misses)}. On a run-without-AI install that means the owner "
            "cannot sign out at all (CIRISClient#51)."
        )

    async def test_reset_device_flow(self) -> bool:
        """Log out and factory-reset the device through the CLIENT's own UI.

        The second half of the run-without-AI gate (CIRISAgent#1149): after the
        no-AI pass has reached Interact against a node-only backend, the app is
        put back to first-run so the ordinary with-AI pass can follow in the
        same job, on the same home.

        It has to go through the client rather than deleting files, because the
        client's factory reset is what removes the `.env` -- and that file is
        where `CIRIS_RUN_WITHOUT_AI=true` lives. Skip it and every later boot
        keeps handing the process to the node, so the with-AI pass would have no
        :8080 to talk to. Driving the real button is also the only way this test
        notices if that reset ever stops clearing the flag.

        Path: btn_menu -> menu_logout -> (Login) btn_login_reset_device ->
        btn_reset_device_confirm.
        """

        async def logout():
            await self._logout()

        await self.run_test("logout", logout)

        async def reset_device():
            # The reset link lives in the Login footer and is always on there
            # (2.9.3, #794 Bug C), so reaching Login is the precondition.
            self._log("Resetting the device from the Login footer")
            if not await self.helper.wait_for_element("btn_login_reset_device", timeout=20000):
                await self._dump_tree("reset:btn_login_reset_device")
                raise RuntimeError(
                    "btn_login_reset_device not found — logout did not land on Login, "
                    "so there is no reset affordance to drive"
                )
            if not await self.helper.click("btn_login_reset_device"):
                raise RuntimeError("Failed to click btn_login_reset_device")
            if not await self.helper.wait_for_element("btn_reset_device_confirm", timeout=8000):
                await self._dump_tree("reset:confirm")
                raise RuntimeError("The reset confirmation dialog did not appear")
            if not await self.helper.click("btn_reset_device_confirm"):
                raise RuntimeError("Failed to confirm the device reset")
            # factoryReset() wipes user state, clears the signing key and DELETES
            # the .env (which is what clears CIRIS_RUN_WITHOUT_AI), then asks the
            # app to restart into the wizard. Give it room to do all of that.
            await asyncio.sleep(1.0)  # the outcome is asserted in reset_took_effect

        await self.run_test("reset_device", reset_device)

        async def reset_took_effect():
            # A click that was acknowledged is not a reset that happened: the next
            # step (`desktop-setup --launch`) rewrites the same .env itself, so a
            # reset that silently stopped clearing the flag would still read green.
            # 1. The app restarted into first run: the Login CHOOSER (signup
            #    affordance), not the credential form of a configured install.
            # THE APP MAY RESTART UNDER US. On Android/iOS factoryReset() relaunches
            # the process, and the automation server with it: the first poll after
            # the confirm click dies with "Server disconnected" (run 34272658734).
            # That is the reset HAPPENING, not failing -- reconnect and keep polling
            # until the deadline; only a first-run screen that never appears fails.
            # iOS CANNOT RELAUNCH ITSELF. Android has AppRestarter and desktop
            # respawns; on iOS an app that ends is simply gone, which is the same
            # platform fact that made `os._exit` unusable in the hand-off
            # (CIRISAgent#1149). So after factoryReset the simulator app wipes and
            # sits blank -- run 34310581543 dumped `screen='Startup' elements=0` --
            # and waiting for a self-restart asserts something the platform does not
            # do. Relaunch it the way a user would tap the icon again, then assert
            # first run: that is what the reset promised.
            platform = getattr(_LAST_ARGS, "platform", "desktop") or "desktop"
            if platform == "ios":
                udid = getattr(_LAST_ARGS, "ios_udid", None) or _ios_pick_simulator(None)
                bundle_id = getattr(_LAST_ARGS, "ios_bundle_id", None) or "ai.ciris.mobile"
                if udid:
                    self._log(f"iOS cannot restart itself — relaunching {bundle_id} to see what the reset left")
                    _simctl(["terminate", udid, bundle_id], timeout=60)
                    await asyncio.sleep(1.0)
                    env = dict(os.environ)
                    env["SIMCTL_CHILD_CIRIS_TEST_MODE"] = "true"
                    _forward_run_kind_ios(env)
                    subprocess.run(
                        ["xcrun", "simctl", "launch", udid, bundle_id],
                        capture_output=True,
                        text=True,
                        timeout=120,
                        env=env,
                    )
                    await asyncio.sleep(3.0)
                    await self.helper.reconnect()
                else:
                    self._log("iOS: no booted simulator udid to relaunch with — asserting on the app as it stands")

            deadline = time.time() + 45
            first_run = False
            while time.time() < deadline:
                try:
                    screen = await self.helper.get_screen() or ""
                    if screen == "Login" and await self.helper.is_element_visible("btn_local_login"):
                        first_run = True
                        break
                    if screen == "Setup":
                        first_run = True
                        break
                except Exception as exc:  # noqa: BLE001 -- the server went away with the old process
                    self._log(
                        f"automation server not answering ({type(exc).__name__}) — the app is restarting; reconnecting"
                    )
                    await asyncio.sleep(1.0)
                    await self.helper.reconnect()
                    continue
                await asyncio.sleep(0.5)
            if not first_run:
                await self._dump_tree("reset:first_run")
                raise RuntimeError("the app did not restart into first run within 30s of confirming the reset")
            self._log("the app restarted into first run")
            # 2. The recorded choice is gone. DESKTOP ONLY: on a device the home is
            #    on the device and the runner cannot read it; say so rather than
            #    imply either answer.
            platform = getattr(_LAST_ARGS, "platform", "desktop") or "desktop"
            if platform != "desktop":
                self._log(
                    f"NOT ASSERTED on {platform}: the .env lives on the device; the desktop legs assert its removal"
                )
                return
            # 3. The client's own wipe finished. A partial wipe is a home no real
            #    first run produces: Windows (run 43754658996) removed 7 entries
            #    while the node held the rest open, logged `wipeLocalData -> false`,
            #    and the next boot re-keyed the node (pubkey_swap). The .env check
            #    below passed anyway, because the .env was one of the 7.
            outcome = _client_wipe_outcome(_newest_client_log_text())
            if outcome is None:
                self._log(
                    "NOT OBSERVED: no `wipeLocalData ->` line in the client log, so the wipe's outcome is unknown"
                )
            else:
                wiped, lines = outcome
                if not wiped:
                    raise RuntimeError(
                        "the client's factory reset did not finish wiping the home "
                        f"({'; '.join(lines) or 'wipeLocalData -> false'})"
                    )
                self._log(f"the client wiped the home ({'; '.join(lines)})")
            env_path = Path(os.environ.get("CIRIS_HOME") or (Path.home() / "ciris")) / ".env"
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    body = env_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    self._log(f"{env_path} is gone — the recorded choice went with it")
                    return
                if "CIRIS_RUN_WITHOUT_AI=" not in body and "CIRIS_CONFIGURED=" not in body:
                    self._log(f"{env_path} no longer records a configured install")
                    return
                await asyncio.sleep(0.5)
            raise RuntimeError(
                f"{env_path} still records the install 20s after the reset was confirmed (factory reset stopped clearing it)"
            )

        await self.run_test("reset_took_effect", reset_took_effect)

        async def stop_restarted_app():
            # CLOSE THE GAP. The reset restarts the app into first run, and while
            # nothing answers :4243 the restarted app launches a ciris-server of
            # its own. macOS, run 43754658996: the workflow freed the ports at
            # 20:39:09, the app started a node at 20:39:16 (it minted keys and
            # reached the canonical), and the with-AI bring-up killed it five
            # seconds later. The canonical then held that dead process's route for
            # the node key (CIRISEdge#1004). Stop the app, then the nodes it
            # spawns (bring-up's order), so nothing can start between this step
            # and the next `--launch`, which relaunches the app itself.
            if (getattr(_LAST_ARGS, "platform", "desktop") or "desktop") != "desktop":
                self._log("not desktop: the device app is relaunched by the next bring-up")
                return
            from tools.qa_runner.platform_procs import desktop_process_pattern, kill_processes_matching

            killed = kill_processes_matching(desktop_process_pattern())
            for pat in ("ciris_server", "ciris-server"):
                killed += kill_processes_matching(pat)
            self._log(f"stopped the restarted app and its nodes ({killed} process(es)) until the next bring-up")

        await self.run_test("stop_restarted_app", stop_restarted_app)
        return all(r.success for r in self.results)

    async def test_setup_wizard_flow(
        self,
        username: str = "admin",
        password: str = "qa_test_password_12345",
        fed_label: Optional[str] = None,
        announce: bool = True,
        trace_opt_in: bool = True,
        age_band: str = "adult",
        llm_provider: Optional[str] = None,
        llm_api_key: Optional[str] = None,
        llm_model: Optional[str] = None,
        llm_key_expect_rejected: bool = False,
        llm_require_live_models: bool = False,
        run_without_ai: bool = False,
    ) -> bool:
        """Drive the first-run setup wizard via the test server.

        2.9.14 first-run order (SetupState.nextSetupStep):

            YOU → JOIN_FEDERATION → [AI] → COMPLETE

        Three screens, one question each. The AI screen appears only on AGENT
        builds (CIRISBuild.HAS_AGENT); the node client goes straight to COMPLETE
        after the consent screen.

        Screen 1 (YOU) carries what used to be four screens — the fed-ID name
        (`input_fedid_label`), the local account (`input_username` /
        `input_password` / `input_password_confirm`) and the age band
        (`age_band_*`). Screen 2 (JOIN_FEDERATION) carries the consent toggles,
        which are now REACHABLE on every path (through 2.9.13 the trace checkbox
        lived on a step nothing routed to):
          - `toggle_announce_ownership` — announce, ON by default
          - `trace_consent_yes` / `trace_consent_no` — send traces
                                          (consent:replication:v1); REQUIRED, no default
          - `toggle_trace_analyze`      — be scored (CC#46 analyze)
          - `toggle_share_location`     — rough location (pre-0.6 clients only; removed in 0.6, CIRISAgent#1411)

        Requires the desktop app to be sitting on the Setup wizard (backend
        in first-run mode). Use `desktop-setup --launch` to bring that up.
        """
        print("\n Testing Setup Wizard Flow (first-run, 3 screens)")

        if not self.helper:
            raise RuntimeError("Test runner not started")

        if fed_label is None:
            fed_label = f"qa-node-{int(time.time())}"

        # ── Step 0: land on the Setup wizard ──────────────────────────
        async def wait_for_setup():
            """First run now starts at LOGIN, not at the wizard (#1055).

            The Login screen used to be auto-skipped on first run because
            `googleSignInCallback == null` was read as "no OAuth configured" --
            untrue once the browser-handoff flow landed. With that fixed, a fresh
            install lands on a provider chooser:

                screen = Login
                  btn_google_signin  btn_local_login  btn_login_reset_device
                  btn_privacy_policy btn_server_status language_selector

            and the wizard only appears after a sign-in method is chosen.

            This is also the answer to the Windows/Linux divergence I chased
            earlier today: Windows was already showing this chooser while Linux
            went straight to the form. They agree now -- and the behaviour they
            agree on is the Windows one, so the harness needs it on every
            platform rather than as a Windows special case.
            """
            self._log("Waiting for Setup wizard...")

            # POLL TO A DEADLINE rather than waiting for one screen then peeking
            # at another. The first version of this waited 8s for Setup and then
            # checked for Login — so a boot that was still on 'Startup' matched
            # neither and failed instantly, where the original 30s wait had
            # simply outlasted it. That is a timing regression I introduced
            # while adding the chooser handling, and it only showed on a cold
            # Windows runner.
            #
            # 'Startup' is a transient splash: keep waiting. 'Login' is terminal
            # and actionable: click through. 'Setup' is the goal.
            deadline = time.time() + 45
            screen = ""
            clicked_local = False
            setup_named_but_empty = False
            while time.time() < deadline:
                screen = await self.helper.get_screen() or ""
                if screen == "Setup":
                    # POSITIVE OBSERVATION, not the name alone (CIRISClient#149):
                    # the client's /screen can report the navigation TARGET while
                    # Startup is still what's rendered, with an empty tree. A
                    # green here then fails the first wizard step with a
                    # misleading "element not found".
                    if setup_is_rendered(screen, await self.helper.get_elements()):
                        return
                    setup_named_but_empty = True
                if screen == "Login" and not clicked_local:
                    if await self.helper.is_element_present("btn_local_login"):
                        self._log("first run starts at the Login chooser — selecting local signup")
                        await self.helper.click("btn_local_login")
                        clicked_local = True
                    elif await self.helper.is_element_present("input_username"):
                        # Already configured: this is a login screen, not first
                        # run. Caller's problem, but say which it was.
                        break
                await asyncio.sleep(0.5)

            await self._dump_tree("wait_for_setup_wizard")
            if setup_named_but_empty:
                raise RuntimeError(
                    "Setup wizard never rendered within 45s: the client reported screen 'Setup' "
                    "but nothing was composed (empty element tree) -- the app is still on "
                    "Startup. See the client's kmp_app.log for its setup-status checks "
                    "(CIRISClient#149: a refused :4243/v1/setup/status is not retried)."
                )
            raise RuntimeError(f"Setup wizard did not appear within 45s (last screen '{screen}')")

        await self.run_test("wait_for_setup_wizard", wait_for_setup)

        # ── Screen 1: YOU (fed-ID name + account + age band) ──────────
        async def you_step():
            """Drive YOU in its current order: Age -> Account -> Federation identity.

            AGE LEADS AND IS REQUIRED (#1055). SetupFormState.canAdvance now gates
            YOU on `ageRange.selectedBandToken != null`, because the band seeds the
            fed-ID and the minor-stewardship gate -- nothing below it can be judged
            until it is answered.

            This step used to fill the fed-ID label first and click the age band
            LAST, behind `if is_element_visible(...)`, so a band that had not
            rendered yet was silently skipped. That is now unadvanceable, and the
            old shape would have reported a PASS anyway: clicking btn_next
            "succeeds" as a click even when the wizard refuses to move, and the
            failure only surfaced one step later as a confusing "the consent screen
            has no toggles". Order fixed, and the skip made loud.
            """
            self._log(
                f"YOU: without_ai={run_without_ai}, band={age_band}, username={username}, " f"fed-ID label={fed_label}"
            )

            # -1. WHICH CIRIS ID — the wizard's first question since ciris-client
            # 0.5.229 (CIRISClient 5023deb8, FSD/ADD_DEVICE.md §1.1): a new CIRIS
            # ID, or this device added to an existing one. Neither is preselected
            # and Next stays disabled until it is answered, so a driver that does
            # not answer it stalls on "Choose first" with every field below
            # unreachable. That was all five legs of run 39704117504: "setup wizard
            # did not complete" with nothing else to go on. This harness always
            # makes a NEW identity. Older clients (< 0.5.229) have no such step.
            if await self.helper.wait_for_optional_element("btn_setup_new_identity", timeout=8000):
                self._log("identity path: btn_setup_new_identity (a new CIRIS ID)")
                if not await self.helper.click("btn_setup_new_identity"):
                    raise RuntimeError("Failed to click btn_setup_new_identity on the wizard's first question")
                await asyncio.sleep(0.3)
                chosen = await self.helper.get_element("setup_identity_path")
                if chosen is not None and chosen.text is not None and chosen.text != "NEW":
                    await self._dump_tree("you_step:identity_path")
                    raise RuntimeError(f"the identity-path choice reads {chosen.text!r} after choosing a new CIRIS ID")
            else:
                self._log("identity path: no first question on this client (< 0.5.229); new-ID path is implicit")

            # 0. THE AI QUESTION — FIRST, because that is where the screen puts it.
            # Client 0.5.203 renders AiPreferenceSection ABOVE age/account/fed-ID
            # (0.5.202 had no such section), and it is answered first here for two
            # reasons: it is the order a person meets the screen in, and choosing
            # "without an AI assistant" recomposes YOU — answering it after filling
            # the fields below would risk driving a screen that is about to change
            # under the automation.
            #
            # It is not a step of its own. It sets
            # SetupState.hasAiStep = hasAgent && !runWithoutAi, so this answer
            # decides whether the AI SCREEN exists two steps later; a wrong answer
            # surfaces there, not here. Both options are clicked explicitly rather
            # than trusting the `runWithoutAi = false` default, so the run states
            # its intent either way.
            ai_tag = "opt_run_without_ai" if run_without_ai else "opt_run_with_ai"
            if await self.helper.wait_for_optional_element(ai_tag, timeout=8000):
                self._log(f"AI preference: {ai_tag}")
                if not await self.helper.click(ai_tag):
                    raise RuntimeError(f"Failed to click {ai_tag} on YOU")
                await asyncio.sleep(0.3)
            elif run_without_ai:
                # Fatal only in the without-AI direction: with-AI is the default, so
                # an older client that lacks the control still does the right thing,
                # while without-AI silently becoming with-AI would make the whole run
                # test nothing (CIRISAgent#1149).
                await self._dump_tree("you_step:ai_preference")
                raise RuntimeError(
                    "opt_run_without_ai not found on YOU. This client predates the "
                    "run-without-AI choice (needs ciris-client >= 0.5.203); without it "
                    "the wizard would configure an LLM and the run would prove nothing."
                )

            # 1. AGE — required, and never silently skipped.
            band_tag = f"age_band_{age_band}"
            # The AI question sits ABOVE age/account/fed-ID from 0.5.203, so on a
            # short window the bands fall below the fold — and from 0.5.206 an
            # off-screen element is refused rather than clicked by coordinate.
            # Scroll first; the wait below still produces the real failure if the
            # band genuinely is not there.
            if not await self.helper.is_element_present(band_tag):
                await self.helper.scroll_into_view(band_tag)
            if not await self.helper.wait_for_element(band_tag, timeout=10000):
                await self._dump_tree("you_step:age")
                raise RuntimeError(f"{band_tag} not found — YOU cannot advance without an age band")
            await self.helper.click(band_tag)
            await asyncio.sleep(0.2)

            # 2. ACCOUNT — local username/password render only for non-OAuth
            # signup (showLocalUserFields()), so probe rather than assume.
            if await self.helper.is_element_present("input_username"):
                await self.helper.input_text("input_username", username)
                await self.helper.input_text("input_password", password)
                await self.helper.input_text("input_password_confirm", password)
            else:
                self._log("no local account fields (OAuth signup) — skipping credentials")

            # 3. FEDERATION IDENTITY — the label now AUTO-DERIVES from the
            # username / OAuth id and is only overridden when the user edits it.
            # Setting it explicitly keeps runs identifiable and still exercises
            # the manual-edit path (labelManuallyEdited).
            if await self.helper.is_element_present("input_fedid_label"):
                await self.helper.input_text("input_fedid_label", fed_label)

            await asyncio.sleep(0.3)
            if not await self._click_next():
                raise RuntimeError("Failed to click btn_next on screen 1 (YOU)")

            # VERIFY IT ACTUALLY ADVANCED. A click that lands but does not move
            # the wizard is the exact shape that made this pass while leaving the
            # run broken -- the same lesson as the .env assertion that passed
            # while asserting nothing. If YOU is unsatisfied, say so here, where
            # the cause is, instead of two steps downstream.
            #
            # POLL, don't one-shot: on the Windows CI runner the transition
            # takes ~1s, and a fixed 0.5s sleep flagged a wizard that advanced
            # 300ms after the check (join_federation then passed immediately).
            # 30s, not 10. Leaving YOU mints the node identity, and on the mobile
            # embeds that takes ~10-12s (Android 9.2s; iOS advanced just AFTER a 10s
            # budget and join_federation then passed 0.8s later -- run 33782490319).
            # A wizard that takes twelve seconds is not a wizard that refused; only
            # the refusal is the finding, and it still surfaces, 20s later.
            # ADVANCE IS A POSITIVE SIGNAL, NOT AN ABSENCE. This loop used to wait for
            # the age band to DISAPPEAR. On iOS, testableClickable registers elements
            # and never unregisters them (no DisposableEffect -- CIRISClient#33), so
            # the registry kept every YOU-step tag alive after the wizard moved on:
            # "still on the YOU step 30s after btn_next" while join_federation found
            # its toggle 0.8s later, run after run. Absence in a registry that never
            # forgets is not evidence. The next step's own control appearing is --
            # on every platform -- and a real refusal (required field unsatisfied)
            # still produces no such control, so the failure is still caught.
            deadline = asyncio.get_event_loop().time() + 30.0
            while await self.helper.is_element_present(band_tag):
                if await self.helper.is_element_present("toggle_announce_ownership"):
                    break  # JOIN FEDERATION is on screen: YOU advanced
                if asyncio.get_event_loop().time() > deadline:
                    await self._dump_tree("you_step:did-not-advance")
                    raise RuntimeError(
                        "still on the YOU step 30s after btn_next — a required field is "
                        "unsatisfied (age band, account, or fed-ID label)"
                    )
                await asyncio.sleep(0.5)

        await self.run_test("you_step", you_step)

        # ── Screen 2: JOIN_FEDERATION (consent) ───────────────────────
        # The regression this guards: through 2.9.13 NO path reached a trace
        # consent control, so no production node could ever ship a trace.
        async def consent_step():
            self._log("JOIN_FEDERATION: waiting for toggle_announce_ownership")
            if not await self.helper.wait_for_element("toggle_announce_ownership", timeout=15000):
                raise RuntimeError("toggle_announce_ownership not found on the consent screen")
            # WAIT FOR IT — the two toggles do not arrive together. Announce is
            # local state and paints immediately; the trace grant is rendered
            # from `GET /v1/setup/consent-disclosure`, so on a loaded runner it
            # lands seconds later. A one-shot is_element_visible here read that
            # gap as the 2.9.13 sealed-consent regression and failed a build
            # whose consent screen was fine (same race as you_step, one screen
            # further on). A genuine regression still fails, 15s later.
            # SEND TRACES IS A QUESTION, NOT A SWITCH (ciris-client 0.5.223+):
            # Yes / No, nothing pre-selected, and btn_next stays disabled until
            # one is chosen — the age band's shape. So the driver ANSWERS it
            # rather than toggling a default off. The reachability guard keeps
            # its meaning: no `trace_consent_yes` on screen 2 is the 2.9.13
            # sealed-consent regression (the disclosure carried no
            # `replication` grant).
            if not await self.helper.wait_for_element("trace_consent_yes", timeout=15000):
                await self._dump_tree("join_federation:no-trace-question")
                raise RuntimeError(
                    "trace_consent_yes is not reachable on the consent screen 15s after "
                    "the announce toggle — this is the 2.9.13 sealed-consent regression "
                    "(the disclosure carried no `replication` grant)"
                )
            if not announce:
                await self.helper.click("toggle_announce_ownership")
            if not await self.helper.click("trace_consent_yes" if trace_opt_in else "trace_consent_no"):
                raise RuntimeError("failed to answer the send-traces question on screen 2")
            await asyncio.sleep(0.3)
            if not await self._click_next():
                raise RuntimeError("Failed to click btn_next on screen 2 (JOIN_FEDERATION)")
            await asyncio.sleep(0.5)

        await self.run_test("join_federation", consent_step)

        # ── PRIVACY (ciris-client 0.6: card CSD-148, between JOIN and AI) ─────
        # Driven by the client's CSD/5 export, never by a tag of our own. The step
        # reads GET /v1/setup/options on open and writes them once on Next; nothing
        # has to be chosen and the node's defaults stand, so the script waits for
        # the options to be read and goes on. REQUIRED when the export has the card:
        # a 0.6 wizard that skips its privacy step has not asked the question.
        # With no export (a pre-0.6 client) there is no such step, and it says so.
        privacy = self._privacy_card()
        if privacy is None:
            self._log("PRIVACY: no CSD/5 export with card CSD-148 (pre-0.6 client); the wizard has no privacy step")
        else:

            async def privacy_step():
                # The options block is the card's state root that can be `populated`; its name is the card's.
                roots = [r for r, b in privacy.card(PRIVACY_CARD).state_roots.items() if "populated" in b.states]
                if len(roots) != 1:
                    raise RuntimeError(f"{PRIVACY_CARD} gives {len(roots)} state roots with a populated state, not one")
                root = roots[0]
                deadline = time.monotonic() + 30
                value: Optional[str] = None
                while time.monotonic() < deadline:
                    element = await self.helper.get_element(root)
                    value = element.text if element is not None else None
                    if element is not None and privacy.state_holds(PRIVACY_CARD, root, "populated", True, value):
                        break
                    if element is not None and privacy.state_root(PRIVACY_CARD, root).compare_value and value == "error":
                        await self._dump_tree("privacy:options-error")
                        raise RuntimeError("the privacy step could not read GET /v1/setup/options (state error)")
                    await asyncio.sleep(0.5)
                else:
                    await self._dump_tree("privacy:no-options")
                    raise RuntimeError(f"{root} did not reach populated in 30s (last value {value!r})")
                self._log(f"PRIVACY: options read ({root}={value!r}); leaving the node's defaults")
                if not await self._click_next():
                    raise RuntimeError("Failed to click btn_next on the PRIVACY step")
                await asyncio.sleep(0.5)

            await self.run_test("privacy", privacy_step)

        # ── Screen 3: AI (agent build only; final step there) ─────────
        async def ai_step():
            self._log("Probing for the AI screen (agent builds only)")
            # 20s, not 6s: the same CI runner has taken 18.8s just to paint the
            # wizard's first screen. At 6s a loaded agent build looks exactly
            # like a node-client build that has no AI screen at all, and the run
            # walks past the whole LLM step reporting nothing wrong.
            # REQUIRED, not probed. This repo builds the AGENT: it is the brain,
            # it needs an LLM, and a wizard that never offers to configure one has
            # not set the product up. Tolerating absence here is what let the
            # whole LLM step vanish silently while the run still reported 4/5.
            #
            # If it is missing, the cause is almost never the screen. It is
            # clientMode: the client resolves NODE when it cannot read the node's
            # `folded`/`reachable`, and a node has no brain to configure. So say
            # that, rather than making the operator rediscover it.
            if not await self.helper.wait_for_optional_element("input_llm_provider", timeout=20000):
                raise RuntimeError(
                    "No AI screen. This build is the AGENT and MUST offer LLM "
                    "configuration.\n"
                    "        The app's own verdict:\n"
                    + await self._gate_verdict()
                    + "        AGENT requires folded && reachable && !veto. folded and "
                    "reachable come from the NODE\n"
                    "        (CIRIS_NODE_URL, :4243 `agent` block); role and services "
                    "come from the BRAIN (CIRIS_API_URL).\n"
                    "        A node has no brain to configure, so clientMode=NODE means "
                    "no AI screen."
                )
            if llm_api_key:
                # BYOK path (#1062): real provider + key + Test Connection +
                # live-model dropdown. This exercises the accommodation that
                # made btn_test_connection reachable by automation.
                await self._drive_llm_step_byok(
                    llm_provider or "openrouter",
                    llm_api_key,
                    llm_model,
                    expect_key_rejected=llm_key_expect_rejected,
                    require_live_models=llm_require_live_models,
                )
            elif await self.helper.is_element_present("btn_use_free_ai"):
                # CIRIS-hosted proxy option (OAuth path) — no key entry needed.
                self._log("AI: choosing CIRIS-hosted option (btn_use_free_ai)")
                if not await self.helper.click("btn_use_free_ai"):
                    raise RuntimeError("Failed to click btn_use_free_ai on the AI screen")
            else:
                # Keyless "local" (Ollama) provider — satisfies gating without a
                # real key; the --mock-llm backend ignores the values anyway.
                self._log("AI: selecting keyless 'local' provider")
                if not await self.helper.click("input_llm_provider"):
                    raise RuntimeError("Failed to open LLM provider dropdown")
                if not await self.helper.wait_for_element("menu_provider_local", timeout=4000):
                    raise RuntimeError("menu_provider_local not found in provider dropdown")
                if not await self.helper.click("menu_provider_local"):
                    raise RuntimeError("Failed to select menu_provider_local")
            await asyncio.sleep(0.3)
            # On the agent build this is the FINAL step: btn_next self-claims and
            # advances to COMPLETE.
            if not await self._click_next():
                raise RuntimeError("Failed to click btn_next (finish) on the AI screen")
            await asyncio.sleep(1.0)

        if run_without_ai:
            # hasAiStep is false, so JOIN_FEDERATION advances straight to COMPLETE.
            # Probing for the AI screen here would be a 20s wait for something the
            # wizard is correct not to show.
            #
            # BUT AN ABSENT AI SCREEN PROVES NOTHING ON ITS OWN. hasAiStep is
            # `hasAgent && !runWithoutAi`, so the screen is also absent when the
            # client resolved clientMode=NODE — which is exactly what happens on a
            # fresh home before the node is folded and reachable. The first run of
            # this pass (34067627803) went green that way: the AI screen was
            # skipped, the wizard completed, and the agent's own log said
            # `No usable LLM provider (provider='openai', key_set=False)` — the
            # accidental-no-key branch, not the deliberate one. run_without_ai
            # never reached the agent, nothing handed off, and the pass tested
            # nothing while reporting success.
            self._log("Running WITHOUT AI: no AI screen expected (hasAiStep=false)")
        else:
            await self.run_test("ai_configuration", ai_step)

        # ── Step 5: COMPLETE (best-effort — CompleteStep is in SetupScreen) ──
        async def wait_for_complete():
            self._log("Waiting for setup to complete (leave wizard / COMPLETE step)")
            start = datetime.now()
            while (datetime.now() - start).total_seconds() < 20:
                screen = await self.helper.get_screen()
                # Either routed out of Setup, or on the COMPLETE step (still
                # "Setup" screen but btn_next is gone).
                if screen and screen != "Setup":
                    self._log(f"Left wizard → {screen}")
                    return
                if not await self.helper.is_element_present("btn_next"):
                    self._log("On COMPLETE step (btn_next gone)")
                    return
                await asyncio.sleep(0.5)
            # NOT "non-fatal: record where we ended up". Reaching COMPLETE is the
            # entire point of the step, and logging that it did not happen while
            # returning success is how a run reports 5/5 on a wizard that never
            # finished.
            #
            # But SAY WHAT IS THERE, and HOW LATE: what is on screen at the deadline,
            # then keep watching (still a failure) to time when it actually leaves.
            # "Did not finish" and "finished at 41s" are different findings, and the
            # first macOS run on server 0.5.233 could not tell them apart.
            drivable = sorted(
                e.test_tag
                for e in await self.helper.get_elements()
                if (e.visible if e.visible is not None else (e.width > 0 and e.height > 0))
            )
            await self._dump_tree("setup_complete_deadline")
            finished_at: Optional[str] = None
            while (datetime.now() - start).total_seconds() < 120:
                screen = await self.helper.get_screen()
                if (screen and screen != "Setup") or not await self.helper.is_element_present("btn_next"):
                    finished_at = f"{(datetime.now() - start).total_seconds():.1f}s (screen {screen!r})"
                    break
                await asyncio.sleep(0.5)
            raise RuntimeError(
                "Setup did not reach COMPLETE within 20s: still on the Setup screen "
                "with btn_next present.\n"
                f"        On screen and drivable at 20s: {drivable[:16]}\n"
                f"        It left the wizard at: {finished_at or 'never, within 120s'}"
            )

        await self.run_test("setup_complete", wait_for_complete)

        async def claim_settled():
            """The node must actually be CLAIMED, not merely left behind.

            The app self-claims local node ownership on the final step and logs
            the outcome. When it cannot read the one-time PIN it logs
            `claim_settled claimed=false` and completes setup anyway, leaving an
            UNCLAIMED node — and every UI-level check still passes, because the
            wizard did reach COMPLETE.

            That is exactly what happened: the node wrote its PIN into the
            backend's CIRIS_HOME while the app waited on a different directory.
            Both halves looked healthy; the ownership was simply never taken.
            """
            # The launcher writes ONE LOG PER LAUNCH (ciris_desktop_setup.<stamp>.log)
            # so the no-AI session survives the with-AI pass; read the newest. A
            # stale fixed name here would fall into the "not observable" branch
            # below and pass having read nothing -- the vacuous shape this gate
            # has produced enough times to name.
            candidates = sorted(temp_path(".").glob("ciris_desktop_setup.*.log"), key=lambda q: q.stat().st_mtime)
            log = candidates[-1] if candidates else temp_path("ciris_desktop_setup.log")
            try:
                with open(log, "r", encoding="utf-8", errors="replace") as fh:
                    lines = [ln for ln in fh if "claim_settled" in ln]
            except OSError:
                self._log("claim outcome not observable (no desktop app log) — skipping")
                return
            if not lines:
                self._log("no claim_settled line — app build may predate it; skipping")
                return
            verdict = lines[-1].strip()
            if "claimed=true" not in verdict:
                raise RuntimeError(
                    "Setup completed with the node UNCLAIMED.\n"
                    f"        {verdict}\n"
                    "        The claim PIN is written by the node into ITS CIRIS_HOME; the app "
                    "reads it from the home IT was given.\n"
                    "        If those differ, the PIN is unreadable and ownership is silently "
                    "never taken."
                )
            self._log("node ownership claimed")

        await self.run_test("claim_settled", claim_settled)

        if run_without_ai:

            async def without_ai_took_effect():
                """The OWNER'S CHOICE must have reached the agent, not just the UI.

                Asserted on the agent's own recorded state rather than on the
                wizard's appearance, because the wizard can skip the AI screen for
                a reason that has nothing to do with the choice (clientMode=NODE on
                a fresh home). Without this the pass is green whenever the screen
                happens to be absent — which is how its first run passed while
                run_without_ai never left the client (CIRISAgent#1149).

                The evidence is the home's .env: `CIRIS_RUN_WITHOUT_AI=true` is
                written ONLY by the deliberate branch. The accidental
                "no usable provider" branch writes CIRIS_SERVICES_DISABLED and
                nothing else, and that difference is the whole point.
                """
                import os
                from pathlib import Path

                # DESKTOP ONLY, AND SAID OUT LOUD. On Android and iOS the agent's
                # home lives on the DEVICE, so $CIRIS_HOME on the runner is not it —
                # reading it there reported "cannot read ... .env" and turned a real
                # question into a harness error. The desktop legs carry this
                # assertion; mobile reports that it did not run, because a check
                # that cannot see the answer must not imply one either way.
                platform = getattr(_LAST_ARGS, "platform", "desktop") or "desktop"
                if platform != "desktop":
                    self._log(
                        f"NOT ASSERTED on {platform}: the agent's home is on the device, so the runner "
                        "cannot read its .env. The desktop legs assert this."
                    )
                    return

                home = Path(os.environ.get("CIRIS_HOME") or (Path.home() / "ciris"))
                env_path = home / ".env"
                # THE WIZARD'S COMPLETE STEP RACES THE ROUTE. `setup_complete` above
                # keys on the UI leaving the wizard, which happens when the user
                # clicks finish -- while POST /v1/setup/complete is still running.
                # On macOS (run 34257133016) this read came 12 ms after the agent
                # began writing the file and reported "the agent never recorded the
                # choice" about a flag that landed a moment later; Linux read 250 ms
                # after the write and passed. Wait for the positive observation: the
                # route finishes within a second, so 20 s is a bound, not a sleep.
                flag: List[str] = []
                body = ""
                deadline = time.time() + 20
                while time.time() < deadline:
                    try:
                        body = env_path.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        body = ""
                    flag = [l.strip() for l in body.splitlines() if l.strip().startswith("CIRIS_RUN_WITHOUT_AI=")]
                    if flag:
                        break
                    await asyncio.sleep(0.25)
                if not flag and not env_path.exists():
                    raise RuntimeError(
                        f"cannot read {env_path} to confirm the choice was recorded: it does not exist 20s after the wizard finished"
                    )
                if not flag:
                    disabled = "CIRIS_SERVICES_DISABLED=true" in body
                    raise RuntimeError(
                        "The wizard skipped the AI screen but the agent never recorded the choice: "
                        f"no CIRIS_RUN_WITHOUT_AI in {env_path}.\n"
                        "        The agent saw run_without_ai=false and took the accidental-no-key "
                        "branch"
                        + (
                            " (CIRIS_SERVICES_DISABLED=true is present, which is that branch's signature)"
                            if disabled
                            else ""
                        )
                        + ".\n"
                        "        So the screen was absent for another reason — most likely "
                        "clientMode=NODE on a fresh home, where hasAgent is false and hasAiStep is "
                        "false regardless of the choice.\n"
                        "        Nothing handed off to the node; :8080 is still the backend."
                    )
                self._log(f"the choice reached the agent: {flag[0]}")

            await self.run_test("without_ai_recorded", without_ai_took_effect)

        async def announce_bundle():
            """The node must be DISCOVERABLE, not merely claimed.

            The wizard announces by default (opt-OUT). Announce re-signs the
            owner->node binding at federation scope; until then no peer can
            place this node in any community audience and every room row is
            withheld at the other side (CIRISAgent#1144 Lesson 1 -- read for a
            day as a delivery bug). Announce is idempotent, so re-issuing it
            here with the owner's session is the assertion: from ciris-server
            0.5.197 it returns the bundle it walked -- 5 rows for an agent
            node -- and `federation_discoverable`.
            """
            import httpx

            from tools.qa_runner.announce_bundle import DEFAULT_NODE_URL, check_announce_bundle

            _args = _LAST_ARGS
            api_port = getattr(_args, "api_port", None) or 8080
            username = getattr(_args, "username", None) or "admin"
            password = getattr(_args, "password", None) or "qa_test_password_12345"
            node_url = getattr(_args, "node_url", None) or DEFAULT_NODE_URL
            # WHERE TO AUTHENTICATE. Normally the agent proxies /v1/auth/* to the
            # node, so logging in on :8080 is the same session either way. On a
            # run-without-AI leg there IS no :8080 — setup/complete replaced the
            # agent process with the node (CIRISAgent#1149) — so the login has to
            # go straight to the node, which owns /v1/auth/login itself. Keying
            # this off the flag rather than off a failed connect keeps a genuinely
            # dead agent on a with-AI leg loud instead of silently rerouted.
            login_base = (
                node_url.rstrip("/") if getattr(_args, "run_without_ai", False) else f"http://127.0.0.1:{api_port}"
            )
            # NO KEEP-ALIVE POOL. On a no-AI leg the peer behind :4243 changes
            # identity mid-step (the agent-hosted fold dies, the exec'd node takes
            # the port); a pooled socket opened to the first and reused against
            # the second is the dropped read CIRISServer#568 diagnosed as ours.
            # A fresh connection per request costs nothing here and removes the
            # whole class.
            async with httpx.AsyncClient(
                timeout=30.0, limits=httpx.Limits(max_keepalive_connections=0, max_connections=4)
            ) as http:
                # ON A NO-AI LEG THE NODE IS STILL COMING UP. setup/complete
                # answers, then the agent execs into ciris-server, and the read
                # API binds several seconds later -- on Windows the probe here
                # fired 18ms after the exec and the node answered 6.4s after
                # that (run #34177749800), so the check declared :4243
                # "unreachable" and passed as NOT asserted. Wait for the node,
                # bounded; only then is "unreachable" a finding.
                if getattr(_args, "run_without_ai", False):
                    # WAIT FOR THE TRANSITION, NOT FOR AN ANSWER. On a desktop no-AI
                    # leg the agent-hosted node fold is ALREADY serving :4243 when
                    # setup/complete returns; 0.25s later the agent execs into the
                    # standalone node and the fold dies with it. "Something answers
                    # on :4243" is therefore true before, during and after the
                    # hand-off, and on macOS (run #34228782947) the announce landed on
                    # the fold as the process was replaced: the node log shows the
                    # write at 13:12:26, the exec'd node's boot at 13:12:27, and our
                    # pooled connection died between them (CIRISServer#568, closed as
                    # ours -- correctly). So: watch for :4243 to be REFUSED at least
                    # once (the fold dying), then for it to answer again (the exec'd
                    # node). If it is never refused within the grace window the
                    # backend did not exec -- Android/iOS serve the fold in-process --
                    # and the fold is the node to announce against.
                    loop = asyncio.get_event_loop()
                    saw_down = False
                    grace = loop.time() + 4.0
                    while loop.time() < grace:
                        try:
                            await http.get(f"{login_base}/v1/identity", timeout=1.0)
                        except Exception:  # noqa: BLE001 -- refused/dropped IS the signal
                            saw_down = True
                            break
                        await asyncio.sleep(0.2)
                    node_deadline = loop.time() + 60.0
                    node_up = False
                    while loop.time() < node_deadline:
                        try:
                            probe = await http.get(f"{login_base}/v1/identity", timeout=3.0)
                            if probe.status_code < 500:
                                node_up = True
                                break
                        except Exception:  # noqa: BLE001 -- not up yet is the expected answer
                            pass
                        await asyncio.sleep(1.0)
                    self._log(
                        f"node read API at {login_base}: {'up' if node_up else 'NOT up after 60s'} "
                        + (
                            "after the hand-off transition (fold down, node up)"
                            if saw_down
                            else "with no transition seen in 4s -- in-process fold, no exec"
                        )
                    )

                # NAME THE PEER THAT DROPPED US. Everything in this block talks to
                # the NODE (:4243 on a no-AI leg, the agent proxy otherwise) -- never
                # to the client's automation server on :9091. But a transport error
                # escaping here reaches run_test, whose classifier reads any
                # ConnectError/ReadError/RemoteProtocolError as "the client's
                # automation server stopped answering" -- and matrix #5 (macOS, iOS)
                # reported exactly that for a bare ReadError from the exec'd node
                # during the announce POST. Wrong peer, wrong owner, wrong bug.
                try:
                    r = await http.post(
                        f"{login_base}/v1/auth/login",
                        json={"username": username, "password": password},
                    )
                    r.raise_for_status()
                    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
                    try:
                        check = await check_announce_bundle(http, node_url, headers)
                    except httpx.TransportError as first:
                        # ANNOUNCE IS IDEMPOTENT, AND THE NODE MAY RE-COMPOSE UNDER IT.
                        # On macOS (run #34228782947) the node's log shows the announce
                        # WRITE succeeding at 13:12:26 and the node re-composing at
                        # 13:12:27 ("takes effect on next boot", and the boot is
                        # immediate) -- the in-flight response was lost, and a client
                        # that reads a dropped response as failure reports a
                        # discoverable node as NOT discoverable. Filed upstream; until
                        # it is settled, one retry after the re-compose settles is the
                        # honest reading: the re-announce is a no-op that returns the
                        # bundle the write produced.
                        self._log(
                            f"node at {node_url} dropped the announce response "
                            f"({type(first).__name__}); it re-composes after announce-self "
                            f"(CIRISServer issue filed) -- retrying once in 5s (announce is idempotent)"
                        )
                        await asyncio.sleep(5.0)
                        check = await check_announce_bundle(http, node_url, headers)
                except httpx.TransportError as exc:
                    raise RuntimeError(
                        f"the NODE at {login_base} dropped the connection during login/announce: "
                        f"{type(exc).__name__}: {exc or '(no detail)'} -- this is the ciris-server "
                        f"read API, not the client's automation server; the node's own log "
                        f"(ciris-server.log.*) around this moment is the evidence"
                    ) from exc
            for line in check.render().splitlines():
                self._log(line)
            if check.status in ("unreachable", "not_reported"):
                # Not this node's fault: the node port is not forwarded from a
                # device, or the server predates the report. Named, not green.
                self._log(f"announce bundle NOT asserted ({check.status})")
                return
            if not check.passed:
                raise RuntimeError(
                    "Setup completed with the node NOT federation-discoverable.\n"
                    f"        {check.message}\n"
                    "        A node whose owner binding is still self-scoped is P2P-only: peers withhold "
                    "every community row from it. This is the announce, not delivery."
                )
            self._log("node federation-discoverable")

        await self.run_test("announce_bundle", announce_bundle)

        # ── Step 6: leave the completion summary (0.6) ──
        # A 0.6 client can stop on the "Setup Complete" summary with one Continue when a completion line needs
        # reading (for example "Trace capture is not on"); leaving is the person's. Without pressing it, login and
        # reset ran against the summary (run 47716276614, Linux run-without-AI: drivable [btn_setup_continue]).
        async def leave_completion_summary():
            path = os.environ.get("CIRIS_CSD5_EXPORT", "").strip()
            if not path:
                self._log("COMPLETION: no CSD/5 export (pre-0.6 client); nothing to leave")
                return
            export = Csd5Export.load(path)
            try:
                # The card's one Continue button, found in the card rather than named here (the literal-tag rule).
                names = [n for n in export.card(COMPLETION_CARD).tags if n.startswith("btn_") and n.endswith("_continue")]
                if len(names) != 1:
                    raise Csd5ExportError(f"{COMPLETION_CARD} has {len(names)} Continue buttons, not one: {names}")
                tag = export.tag(COMPLETION_CARD, names[0])
            except Csd5ExportError as exc:
                self._log(f"COMPLETION: {exc}; nothing to leave")
                return
            screen = await self.helper.get_screen()
            if screen != "Setup" or not await self.helper.is_element_present(tag):
                self._log(f"COMPLETION: no summary to leave (screen {screen!r})")
                return
            self._log(f"COMPLETION: the summary waits for the person; pressing {tag}")
            await self.helper.click(tag)
            start = datetime.now()
            while (datetime.now() - start).total_seconds() < 20:
                screen = await self.helper.get_screen()
                if screen and screen != "Setup":
                    self._log(f"Left the summary → {screen}")
                    return
                await asyncio.sleep(0.5)
            await self._dump_tree("completion_summary_deadline")
            raise RuntimeError(f"pressed {tag}, but the client stayed on Setup for 20s")

        await self.run_test("leave_completion_summary", leave_completion_summary)

        return all(r.success for r in self.results)

    async def test_catchup_add_fedid_flow(
        self,
        fed_label: Optional[str] = None,
        announce: bool = True,
        trace_opt_in: bool = True,
    ) -> bool:
        """Drive the catch-up "Add Federation ID" flow (AddFederationIdScreen).

        For an already-logged-in legacy node (password/OAuth ROOT, no fed-ID).
        Entry point is `btn_add_federation_id` on the Manage Nodes surface
        (this REPLACED the old `btn_upgrade_to_fed_id`). The guided screen then
        drives:

            input_fed_label → toggle_announce_ownership
            → toggle_trace_opt_in (gated on announce) → btn_add_fedid_confirm

        Note: the catch-up label field/confirm use `input_fed_label` /
        `btn_add_fedid_confirm` (distinct from the first-run wizard's
        `input_fedid_label`). The back affordance is `btn_add_fedid_back`.

        Requires the app to be logged in with the Manage Nodes surface
        reachable AND the logged-in owner to have NO fed-ID yet: the client
        renders `btn_add_federation_id` only when `ownerHasFedId == false`
        (from the local node's `GET /v1/setup/owned-nodes`); `null` — e.g. a
        backend that doesn't serve owned-nodes, like the host ciris_engine QA
        backend — fail-closes the button hidden. If the entry point can't be
        reached, the flow SKIPs (tolerated, returns True) with a clear reason
        rather than failing, mirroring the federation walker's tolerated-SKIP
        semantics for state-dependent preconditions.
        """
        print("\n Testing Catch-up Add-Federation-ID Flow")

        if not self.helper:
            raise RuntimeError("Test runner not started")

        if fed_label is None:
            fed_label = f"qa-catchup-{int(time.time())}"

        # ── Reach the entry point ─────────────────────────────────────
        # Canonical path, per shell (shell_nav, CIRISAgent#1181):
        #   circles (0.5.224+): btn_my_things → nav_instrument_this_node → nav_epistemic_nodes
        #   old rail:           nav_group_manage → nav_epistemic_nodes (revealed)
        # → btn_add_federation_id.
        async def reach_entry():
            self._log("Looking for btn_add_federation_id (Manage Nodes surface)")
            if await self.helper.is_element_present("btn_add_federation_id"):
                return
            nav_err = await self.helper.reach_surface("nodes")
            if nav_err:
                self._log(f"Manage Nodes route did not resolve: {nav_err}")
            else:
                if await self.helper.wait_for_optional_element("btn_add_federation_id", timeout=5000):
                    return
            # Fallback: scan the element tree for any Manage-Nodes-ish nav row.
            elements = await self.helper.get_elements()
            nav_candidates = [
                e.test_tag
                for e in elements
                if "node" in e.test_tag.lower() and ("nav" in e.test_tag.lower() or "manage" in e.test_tag.lower())
                # An instrument is a list, not the surface: clicking This node and
                # stopping would "try" a candidate that can never land (#1181).
                and not e.test_tag.startswith("nav_instrument_")
            ]
            for tag in nav_candidates:
                self._log(f"trying nav candidate: {tag}")
                await self.helper.click(tag)
                await asyncio.sleep(0.5)
                if await self.helper.is_element_present("btn_add_federation_id"):
                    return
            raise RuntimeError(
                "btn_add_federation_id not reachable — navigate to the Manage "
                "Nodes surface first (logged-in legacy node required)"
            )

        entry = await self.run_test("reach_add_fedid_entry", reach_entry)
        if not entry.success:
            # TOLERATED SKIP: btn_add_federation_id renders only when the
            # logged-in owner has no fed-ID (ownerHasFedId == false). Any
            # other state — owner already has one, or the backend doesn't
            # serve GET /v1/setup/owned-nodes so the client fail-closes —
            # legitimately hides it. Don't hard-fail the run on that.
            self.results.pop()  # replace the FAIL record with a skip notice
            print(
                "  ⏭️  reach_add_fedid_entry SKIPPED (tolerated): "
                "btn_add_federation_id not rendered — owner already has a "
                "fed-ID, or ownerHasFedId is null (backend without "
                "GET /v1/setup/owned-nodes fail-closes the entry)"
            )
            return all(r.success for r in self.results)

        async def open_catchup():
            self._log("Clicking btn_add_federation_id → AddFederationIdScreen")
            if not await self.helper.click("btn_add_federation_id"):
                raise RuntimeError("Failed to click btn_add_federation_id")
            if not await self.helper.wait_for_element("input_fed_label", timeout=6000):
                raise RuntimeError("input_fed_label did not appear (catch-up screen)")

        await self.run_test("open_add_fedid_screen", open_catchup)

        async def enter_label():
            self._log(f"input_fed_label = {fed_label}")
            await self.helper.input_text("input_fed_label", fed_label)
            await asyncio.sleep(0.2)

        await self.run_test("catchup_enter_label", enter_label)

        async def trace_gated_off():
            self._log("Asserting toggle_trace_opt_in hidden while announce OFF (catch-up)")
            if await self.helper.is_element_present("toggle_trace_opt_in"):
                raise RuntimeError("toggle_trace_opt_in visible before announce ON (catch-up gating broken)")

        await self.run_test("catchup_trace_gated_off", trace_gated_off)

        if announce:

            async def announce_on():
                self._log("Clicking toggle_announce_ownership → ON (catch-up)")
                if not await self.helper.click("toggle_announce_ownership"):
                    raise RuntimeError("Failed to click toggle_announce_ownership")
                if not await self.helper.wait_for_element("toggle_trace_opt_in", timeout=4000):
                    raise RuntimeError("toggle_trace_opt_in did not appear after announce ON (catch-up)")

            await self.run_test("catchup_announce_on", announce_on)

            if trace_opt_in:

                async def opt_in():
                    self._log("Clicking toggle_trace_opt_in → ON (catch-up)")
                    if not await self.helper.click("toggle_trace_opt_in"):
                        raise RuntimeError("Failed to click toggle_trace_opt_in")
                    await asyncio.sleep(0.2)

                await self.run_test("catchup_trace_opt_in_on", opt_in)

        async def confirm():
            self._log("Clicking btn_add_fedid_confirm")
            # btn_add_fedid_confirm uses testable() (position-only) in the
            # client, so /click may report not-clickable; record best-effort.
            clicked = await self.helper.click("btn_add_fedid_confirm")
            if not clicked:
                raise RuntimeError(
                    "btn_add_fedid_confirm not clickable via /click "
                    "(client uses testable(), not testableClickable())"
                )
            await asyncio.sleep(0.5)

        await self.run_test("catchup_confirm", confirm)

        return all(r.success for r in self.results)

    async def test_element_tree(self) -> bool:
        """Debug test - print current element tree."""
        print("\n Element Tree")

        if not self.helper:
            raise RuntimeError("Test runner not started")

        elements = await self.helper.get_elements()
        screen = await self.helper.get_screen()

        print(f"\nScreen: {screen}")
        print(f"Elements ({len(elements)}):")
        for elem in sorted(elements, key=lambda e: e.test_tag):
            print(f"  • {elem.test_tag:30s} at ({elem.center_x}, {elem.center_y})")

        return True

    def print_summary(self) -> None:
        """Print test summary."""
        passed = sum(1 for r in self.results if r.success)
        failed = sum(1 for r in self.results if not r.success)
        total = len(self.results)

        print(f"\n{'=' * 50}")
        print(f" Test Summary: {passed}/{total} passed")

        if failed > 0:
            print(f"\n[FAIL] Failed tests:")
            for r in self.results:
                if not r.success:
                    print(f"   • {r.name}: {r.error}")

        print(f"{'=' * 50}")


def parse_args() -> argparse.Namespace:
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        description="CIRIS Desktop App / Web UI QA Runner",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Desktop app testing (primary)
  %(prog)s desktop                       Test desktop app (show element tree)
  %(prog)s desktop-login                 Test login flow on desktop app
  %(prog)s desktop-chat                  Test chat flow on desktop app

  # Legacy browser-based testing
  %(prog)s e2e --wipe                    Full E2E test with clean slate
  %(prog)s setup --provider anthropic    Test setup wizard with Anthropic
  %(prog)s e2e --headless --mock-llm     Headless with mock LLM
        """,
    )

    # Commands
    parser.add_argument(
        "command",
        nargs="?",
        default="desktop",
        choices=[
            "desktop",
            "desktop-login",
            "desktop-chat",
            "desktop-setup",
            "desktop-stop-everything",
            "desktop-reset",
            "desktop-catchup",
            "desktop-up",
            "federation",
            "flow",
            "e2e",
            "setup",
            "interact",
            "models",
            "licensed_agent",
            "list",
        ],
        help="Test command to run (default: desktop)",
    )

    # Server options
    parser.add_argument(
        "--wipe",
        action="store_true",
        default=True,
        help="Wipe all data before testing (clean slate) - enabled by default",
    )
    parser.add_argument(
        "--no-wipe",
        action="store_true",
        help="Don't wipe data (continue from existing state)",
    )
    parser.add_argument(
        "--mock-llm",
        action="store_true",
        help="Use mock LLM (no API key needed)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Server port (default: 8080)",
    )

    # Desktop app options
    parser.add_argument(
        "--desktop-port",
        type=int,
        default=8091,
        help="Desktop app test automation server port (default: 8091)",
    )
    parser.add_argument(
        "--no-desktop",
        action="store_true",
        help="For desktop-up: start backend + setup admin, but don't launch the desktop app",
    )
    parser.add_argument(
        "--username",
        default=None,
        help="Username for desktop login test (default: admin)",
    )
    parser.add_argument(
        "--password",
        default=None,
        help="Password for desktop login test (default: qa_test_password_12345)",
    )
    parser.add_argument(
        "--message",
        default=None,
        help="Message for desktop chat test (default: 'Hello, can you hear me?')",
    )
    parser.add_argument(
        "--fed-label",
        default=None,
        help="Federation ID label for desktop-setup/desktop-catchup (default: generated qa-* name)",
    )
    parser.add_argument(
        "--run-without-ai",
        action="store_true",
        help='Answer the wizard\'s AI question with "without an AI assistant" (client >= 0.5.203). '
        "The AI screen is then not shown, the agent records CIRIS_RUN_WITHOUT_AI=true, and the "
        "backend becomes a ciris-server node on :4243 (CIRISAgent#1149).",
    )
    parser.add_argument(
        "--no-announce",
        action="store_true",
        help="For desktop-setup/desktop-catchup: leave the announce decision OFF "
        "(privacy default; trace opt-in stays gated/hidden)",
    )
    parser.add_argument(
        "--no-trace-opt-in",
        action="store_true",
        help="For desktop-setup/desktop-catchup: announce but don't opt into reasoning traces",
    )
    # BYOK LLM options for the desktop-setup AI step. Without a key the AI step
    # takes the keyless 'local' provider (works with --mock-llm). With a key it
    # drives the real BYOK path: provider + key + Test Connection + live-model
    # dropdown (#1062).
    parser.add_argument(
        "--llm-provider",
        default=None,
        help="For desktop-setup: BYOK provider id (e.g. openrouter, groq, together). "
        "Omit for the keyless 'local' provider.",
    )
    parser.add_argument(
        "--llm-key",
        default=None,
        help="For desktop-setup: BYOK API key literal (prefer --llm-key-file).",
    )
    parser.add_argument(
        "--llm-require-live-models",
        action="store_true",
        help=(
            "Strict BYOK: a real key was supplied, so the live model dropdown MUST populate — "
            "the text-field fallback becomes a failure instead of a silent pass."
        ),
    )
    parser.add_argument(
        "--llm-key-expect-rejected",
        action="store_true",
        help=(
            "CI mode: the supplied key is SYNTHETIC and the pass is the provider refusing it — "
            "proof the key reached the wire. Guards the stale-click-closure regression without "
            "a real secret."
        ),
    )
    parser.add_argument(
        "--llm-key-file",
        default=None,
        help="For desktop-setup: file holding the BYOK API key (e.g. ~/.openrouter_key).",
    )
    parser.add_argument(
        "--llm-model",
        default=None,
        help="For desktop-setup: exact model id to select from the live dropdown "
        "(default: whatever the wizard auto-selects as recommended).",
    )

    # Browser options
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run browser in headless mode (no window)",
    )
    parser.add_argument(
        "--slow-mo",
        type=int,
        default=0,
        help="Slow down browser actions by N milliseconds",
    )

    # LLM options
    parser.add_argument(
        "--provider",
        default="openrouter",
        choices=["openai", "anthropic", "openrouter", "groq", "google", "together", "local"],
        help="LLM provider (default: openrouter)",
    )
    parser.add_argument(
        "--api-key",
        help="API key (or set LLM_API_KEY env var, or use ~/.provider_key file)",
    )
    parser.add_argument(
        "--model",
        help="Specific model to select (default: auto-select recommended)",
    )

    # Portal options (for licensed_agent flow)
    parser.add_argument(
        "--portal-url",
        default="https://portal.ciris.ai",
        help="CIRIS Portal URL for device auth (default: https://portal.ciris.ai)",
    )
    parser.add_argument(
        "--poll-timeout",
        type=int,
        default=300,
        help="Timeout for Portal authorization polling in seconds (default: 300)",
    )

    # Test options
    parser.add_argument(
        "--tests",
        help="Comma-separated list of specific tests to run",
    )
    parser.add_argument(
        "--output-dir",
        default="web_ui_qa_reports",
        help="Directory for screenshots and reports",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=60,
        help="Server startup timeout in seconds",
    )

    # Verbosity
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Verbose output",
    )

    # Keep open
    parser.add_argument(
        "--keep-open",
        action="store_true",
        help="Keep browser and server running after tests (for demos)",
    )

    # Federation walk-test options
    parser.add_argument(
        "--launch",
        action="store_true",
        help="For federation: wipe + launch backend + desktop app before walking (full bring-up)",
    )
    parser.add_argument(
        "--json-report",
        default=None,
        help="For federation: write the FederationWalkReport JSON to this path",
    )
    parser.add_argument(
        "--platform",
        choices=["desktop", "android", "ios"],
        default=None,
        help=(
            "Which of the five targets to drive. THE SAME FLOW RUNS ON ALL OF THEM: "
            "one CIRISClient Compose app, one TestAutomationServer on 9091, so a "
            "command differs only in transport (desktop binds 9091 directly; android "
            "forwards adb 8091->9091; ios forwards 18091->9091). Applies to EVERY "
            "command, not just `federation`. Defaults to desktop. The older "
            "--android/--ios switches remain as aliases."
        ),
    )
    parser.add_argument(
        "--ios-udid",
        default="booted",
        help="For --platform ios: simulator UDID, or 'booted' for the running one (default).",
    )
    parser.add_argument(
        "--ios-app-path",
        default=None,
        help=(
            "For --platform ios: path to the built *.app for the SIMULATOR "
            "(-sdk iphonesimulator). Discovered from DerivedData when unset."
        ),
    )
    parser.add_argument(
        "--ios-physical",
        action="store_true",
        help=(
            "For --platform ios: target a physical device (devicectl/pymobiledevice3) "
            "instead of a simulator. CI uses the simulator — it needs no signing "
            "identity, provisioning profile or registered UDID."
        ),
    )
    parser.add_argument(
        "--screenshot-on-success",
        metavar="PATH",
        default=None,
        help=(
            "Capture the final screen to PATH when the run PASSES. Review material "
            "for the 5-platform gallery: a green tick says a reply rendered, a "
            "picture shows WHAT rendered. Never fails the run on its own."
        ),
    )
    parser.add_argument(
        "--android",
        action="store_true",
        help="For federation --launch: target an Android emulator instead of the desktop app. "
        "Starts/discovers an emulator, installs the debug APK, port-forwards 8091→9091, "
        "then runs the walk-test against the Android TestAutomationServer.",
    )
    parser.add_argument(
        "--android-avd",
        default="Medium_Phone_API_36.1_2",
        help="AVD name to boot when no emulator is running (default: Medium_Phone_API_36.1_2)",
    )
    parser.add_argument(
        "--android-device",
        default=None,
        help="Explicit ADB device serial to target (default: first emulator-* device)",
    )
    parser.add_argument(
        "--ios",
        action="store_true",
        help="For federation --launch: target a physical iOS device instead of the desktop app. "
        "Launches ai.ciris.mobile with CIRIS_TEST_MODE=true via devicectl, then iproxy-forwards "
        "host:18091→device:9091 (test server) and host:18080→device:8080 (embedded backend). "
        "Walk-test points at the forwarded ports.",
    )
    parser.add_argument(
        "--ios-device-id",
        default=None,
        help="For --ios: specific physical-device UDID (libimobiledevice). "
        "If unset, the first connected device is used.",
    )
    parser.add_argument(
        "--ios-bundle-id",
        default="ai.ciris.mobile",
        help="For --ios: bundle ID to launch (default: ai.ciris.mobile).",
    )
    parser.add_argument(
        "--spec",
        action="append",
        default=None,
        metavar="PATH",
        help="For `flow`: a flow spec (.yaml) or a directory of them. Repeatable. " "Default: tools/qa_runner/flows.",
    )
    parser.add_argument(
        "--artifacts",
        default="artifacts",
        help="For `flow`: where per-step screenshots and the JSON report are written " "(default: artifacts).",
    )
    parser.add_argument(
        "--node-url",
        default=os.environ.get("CIRIS_NODE_URL"),
        help="Node read-API base URL for the announce-bundle check (default: http://127.0.0.1:4243; "
        "on a device the node is not forwarded, so the check reports itself unreachable and is skipped).",
    )
    parser.add_argument(
        "--api-port",
        type=int,
        default=None,
        help="Backend API port the walk-test queries for state assertions. "
        "Defaults: 8080 for desktop/android, 18080 for --ios. Set explicitly to override.",
    )

    args = parser.parse_args()
    _reconcile_platform(args)
    _apply_platform_defaults(args)
    # Remembered so the capture wrapper can read --platform/--screenshot-on-success
    # without parsing argv a second time (which would diverge the moment a
    # command mutates its own args).
    global _LAST_ARGS
    _LAST_ARGS = args
    return args


#: The parsed args, kept so the success-capture wrapper can see them.
_LAST_ARGS: Optional[argparse.Namespace] = None


def _reconcile_platform(args: argparse.Namespace) -> None:
    """Make `--platform` and the legacy `--android`/`--ios` switches one fact.

    Both spellings exist because `--android`/`--ios` predate this and are wired
    into existing invocations; `--platform` is the one that applies to every
    command. Rather than have two sources of truth drift, they are collapsed here
    into BOTH representations, so downstream code can read whichever it already
    reads and get the same answer.
    """
    explicit = getattr(args, "platform", None)
    legacy_android = bool(getattr(args, "android", False))
    legacy_ios = bool(getattr(args, "ios", False))

    if explicit is None:
        args.platform = "android" if legacy_android else "ios" if legacy_ios else "desktop"
    elif (legacy_android and explicit != "android") or (legacy_ios and explicit != "ios"):
        # Contradicting yourself is a mistake worth surfacing, not silently
        # resolving in favour of whichever the code happens to read first.
        raise SystemExit(
            f"--platform {explicit} contradicts the legacy "
            f"--{'android' if legacy_android else 'ios'} switch; pass only one."
        )

    args.android = args.platform == "android"
    args.ios = args.platform == "ios"


def _apply_platform_defaults(args: argparse.Namespace) -> None:
    """Fill in port defaults that depend on the target platform.

    - desktop (default): test-server :9091 (bound DIRECTLY), API :8080
    - --android:          test-server :8091 forwards to device :9091; API :8080→8080
    - --ios:              test-server :18091→9091; API :18080→8080 (iproxy convention)

    Honors any explicit user override (--desktop-port / --api-port).
    """
    if getattr(args, "ios", False):
        # The 18xxx convention is for PHYSICAL devices only, where iproxy tunnels
        # over USB and the offset avoids colliding with a host backend. A
        # SIMULATOR shares the host network stack: the app's 9091 is reachable at
        # localhost:9091 with no forward at all, exactly like desktop. Applying
        # the offset to a simulator points the driver at a dead port and reports
        # "the app is not running in test mode" — the wrong cause, which is the
        # same trap documented below for desktop's 8091-vs-9091.
        physical = getattr(args, "ios_physical", False)
        if args.desktop_port == 8091:
            args.desktop_port = 18091 if physical else 9091
        if args.api_port is None:
            args.api_port = 18080 if physical else 8080
    elif not getattr(args, "android", False):
        # DESKTOP binds 9091 DIRECTLY — TestAutomationServer.kt:39
        # (`private val port: Int = 9091`). Android and iOS reach it through a
        # forward (adb 8091->9091, iproxy 18091->9091), which is why the shared
        # 8091 default is correct for them; on desktop there is no forward to
        # translate it, so 8091 hits nothing.
        #
        # The effect was that EVERY desktop test aborted with "CIRIS Desktop app
        # is not running with test mode enabled" while the app was running and
        # answering `{"status":"ok","testMode":true}` on 9091. The failure names
        # the wrong cause — it reads as an app/config problem, so the operator
        # goes and checks CIRIS_TEST_MODE instead of the port.
        if args.desktop_port == 8091:
            args.desktop_port = 9091
    if args.api_port is None:
        # DEFAULT TO THE BACKEND PORT THE RUN IS ACTUALLY USING.
        #
        # `--port` is what everything else honours — the adb forward, the health
        # probe, the app's own backend. Hardcoding 8080 here meant that with
        # `--port 9000` the UI would send successfully to 9000 while the reply
        # assertion logged into 8080: a closed port, or worse, an UNRELATED
        # server that answers. The check would then report on a conversation
        # that was never had.
        args.api_port = getattr(args, "port", None) or 8080


def list_tests() -> None:
    """List available tests."""
    print("\n Available Tests:\n")

    # Legacy browser-based (Playwright) steps — agent/web-UI flow only.
    browser_info = {
        "load_setup": "Load the setup wizard page (browser)",
        "navigate_llm": "Navigate to LLM configuration step (browser, agent-only)",
        "select_provider": "Select LLM provider (browser, agent-only)",
        "enter_key": "Enter API key (browser, agent-only)",
        "load_models": "Load available models (browser, agent-only)",
        "select_model": "Select a model from the list (browser, agent-only)",
        "complete_setup": "Complete remaining setup steps (browser)",
        "send_message": "Send a test message to the agent (browser)",
        "receive_response": "Wait for and validate agent response (browser)",
    }

    print("  Browser (Playwright) steps:")
    for name, desc in browser_info.items():
        print(f"    • {name:20s} - {desc}")

    # Desktop test-server driven first-run wizard steps (2.9.14 three-screen flow).
    print("\n  Desktop first-run wizard steps (test server :8091):")
    node_info = {
        "wait_for_setup_wizard": "Land on the Setup wizard (first-run)",
        "you_step": "YOU → fed-ID label + username/password + age band → btn_next",
        "join_federation": "JOIN_FEDERATION → announce/traces/analyze/location → btn_next",
        "ai_configuration": "AI (agent builds) → provider → btn_next (final)",
        "setup_complete": "COMPLETE (self-claim + leave wizard)",
    }
    for name, desc in node_info.items():
        print(f"    • {name:24s} - {desc}")

    print("\n  Desktop catch-up (Add Federation ID) steps:")
    catchup_info = {
        "reach_add_fedid_entry": "reach btn_add_federation_id (Manage Nodes)",
        "open_add_fedid_screen": "btn_add_federation_id → input_fed_label",
        "catchup_enter_label": "input_fed_label",
        "catchup_announce_on": "toggle_announce_ownership (gates toggle_trace_opt_in)",
        "catchup_trace_opt_in_on": "toggle_trace_opt_in",
        "catchup_confirm": "btn_add_fedid_confirm",
    }
    for name, desc in catchup_info.items():
        print(f"    • {name:24s} - {desc}")

    print("\n Test Groups:\n")
    print("  Desktop (native Compose, test server :8091):")
    print("    • desktop-setup    - Node-client first-run wizard (announce/trace/fed-ID/age)")
    print("    • desktop-catchup  - Catch-up Add-Federation-ID flow")
    print("    • desktop-login    - Login flow")
    print("    • desktop-chat     - Chat interaction")
    print("  Browser (Playwright, legacy agent/web UI):")
    print("    • e2e            - All browser tests in sequence")
    print("    • setup          - Browser setup wizard tests")
    print("    • interact       - Browser interaction tests")
    print("    • models         - Browser model listing tests")
    print("    • licensed_agent - First-time licensed agent flow (Portal device auth)")

    print("\n Examples:\n")
    print("  # Node-client wizard against a freshly-launched first-run desktop app")
    print("  python -m tools.qa_runner.modules.web_ui desktop-setup --launch")
    print("  # Catch-up Add-Federation-ID against a logged-in desktop app")
    print("  python -m tools.qa_runner.modules.web_ui desktop-catchup --launch")
    print("  # Legacy browser flow")
    print("  python -m tools.qa_runner.modules.web_ui e2e --wipe")
    print()


def get_test_list(command: str, specific_tests: Optional[str]) -> Optional[List[str]]:
    """Get list of tests to run based on command and specific tests."""
    if specific_tests:
        return [t.strip() for t in specific_tests.split(",")]

    # NOTE: these are the LEGACY browser-based (Playwright) step groups for
    # the agent/web-UI flow. The LLM provider/key steps (navigate_llm,
    # select_provider, enter_key, load_models, select_model) are AGENT-ONLY —
    # the node-client first-run wizard has NO LLM step. The node-client
    # wizard + catch-up flows are driven natively via the desktop test server
    # (see `desktop-setup` / `desktop-catchup` commands and
    # DesktopAppTestRunner.test_setup_wizard_flow / test_catchup_add_fedid_flow).
    test_groups = {
        "e2e": None,  # Full flow
        "setup": [
            "load_setup",
            "navigate_llm",
            "select_provider",
            "enter_key",
            "load_models",
            "select_model",
            "complete_setup",
        ],
        "interact": [
            "send_message",
            "receive_response",
        ],
        "models": [
            "load_setup",
            "navigate_llm",
            "select_provider",
            "enter_key",
            "load_models",
        ],
        "licensed_agent": ["licensed_agent"],  # Special flow
    }

    return test_groups.get(command)


TEST_ADMIN_USERNAME = "admin"
TEST_ADMIN_PASSWORD = "qa_test_password_12345"


def _kill_port(port: int) -> None:
    """SIGKILL whatever is listening on a port."""
    try:
        # `lsof` is POSIX-only and absent on Windows (and on minimal Linux
        # images), where it raised FileNotFoundError instead of finding nothing.
        from tools.qa_runner.platform_procs import pids_listening_on

        for pid in pids_listening_on(port) or []:
            try:
                os.kill(int(pid), 9)
            except Exception:
                pass
    except Exception:
        pass


def resolved_qa_home() -> Path:
    """The home directory the harness may treat as its own, honouring CIRIS_HOME.

    Split out from _wipe_dev_data so the DECISION can be tested without running
    the destruction. A test that calls _wipe_dev_data for real also clears
    `<repo>/data`, i.e. it damages the working tree of whoever runs the suite --
    which it duly did the first time I wrote one.

    Falls back to ~/ciris, the product's default, when CIRIS_HOME is unset.
    """
    env_home = os.environ.get("CIRIS_HOME")
    return Path(env_home).expanduser() if env_home else Path.home() / "ciris"


#: How long a logout keeps retrying while the app finishes composing after sign-in.
LOGOUT_SETTLE_S = 45.0
#: Pause between logout passes.
LOGOUT_RETRY_S = 5.0

#: Subdirectories of the QA home a fresh bring-up removes. ``identity/`` goes with
#: ``data/``: keeping the federation seeds while ``data/edge`` is wiped gives the
#: same node key a second transport identity (CIRISEdge#1004), and keeping an
#: Ed25519 seed without its ML-DSA half re-keys the node (pubkey_swap, run
#: 43754658996).
FRESH_HOME_SUBDIRS = ("data", "identity")


class HomeWipeIncomplete(RuntimeError):
    """A fresh bring-up could not remove part of the QA home."""


_WIPE_OUTCOME_RE = re.compile(r"wipeLocalData -> (true|false)")


def _client_wipe_outcome(log_text: str) -> "Optional[tuple[bool, List[str]]]":
    """The client's last factory-reset wipe: (finished, its LocalDataWipe lines), or None if unlogged.

    The desktop client logs ``[LocalDataWipe] <home>: removed N generated entries,
    ok=<bool>`` and ``[onResetSetup] wipeLocalData -> <bool>``. Only the last
    reset in the log counts.
    """
    outcomes = list(_WIPE_OUTCOME_RE.finditer(log_text))
    if not outcomes:
        return None
    last = outcomes[-1]
    start = log_text.rfind("onResetSetup] User initiated device reset", 0, last.start())
    window = log_text[max(start, 0) : last.end()]
    lines = [ln.strip() for ln in window.splitlines() if "[LocalDataWipe]" in ln]
    return last.group(1) == "true", lines


def _newest_client_log_text() -> str:
    """The newest desktop client log's text (one log per launch), or "" if there is none."""
    candidates = sorted(temp_path(".").glob("ciris_desktop_setup.*.log"), key=lambda q: q.stat().st_mtime)
    if not candidates:
        return ""
    try:
        return candidates[-1].read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _wipe_dev_data() -> None:
    """Wipe every data location the CIRIS backend may use, for a clean first run.

    HONOURS CIRIS_HOME. This used to hardcode `Path.home() / "ciris"`, so an
    operator who set CIRIS_HOME to a scratch directory still had their REAL
    ~/ciris/data deleted -- on every single desktop-setup invocation. It is a
    destructive operation aimed at whichever directory the harness assumed,
    rather than the one it was told to use.

    THE WHOLE HOME, NOT HALF OF IT. ``data/`` and ``identity/`` go together
    (FRESH_HOME_SUBDIRS). Wiping one and keeping the other is a home no real
    first run produces, and both 2.22.1 desktop failures came from one: a kept
    Ed25519 seed without its ML-DSA half (Windows, pubkey_swap) and kept seeds
    with a wiped ``data/edge`` (macOS, a second transport identity for one key).
    A directory that is still there after the wipe raises HomeWipeIncomplete:
    every caller runs after killing the app and the node, so a leftover means
    something still holds it, and testing on top of it proves nothing.

    The legacy ``agent_signing.key`` at the home root is preserved, as before.
    """
    home_ciris = resolved_qa_home()
    repo_root = Path(__file__).resolve().parents[4]

    signing_key = home_ciris / "agent_signing.key"
    key_backup = None
    if signing_key.exists():
        key_backup = signing_key.read_bytes()

    targets = [home_ciris / sub for sub in FRESH_HOME_SUBDIRS] + [repo_root / "data"]
    left: List[str] = []
    for target in targets:
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
            if target.exists():
                left.append(str(target))
                continue
            print(f" wiped {target}")
    if left:
        raise HomeWipeIncomplete(
            f"could not remove {', '.join(left)}: something still holds it, so this would not be a fresh home"
        )
    for data_dir in [home_ciris / "data", repo_root / "data"]:
        data_dir.mkdir(parents=True, exist_ok=True)

    # Restore signing key
    if key_backup:
        signing_key.write_bytes(key_backup)
        (repo_root / "data" / "agent_signing.key").write_bytes(key_backup)

    # Rewrite minimal .env so the server doesn't re-enter first-run after setup completes
    env_path = home_ciris / ".env"
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text('CIRIS_CONFIGURED="true"\n', encoding="utf-8")


def _desktop_home(server: "object") -> str:
    """The CIRIS_HOME the desktop app must use: the one the BACKEND is using.

    They have to be the same directory and they were not. `server_manager` does
    `env.setdefault("CIRIS_HOME", project_root)`, so a run that does not export
    CIRIS_HOME puts the backend's home in the REPO CHECKOUT. The desktop app
    inherits no such default and falls back to the product's `~/ciris`.

    Both halves then run, both look healthy, and every file one writes the other
    cannot see. That is what broke the ownership claim: the node minted its
    one-time PIN and wrote `<repo>/claim_pin`, while the app waited on
    `~/ciris/claim_pin`, gave up after 10s, and completed setup with the node
    LEFT UNCLAIMED — reporting success the whole way, because nothing in the
    flow compares the two homes.

    Read from the server object so it cannot drift from what the backend was
    actually given.
    """
    home = getattr(getattr(server, "config", None), "project_root", None)
    return str(os.environ.get("CIRIS_HOME") or home or "")


def _launch_stamp() -> str:
    """UTC timestamp for a per-launch log name: sorts chronologically, never collides."""
    import datetime as _dt

    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%S")


def _desktop_urls(brain_base_url: str) -> "tuple[str, str]":
    """(CIRIS_API_URL, CIRIS_NODE_URL) for the desktop app — BOTH the brain.

    The client splits its calls across two configured addresses: role/services
    from CIRIS_API_URL, and the setup flow plus folded/reachable from
    CIRIS_NODE_URL. Pointed at the real node, `listModels` 404s, because
    /v1/setup is split and the node owns only half of it.

    The agent now serves BOTH halves — its own routes plus anything unmatched
    forwarded to the node (routes/node_proxy.py) — and reports the node's
    folded/reachable in its own health. So the node address IS the brain address:
    one surface, no split, nothing for the client to get wrong.

    Set CIRIS_DESKTOP_NODE_URL to drive a bare node deliberately.
    """
    # Derived from the PRODUCT launcher, not restated here. This helper used
    # to carry its own copy of the rule, and the copy was right while the
    # launcher was wrong (it set only CIRIS_API_URL): the gate went green on all
    # five platforms with an environment no user ever got, and the first real
    # desktop user 404'd on "Add provider". One definition, two callers.
    from ciris_engine.desktop_launcher import desktop_app_env

    api = os.environ.get("CIRIS_DESKTOP_API_URL", "").strip() or brain_base_url
    derived = desktop_app_env(api, base={})
    node = os.environ.get("CIRIS_DESKTOP_NODE_URL", "").strip() or derived["CIRIS_NODE_URL"]
    return api, node


def _find_desktop_jar() -> Optional[Path]:
    """Locate the desktop uber jar.

    The jar is no longer BUILT here — :desktopApp lives in CIRISAI/CIRISClient
    and ships inside the pinned `ciris-client` wheel. Three places it can be,
    newest first, because this runs against three different trees:

      1. ciris_engine/desktop_app/  — where CI vendors it and where the wheel
         packages it (`setup.py` derives the wheel's platform tag from it).
      2. the INSTALLED ciris_client package — what a user who pip-installed has,
         and the only copy present when the repo checkout carries no artifacts.
      3. the legacy gradle output — a stale local build from before the client
         adoption. Last, so it can never shadow a current jar.
    """
    repo_root = Path(__file__).resolve().parents[4]

    search: list[str] = [
        str(repo_root / "ciris_engine" / "desktop_app" / "CIRIS-*.jar"),
    ]

    try:
        import ciris_client

        search.append(str(Path(ciris_client.__file__).parent / "_artifacts" / "CIRIS-*.jar"))
    except ImportError:
        # The jar-free universal wheel is a supported configuration, and so is
        # a checkout with nothing installed. Not an error; just one fewer place.
        pass

    search.append(str(repo_root / "client" / "desktopApp" / "build" / "compose" / "jars" / "CIRIS-*.jar"))

    for pattern in search:
        candidates = sorted(glob.glob(pattern), key=os.path.getmtime, reverse=True)
        if candidates:
            return Path(candidates[0])
    return None


async def _complete_setup(base_url: str, mock_llm: bool, home: str, since: Optional[float] = None) -> bool:
    """Claim the node, then call /v1/setup/complete to create the known-password admin user.

    Mirrors qa_runner.server.APIServerManager._complete_qa_setup: the wizard's
    order, through the one claim implementation (tools/qa_runner/node_claim.py).
    Every node is always claimed; setup refuses an unowned node (409
    node_unclaimed), and an unclaimed boot fails here, closed.
    """
    import httpx

    from tools.qa_runner.node_claim import claim_like_the_wizard

    async with httpx.AsyncClient(timeout=60.0) as client:
        claim = await claim_like_the_wizard(
            client, base_url, [home], TEST_ADMIN_USERNAME, TEST_ADMIN_PASSWORD, since=since
        )
    if not claim.ok:
        print(f" [FAIL] node claim ({claim.step}): {claim.detail}")
        return False
    print(f" [OK] node claimed by {TEST_ADMIN_USERNAME} (PIN from {claim.pin_file})")

    payload: Dict[str, object] = {
        "llm_provider": "mock" if mock_llm else "openai",
        "llm_api_key": "test-key-for-qa",
        "llm_model": "mock-model" if mock_llm else "gpt-4",
        "template_id": "default",
        "enabled_adapters": ["api"],
        "adapter_config": {},
        "admin_username": TEST_ADMIN_USERNAME,
        "admin_password": TEST_ADMIN_PASSWORD,
        "agent_port": int(base_url.rsplit(":", 1)[-1]),
    }
    try:
        r = requests.post(f"{base_url}/v1/setup/complete", json=payload, timeout=30)
        if r.status_code == 200:
            return True
        print(f" [FAIL] /v1/setup/complete: {r.status_code} {r.text[:200]}")
        return False
    except Exception as e:
        print(f" [FAIL] /v1/setup/complete error: {e}")
        return False


ANDROID_PACKAGE = "ai.ciris.mobile.debug"
ANDROID_ACTIVITY = "ai.ciris.mobile.MainActivity"


def _android_sdk_paths() -> Dict[str, Path]:
    """Locate the Android SDK binaries we need."""
    sdk_root = Path(os.environ.get("ANDROID_SDK_ROOT", "")) if os.environ.get("ANDROID_SDK_ROOT") else None
    if not sdk_root or not sdk_root.exists():
        sdk_root = Path.home() / "Android" / "Sdk"
    return {
        "adb": sdk_root / "platform-tools" / "adb",
        "emulator": sdk_root / "emulator" / "emulator",
    }


def _adb(args: List[str], serial: Optional[str] = None, timeout: int = 60) -> subprocess.CompletedProcess:
    """Run an adb command, optionally targeting a specific device serial."""
    paths = _android_sdk_paths()
    cmd: List[str] = [str(paths["adb"])]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _adb_devices(only_ready: bool = True) -> List[str]:
    """Return list of device serials; if only_ready, filter to 'device' state."""
    out = _adb(["devices"]).stdout
    serials: List[str] = []
    for line in out.strip().splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            serial, state = parts[0], parts[1]
            if (not only_ready) or state == "device":
                serials.append(serial)
    return serials


def _pick_emulator_serial(preferred: Optional[str] = None) -> Optional[str]:
    """Pick an emulator serial; prefer the explicit one, else the first emulator-* device."""
    serials = _adb_devices(only_ready=True)
    if preferred and preferred in serials:
        return preferred
    for s in serials:
        if s.startswith("emulator-"):
            return s
    return None


def _wait_for_boot(serial: str, timeout: int = 120) -> bool:
    """Poll until the emulator is fully booted (sys.boot_completed == 1)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = _adb(["shell", "getprop", "sys.boot_completed"], serial=serial, timeout=5)
            if r.stdout.strip() == "1":
                return True
        except Exception:
            pass
        time.sleep(2)
    return False


def _start_emulator(avd: str) -> Optional[subprocess.Popen]:
    """Start the named AVD as a background process. Returns the Popen handle."""
    paths = _android_sdk_paths()
    if not paths["emulator"].exists():
        print(f" [FAIL] emulator binary not found at {paths['emulator']}")
        return None
    cmd = [
        str(paths["emulator"]),
        "-avd",
        avd,
        "-no-snapshot-save",
        "-no-audio",
        "-no-boot-anim",
    ]
    # HEADLESS ON CI. A hosted runner has no GPU and, on the Linux image, only
    # the Xvfb display this workflow starts for the desktop app. Left to
    # autodetect, the emulator negotiates host GPU rendering and spends the whole
    # boot window failing to — it never reaches adb, and the error you get is a
    # timeout that says nothing about graphics. swiftshader_indirect is the
    # software renderer Google documents for exactly this.
    if os.environ.get("CI"):
        cmd += ["-no-window", "-gpu", "swiftshader_indirect"]
    log_path = temp_path("ciris_android_emulator.log")
    log_file = open(log_path, "w")
    print(f"  emulator: starting {avd} (log: {log_path})")
    return subprocess.Popen(cmd, stdout=log_file, stderr=subprocess.STDOUT, start_new_session=True)


def _ensure_emulator(args: argparse.Namespace) -> Optional[str]:
    """Make sure an emulator is up. Returns its adb serial, or None on failure."""
    # Already running?
    serial = _pick_emulator_serial(args.android_device)
    if serial:
        print(f"  emulator already up: {serial}")
        return serial

    # No emulator → boot the requested AVD.
    paths = _android_sdk_paths()
    # A MISSING EMULATOR IS A SETUP PROBLEM, NOT A CRASH. GitHub's ubuntu
    # runners ship the Android SDK but neither the emulator package nor any
    # system image, so this raised a bare FileNotFoundError mid-traceback and
    # the actual cause — one absent binary — had to be read out of a stack.
    if not Path(paths["emulator"]).exists():
        print(f" [FAIL] no emulator binary at {paths['emulator']}")
        print("        The Android SDK is present but the emulator package is not.")
        print("        Install it with:")
        print('          sdkmanager "emulator" "system-images;android-34;google_apis;x86_64"')
        print('          avdmanager create avd -n ciris_qa -k "system-images;android-34;google_apis;x86_64"')
        return None
    list_out = subprocess.run([str(paths["emulator"]), "-list-avds"], capture_output=True, text=True, timeout=10).stdout
    avds = [a.strip() for a in list_out.splitlines() if a.strip()]
    if not avds:
        print(" [FAIL] no AVDs configured — create one with `avdmanager create avd ...`")
        return None
    avd = args.android_avd if args.android_avd in avds else avds[0]
    if avd != args.android_avd:
        print(f" [WARN] AVD '{args.android_avd}' not found, using '{avd}'")

    if _start_emulator(avd) is None:
        return None

    # COLD BOOT TAKES MINUTES, NOT 90 SECONDS.
    #
    # 90s was the deadline and the emulator never made it: "emulator did not
    # appear in adb within 90s" on a run where provisioning had worked and the
    # AVD had genuinely started. A cold x86_64 system image on a hosted runner
    # routinely needs 2-4 minutes before adb sees it — so the gate was reporting
    # a bring-up failure for an emulator that was simply still booting, the same
    # too-short-deadline mistake as the 45s reply assertion.
    deadline = time.time() + int(os.environ.get("CIRIS_QA_EMULATOR_BOOT_SECONDS", "300"))
    while time.time() < deadline:
        serial = _pick_emulator_serial(args.android_device)
        if serial:
            break
        time.sleep(2)
    else:
        print(" [FAIL] emulator did not appear in adb within 90s")
        return None

    print(f"  emulator: {serial} attached, waiting for boot…")
    if not _wait_for_boot(serial, timeout=180):
        print(" [FAIL] emulator never finished booting")
        return None
    print(f"  emulator: {serial} booted")
    return serial


def _find_debug_apk() -> Optional[Path]:
    """Locate the built debug APK.

    GLOB, DO NOT HARDCODE. This named one exact file, carrying the module name
    the shell had before it became `:android` (apps/settings.gradle.kts). Gradle
    emits its artifact under the CURRENT module name, so the finder would have
    missed a perfectly good APK sitting right beside the one it was looking for,
    and reported the build as not-yet-done forever.

    Globbing the debug output directory means the module can be renamed again
    without silently breaking this.
    """
    out = _apps_root() / "android" / "build" / "outputs" / "apk" / "debug"
    apks = sorted(out.glob("*-debug.apk"))
    if not apks:
        return None
    if len(apks) > 1:
        print(f"  note: {len(apks)} debug APKs in {out}; using {apks[0].name}")
    return apks[0]


def _apps_root() -> Path:
    """The gradle root that owns the app shells.

    NOT `client/`. apps/settings.gradle.kts is explicit that the shared client is
    no longer built from source here — it arrives as a published .aar and this
    tree holds only the shells, with `include(":android")`. The APK builder was
    never migrated, so it ran `./gradlew` in a `client/` directory that this
    repo does not contain:

        FileNotFoundError: .../CIRISAgent/client

    on a runner where the emulator had booted and everything else was ready. The
    APK FINDER already pointed at apps/; only the builder was left behind, so the
    two halves of the same file disagreed about where the app comes from.
    """
    return Path(__file__).resolve().parents[4] / "apps"


def _build_debug_apk() -> bool:
    apps_dir = _apps_root()
    gradlew = apps_dir / "gradlew"
    if not gradlew.exists():
        print(f" [FAIL] no gradle wrapper at {gradlew}")
        return False
    print(f"  building debug APK (./gradlew :android:assembleDebug in {apps_dir})…")
    r = subprocess.run(
        ["./gradlew", ":android:assembleDebug"],
        cwd=str(apps_dir),
        capture_output=True,
        text=True,
        timeout=1800,
    )
    if r.returncode != 0:
        print(f" [FAIL] gradle build failed:\n{r.stdout[-3000:]}\n{r.stderr[-2000:]}")
        return False
    return True


async def run_android_up(args: argparse.Namespace) -> int:
    """Bring up an Android emulator running the debug APK in test mode.

    Architectural note: the Android app embeds its own Python backend via
    Chaquopy and PythonRuntimeService, listening on the emulator's
    localhost:8080. Unlike the desktop path, we do NOT start a host-side
    backend — it would never be reachable from the emulator. Instead we
    forward host:8080 → emulator:8080 so the federation walk-test's API
    state checks (POST /v1/auth/login, GET /v1/system/agent-mode) land on
    the device's own backend. Setup wizard runs on the device on first
    boot; if the test environment isn't already configured, the walk-test
    will fail at login — that's a real diagnostic the surface needs to
    expose.

    Steps:
      1. Discover or boot an Android emulator.
      2. Build the debug APK if missing.
      3. Force-stop + install + launch with debug.CIRIS_TEST_MODE=true
         (debug builds also flip BuildConfig.TEST_MODE_ENABLED on).
      4. `adb forward tcp:8091 tcp:9091` — TestAutomationServer.
         `adb forward tcp:8080 tcp:8080` — embedded backend (best-effort).
      5. Poll http://localhost:8091/health for {"status":"ok"}.
    """
    print(" CIRIS android-up")

    # 1. Emulator.
    print("[1/5] Discovering / booting Android emulator…")
    serial = _ensure_emulator(args)
    if not serial:
        return 1

    # Free host ports we plan to forward into the emulator. If a host backend
    # or stale forward is bound to 8080/8091, the new adb forward will fail
    # silently (overwriting the old map) or — worse — collide with a real
    # listener and confuse the walk-test about whose API it's hitting.
    _kill_port(args.port)
    _kill_port(args.desktop_port)
    try:
        _adb(["forward", "--remove", f"tcp:{args.desktop_port}"], serial=serial, timeout=5)
        _adb(["forward", "--remove", f"tcp:{args.port}"], serial=serial, timeout=5)
    except Exception:
        pass

    # 2. APK.
    apk = _find_debug_apk()
    if not apk:
        print("  debug APK missing — building")
        if not _build_debug_apk():
            return 1
        apk = _find_debug_apk()
    if not apk:
        print(" [FAIL] debug APK still missing after build")
        return 1
    print(f"  apk: {apk} ({apk.stat().st_size // (1024 * 1024)} MB)")

    # 3. Install + launch.
    print("[2/5] Installing APK and launching with CIRIS_TEST_MODE=true…")
    _adb(["shell", "am", "force-stop", ANDROID_PACKAGE], serial=serial, timeout=15)
    install = _adb(["install", "-r", str(apk)], serial=serial, timeout=300)
    if "Success" not in install.stdout:
        print(f" [FAIL] install failed:\n{install.stdout}\n{install.stderr}")
        return 1
    print("  install: ok")

    # Debug builds flip TEST_MODE_ENABLED=true automatically; set the prop
    # too in case anyone is testing a release build via adb.
    _adb(["shell", "setprop", "debug.CIRIS_TEST_MODE", "true"], serial=serial, timeout=10)
    _forward_run_kind_android(serial)

    launch = _adb(
        ["shell", "am", "start", "-n", f"{ANDROID_PACKAGE}/{ANDROID_ACTIVITY}", "--es", "CIRIS_TEST_MODE", "true"],
        serial=serial,
        timeout=15,
    )
    if launch.returncode != 0:
        print(f" [FAIL] launch failed: {launch.stderr}")
        return 1
    print("  launch: ok")

    # 4. Port forward host:8091 → device:9091 (test server) AND
    #    host:8080 → device:8080 (embedded backend).
    print("[3/5] Configuring adb port-forwards…")
    forward = _adb(["forward", f"tcp:{args.desktop_port}", "tcp:9091"], serial=serial, timeout=10)
    if forward.returncode != 0:
        print(f" [FAIL] adb forward {args.desktop_port}→9091 failed: {forward.stderr}")
        return 1
    print(f"  forward: host:{args.desktop_port} → {serial}:9091 (test server)")

    forward_api = _adb(["forward", f"tcp:{args.port}", f"tcp:{args.port}"], serial=serial, timeout=10)
    if forward_api.returncode == 0:
        print(f"  forward: host:{args.port} → {serial}:{args.port} (embedded backend)")
    else:
        print(
            f"  ⚠️  adb forward {args.port}→{args.port} failed: {forward_api.stderr.strip()}\n"
            "       backend-state assertions in the walk-test will fail; walk continues."
        )

    # THE NODE'S READ API TOO. On a run-without-AI leg :8080 is meant to go
    # away and :4243 is where the node answers; without this forward the host
    # cannot see it, so the hand-off attribution read "BOTH backends
    # unreachable -- the hand-off did not land" on a device where the node was
    # simply not forwarded (run #34165538262). Best-effort, like 8080: a device
    # that cannot forward it degrades to "not observable", never to a false
    # verdict.
    forward_node = _adb(["forward", "tcp:4243", "tcp:4243"], serial=serial, timeout=10)
    if forward_node.returncode == 0:
        print(f"  forward: host:4243 -> {serial}:4243 (node read API, run-without-AI)")
    else:
        print(
            f"  [WARN] adb forward 4243->4243 failed: {forward_node.stderr.strip()} -- node not observable from the host"
        )

    # 5. Poll /health.
    print("[4/5] Waiting for AndroidTestAutomationServer to come up…")
    server_url = f"http://localhost:{args.desktop_port}"
    deadline = time.time() + 90
    healthy = False
    last_payload: dict = {}
    while time.time() < deadline:
        try:
            r = requests.get(f"{server_url}/health", timeout=2)
            payload = r.json() if r.status_code == 200 else {}
            # ASSERT WHAT THE NEXT STEP REQUIRES, not something weaker.
            # This accepted status=="ok" alone while run_desktop_tests demands
            # testMode as well, so bring-up reported "[OK] reachable" and the
            # very next line failed on the same URL. A precondition that is
            # looser than its consumer's is not a check, it is a false green.
            if payload.get("status") == "ok" and payload.get("testMode", False):
                healthy = True
                break
            if payload.get("status") == "ok":
                last_payload = payload
        except Exception:
            pass
        time.sleep(2)
    if not healthy:
        if last_payload:
            print(
                f"  ⚠️  /health IS up but never reported testMode: {last_payload}\n"
                "       The app is running WITHOUT test mode, so the automation cannot drive\n"
                "       it. A debug build should set BuildConfig.TEST_MODE_ENABLED itself;\n"
                "       confirm with: adb logcat -d | grep -i testmode"
            )
        else:
            print(
                "  ⚠️  /health did not respond within 90s — the test server may not have started.\n"
                "       Common causes: BuildConfig.TEST_MODE_ENABLED is false on this build, or the app\n"
                "       crashed during init. Inspect with: adb logcat -d *:E"
            )
        return 1
    print(f" [OK] AndroidTestAutomationServer reachable at {server_url}")

    # Best-effort: wait for the device's embedded Python backend too. The
    # mode-change flow in the walk-test depends on it; if it's still booting,
    # the walk will degrade to UI-only assertions.
    print("[5/5] Best-effort wait on embedded Python backend…")
    backend_ok = False
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            r = requests.get(f"http://localhost:{args.port}/v1/system/health", timeout=2)
            if r.status_code in (200, 401, 403):
                backend_ok = True
                break
        except Exception:
            pass
        time.sleep(2)
    if backend_ok:
        print(f" [OK] embedded backend reachable at http://localhost:{args.port}")
    else:
        print(
            f"  ⚠️  embedded backend not yet ready at http://localhost:{args.port};\n"
            "       walk will proceed but mode-change API assertions may fail."
        )

    # Stash serial for teardown.
    args._android_serial = serial  # type: ignore[attr-defined]
    return 0


def _android_teardown(args: argparse.Namespace, keep_open: bool) -> None:
    """Best-effort: remove the adb forwards and (optionally) force-stop the app."""
    serial = getattr(args, "_android_serial", None)
    if not serial:
        return
    for host_port in (args.desktop_port, args.port):
        try:
            _adb(["forward", "--remove", f"tcp:{host_port}"], serial=serial, timeout=5)
        except Exception:
            pass
    if not keep_open:
        try:
            _adb(["shell", "am", "force-stop", ANDROID_PACKAGE], serial=serial, timeout=10)
        except Exception:
            pass


#: Loopback spellings to try, in order. BOTH, because they are not the same host.
#:
#: The Windows leg of nightly 34596459034 failed with "desktop test server didn't
#: come up within 60s" while the app's own log said
#: `[TestAutomation] Server started on http://localhost:9091` and the UI had
#: already reached the Setup screen. The app was fine; the probe could not reach
#: it. On Windows `localhost` resolves to ::1 before 127.0.0.1, and a server bound
#: to one of those is unreachable at the other -- so a single spelling turns a
#: reachability question into a false "the app never started".
_LOOPBACKS = ("127.0.0.1", "localhost")


def _await_desktop_test_server(
    proc: "subprocess.Popen[bytes]",
    log_path: Path,
    port: int,
    budget_s: float = 90.0,
) -> Optional[str]:
    """Wait for the desktop app's TestAutomationServer. On failure, SAY WHY.

    Returns the base URL that answered, or None.

    THE FAILURE MESSAGE IS THE POINT. The old version of this loop printed
    "didn't come up within 60s" and returned, which is three different faults
    wearing one sentence:

      * the JVM died          -> exit code and the tail of its log say so
      * the JVM is still starting -> it is alive, and the budget was too short
      * the JVM is serving, we cannot reach it -> its log says "Server started"
        and something else holds the port, or we probed the wrong loopback

    Only the first two are "didn't come up". The third is what actually happened
    on Windows, and reporting it as a startup failure sent three downstream legs
    looking for product defects that were not there (CIRISAgent#1172).
    """
    t0 = time.time()
    deadline = t0 + budget_s
    first_byte_s: Optional[float] = None
    while time.time() < deadline:
        if first_byte_s is None and _log_size(log_path) > 0:
            first_byte_s = time.time() - t0
        if proc.poll() is not None:
            break  # dead: no point waiting out the budget
        for host in _LOOPBACKS:
            base = f"http://{host}:{port}"
            try:
                if requests.get(f"{base}/health", timeout=2).status_code == 200:
                    print(f" [OK] desktop test server up at {base}")
                    return base
            except Exception:  # noqa: BLE001 -- not up yet is the normal case
                pass
        time.sleep(1)

    # ---- it did not answer: establish WHICH fault this is -------------------
    rc = proc.poll()
    alive = rc is None
    try:
        tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        tail = []
    started = any("TestAutomation" in line and "Server started" in line for line in tail)
    log_bytes = _log_size(log_path)
    if first_byte_s is None and log_bytes > 0:
        first_byte_s = time.time() - t0

    print(f" [FAIL] desktop test server not reachable within {budget_s:.0f}s")
    print(f"     jvm: {'ALIVE' if alive else f'EXITED rc={rc}'}")
    print(f"     its log says the server started: {'YES' if started else 'no'}")
    print(f"     log bytes: {log_bytes}")
    print(f"     time to first byte: {f'{first_byte_s:.1f}s' if first_byte_s is not None else 'never'}")
    # A LIVE JVM THAT HAS NOT SERVED: capture where it is stuck BEFORE anyone
    # kills it. Both launch paths call this function first, so dumping here
    # puts the stacks on disk ahead of _kill_desktop_app in either one.
    if alive and not started:
        _dump_jvm_threads(proc, log_path)
    if started and alive:
        print("     => REACHABILITY, not startup: the app is serving and we could not")
        print(f"        reach it on any of {list(_LOOPBACKS)}. Firewall, or a bound")
        print("        interface we did not try. NOT a client or product fault.")
    elif alive and log_bytes == 0:
        # Main.kt prints on entry; a JVM that is alive yet has written NOTHING
        # in the whole budget is wedged before that line (AWT/Taskbar init on
        # Windows is the first suspect), which no larger budget would cure.
        print("     => JVM hung before main's first output (not slow startup) -- see thread dump")
    elif alive:
        print("     => still starting when the budget expired: raise it, do not")
        print("        read this as a product failure.")
    else:
        print("     => the app exited; the tail below is why.")
    try:
        from tools.qa_runner.platform_procs import pids_listening_on

        holders = pids_listening_on(port)
        if holders is None:
            verdict = "(could not tell)"
        elif not holders:
            verdict = "free (lookup ran, no listener)"
        else:
            verdict = str(holders)
        print(f"     pids listening on {port}: {verdict}")
    except Exception:  # noqa: BLE001
        pass
    print(f"     inspect: {log_path}")
    for line in tail[-25:]:
        print(f"     | {line[:200]}")
    return None


def _log_size(log_path: Path) -> int:
    """Bytes in the app's log so far; 0 when it is missing or unreadable."""
    try:
        return log_path.stat().st_size
    except OSError:
        return 0


#: jcmd attaches to the target and walks every thread; a wedged JVM can take a
#: while to answer, but a diagnosis must never hold the run hostage.
_JCMD_TIMEOUT_S = 15.0


def _find_jcmd() -> Optional[str]:
    """jcmd from JAVA_HOME/bin (the JDK CI set up), else PATH."""
    import shutil

    exe = "jcmd.exe" if sys.platform == "win32" else "jcmd"
    java_home = os.environ.get("JAVA_HOME", "").strip()
    if java_home:
        candidate = Path(java_home) / "bin" / exe
        if candidate.is_file():
            return str(candidate)
    return shutil.which("jcmd")


def _jstack_path(log_path: Path) -> Path:
    """Thread-dump file paired with a launch log, in the same temp dir.

    ``ciris_desktop_setup.<stamp>.log`` -> ``ciris_desktop_setup.<stamp>.jstack.txt``,
    so the CI collectors' ``ciris_desktop*.jstack.txt`` glob carries it out.
    """
    return log_path.with_name(f"{log_path.stem}.jstack.txt")


def _dump_jvm_threads(proc: "subprocess.Popen[bytes]", log_path: Path) -> Optional[Path]:
    """``jcmd <pid> Thread.print`` into a file next to the log. Never raises.

    A JVM that is alive but has not served is stuck somewhere, and once it is
    killed the only evidence of where is gone. Returns the dump path, or None
    when no usable dump was taken (no jcmd, attach failed, timeout).
    """
    try:
        jcmd = _find_jcmd()
        if not jcmd:
            print("     thread dump: skipped (no jcmd on JAVA_HOME/bin or PATH)")
            return None
        out_path = _jstack_path(log_path)
        r = subprocess.run(
            [jcmd, str(proc.pid), "Thread.print"],
            capture_output=True,
            text=True,
            timeout=_JCMD_TIMEOUT_S,
        )
        body = (r.stdout or "") + (f"\n--- stderr ---\n{r.stderr}" if r.stderr else "")
        out_path.write_text(f"# {jcmd} {proc.pid} Thread.print -> rc={r.returncode}\n{body}", encoding="utf-8")
        if r.returncode != 0:
            first = (r.stderr or r.stdout or "").strip().splitlines()[:1]
            print(
                f"     thread dump: jcmd rc={r.returncode} ({first[0][:160] if first else 'no output'}) -> {out_path}"
            )
            return None
        print(f"     thread dump: {out_path}")
        return out_path
    except subprocess.TimeoutExpired:
        print(f"     thread dump: jcmd did not answer within {_JCMD_TIMEOUT_S:.0f}s; skipped")
    except Exception as exc:  # noqa: BLE001 -- a diagnosis must never fail the run
        print(f"     thread dump: failed ({type(exc).__name__}: {exc})")
    return None


def _kill_desktop_app(proc: "subprocess.Popen[bytes]") -> None:
    """Stop an app we launched and are about to give up on.

    The old failure path left it running. The next leg then launched a SECOND
    app against the same home and the same test port, so its failures were
    races against our own orphan rather than anything the product did
    (CIRISAgent#1172).
    """
    if proc.poll() is not None:
        return
    try:
        proc.kill()
        proc.wait(timeout=10)
        print("     (stopped the app we gave up on, so the next leg starts clean)")
    except Exception as exc:  # noqa: BLE001
        print(f"     (could not stop the app: {exc})")


async def run_desktop_up(args: argparse.Namespace) -> int:
    """End-to-end: wipe → start backend in first-run → setup → launch desktop → login.

    Leaves backend + desktop running so a human (or agent) can drive the UI.
    This is the canonical repeatable path for getting a clean, logged-in
    desktop app up.
    """
    from .server_manager import ServerConfig, ServerManager

    print(" CIRIS desktop-up")

    # 1. Clean slate
    print("[1/5] Stopping anything on 8080/8091 and wiping dev data...")
    _kill_port(args.port)
    _kill_port(args.desktop_port)
    from tools.qa_runner.platform_procs import desktop_process_pattern, kill_processes_matching

    kill_processes_matching(desktop_process_pattern())
    # CIRIS-linux handled by desktop_process_pattern() above; pkill is POSIX-only.
    # THE APP'S CHILDREN OUTLIVE THE APP. On a no-AI session ciris-client 0.5.209
    # resolves :4243, finds the exec'd node not yet bound, and launches a
    # ciris-server of its own ("Launching local ciris-server node..."); its revive
    # loop keeps doing so. Killing the JVM by name leaves that child alive, and on
    # Linux one booted at 12:08:12, eight seconds before our with-AI agent, which
    # then died on "Edge transport ports are held by another process" (run
    # #34223901074). Kill the node processes AFTER the app that spawns them, then
    # prove the ports free by binding -- the same authority the workflow's
    # teardown uses, because an absent process listing is not evidence.
    for pat in ("ciris_server", "ciris-server"):
        kill_processes_matching(pat)
    import subprocess as _sp

    _free = _sp.run(
        [
            sys.executable,
            "tools/dev/free_ports.py",
            "4242",
            "4243",
            str(args.port),
            "--timeout",
            "30",
            "--label",
            "bring-up",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(Path(__file__).resolve().parents[4]),
    )
    print(_free.stdout.rstrip() or "  bring-up: free_ports produced no output")
    if _free.returncode != 0:
        print(" [FAIL] ports still held after the bring-up kill; the backend would fail Edge init")
        return 1
    time.sleep(1)
    try:
        _wipe_dev_data()
    except HomeWipeIncomplete as exc:
        print(f" [FAIL] {exc}")
        return 1

    # 2. Start backend in first-run mode
    # CIRIS_TESTING_MODE relaxes the setup validator that otherwise rejects 'admin'
    os.environ["CIRIS_TESTING_MODE"] = "true"
    print("[2/5] Starting backend (first-run mode, CIRIS_TESTING_MODE=true)...")
    cfg = ServerConfig(
        port=args.port,
        mock_llm=args.mock_llm,
        wipe_data=False,  # we already did it
        run_home=True,
        first_run_mode=True,
        startup_timeout=args.timeout,
    )
    server = ServerManager(cfg)
    launched_at = time.time()
    status = server.start()
    if not status.running:
        print(f" [FAIL] backend failed: {status.error}")
        return 1

    # 3. Complete setup
    print("[3/5] Claiming the node, then completing setup via /v1/setup/complete...")
    if not await _complete_setup(server.base_url, args.mock_llm, _desktop_home(server), since=launched_at):
        server.stop()
        return 1
    # Username only. The password is a fixed constant in this file
    # (TEST_ADMIN_PASSWORD) and anyone who needs it reads it there. Echoing it
    # puts a working credential into CI logs, terminal scrollback, and every
    # transcript of a QA session, for no information the reader lacks.
    print(f" [OK] admin created: {TEST_ADMIN_USERNAME} (password: see TEST_ADMIN_PASSWORD)")

    # Restart backend without CIRIS_FORCE_FIRST_RUN so /v1/setup/status
    # returns is_first_run=false and the desktop goes to the Login screen,
    # not the Setup wizard.
    print(" restarting backend in configured mode...")
    server.stop()
    cfg2 = ServerConfig(
        port=args.port,
        mock_llm=args.mock_llm,
        wipe_data=False,
        run_home=True,  # same home, same run: the re-announce keeps the end
        first_run_mode=False,
        startup_timeout=args.timeout,
    )
    server = ServerManager(cfg2)
    status = server.start()
    if not status.running:
        print(f" [FAIL] backend restart failed: {status.error}")
        return 1

    # 4. Launch desktop app
    if not args.no_desktop:
        print("[4/5] Launching desktop app (CIRIS_TEST_MODE=true)...")
        jar = _find_desktop_jar()
        if not jar:
            print(
                " [FAIL] No desktop jar found. It ships in the ciris-client wheel now, not gradle.\n"
                "        Install the pinned client, or vendor it with\n"
                "        tools/dev/vendor_desktop_jar.py <wheel-dir> ciris_engine/desktop_app"
            )
            server.stop()
            return 1
        env = os.environ.copy()
        env["CIRIS_TEST_MODE"] = "true"
        env["CIRIS_TEST_PORT"] = str(args.desktop_port)
        env["CIRIS_API_URL"], env["CIRIS_NODE_URL"] = _desktop_urls(server.base_url)
        # SAME HOME AS THE BACKEND, or the app cannot see the files the node writes.
        if _home := _desktop_home(server):
            env["CIRIS_HOME"] = _home
        log_path = temp_path(f"ciris_desktop_up.{_launch_stamp()}.log")
        with open(log_path, "w") as log:
            proc = subprocess.Popen(
                ["java", "-jar", str(jar)],
                stdout=log,
                stderr=subprocess.STDOUT,
                env=env,
                start_new_session=True,
            )
        print(f"  logs: {log_path}")

        reached = _await_desktop_test_server(proc, Path(log_path), args.desktop_port)
        # Lenient by design HERE: this command drives the UI next, and a late
        # server still works. The diagnosis above prints either way.
        server_url = reached or f"http://localhost:{args.desktop_port}"
        if reached is None:
            print(" [WARN] continuing anyway — the UI steps below will say if it never arrived")

        # 5. Log in via the UI
        print("[5/5] Logging in via UI...")
        helper = DesktopAppHelper(DesktopAppConfig(server_url=server_url))
        await helper.start()
        try:
            await helper.wait_for_screen("Login", timeout=60000)
            await helper.input_text("input_username", TEST_ADMIN_USERNAME)
            await helper.input_text("input_password", TEST_ADMIN_PASSWORD)
            await helper.click("btn_login_submit")
            # Any post-login screen is success
            deadline = time.time() + 30
            while time.time() < deadline:
                s = await helper.get_screen()
                if s and s != "Login":
                    print(f" [OK] logged in → {s}")
                    break
                await asyncio.sleep(0.5)
            else:
                print(" [WARN] still on Login after 30s")
        finally:
            await helper.stop()
    else:
        print("[4/5] Skipping desktop launch (--no-desktop)")

    print()
    print(f"[OK] Ready. Backend: {server.base_url} Desktop test server: http://localhost:{args.desktop_port}")
    # Username only — see the note at the admin-created line above.
    print(f"   Admin: {TEST_ADMIN_USERNAME} (password: see TEST_ADMIN_PASSWORD)")
    _hint = (
        "taskkill /F /IM CIRIS-windows.exe"
        if sys.platform == "win32"
        else "pkill -9 -f 'CIRIS-(macos|linux)|main.py --adapter api'"
    )
    print(f"   Processes left running — kill with: {_hint}")
    return 0


async def run_desktop_first_run_up(args: argparse.Namespace) -> int:
    """Bring-up for the SETUP WIZARD test: wipe → backend in FIRST-RUN mode →
    launch desktop JAR with CIRIS_TEST_MODE=true.

    Unlike run_desktop_up, setup is NOT completed via /v1/setup/complete and
    the backend is NOT restarted in configured mode — the whole point is to
    leave the desktop app sitting on the Setup wizard so
    test_setup_wizard_flow can drive it through the UI.
    """
    from .server_manager import ServerConfig, ServerManager

    print(" CIRIS desktop first-run bring-up (setup wizard)")

    # 1. Clean slate
    print("[1/3] Stopping anything on 8080/8091 and wiping dev data...")
    _kill_port(args.port)
    _kill_port(args.desktop_port)
    from tools.qa_runner.platform_procs import desktop_process_pattern, kill_processes_matching

    kill_processes_matching(desktop_process_pattern())
    # CIRIS-linux handled by desktop_process_pattern() above; pkill is POSIX-only.
    # THE APP'S CHILDREN OUTLIVE THE APP. On a no-AI session ciris-client 0.5.209
    # resolves :4243, finds the exec'd node not yet bound, and launches a
    # ciris-server of its own ("Launching local ciris-server node..."); its revive
    # loop keeps doing so. Killing the JVM by name leaves that child alive, and on
    # Linux one booted at 12:08:12, eight seconds before our with-AI agent, which
    # then died on "Edge transport ports are held by another process" (run
    # #34223901074). Kill the node processes AFTER the app that spawns them, then
    # prove the ports free by binding -- the same authority the workflow's
    # teardown uses, because an absent process listing is not evidence.
    for pat in ("ciris_server", "ciris-server"):
        kill_processes_matching(pat)
    import subprocess as _sp

    _free = _sp.run(
        [
            sys.executable,
            "tools/dev/free_ports.py",
            "4242",
            "4243",
            str(args.port),
            "--timeout",
            "30",
            "--label",
            "bring-up",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(Path(__file__).resolve().parents[4]),
    )
    print(_free.stdout.rstrip() or "  bring-up: free_ports produced no output")
    if _free.returncode != 0:
        print(" [FAIL] ports still held after the bring-up kill; the backend would fail Edge init")
        return 1
    time.sleep(1)
    try:
        _wipe_dev_data()
    except HomeWipeIncomplete as exc:
        print(f" [FAIL] {exc}")
        return 1
    # _wipe_dev_data rewrites ~/ciris/.env with CIRIS_CONFIGURED="true" (for
    # the configured-mode path). First-run must NOT see it — remove it so the
    # backend's setup probe reports first_run and the desktop routes to the
    # Setup wizard. (CIRIS_FORCE_FIRST_RUN=1 is also set by ServerManager.)
    stale_env = Path.home() / "ciris" / ".env"
    if stale_env.exists():
        stale_env.unlink()

    # 2. Start backend in first-run mode and LEAVE it there.
    # CIRIS_TESTING_MODE relaxes the setup validator that otherwise rejects 'admin'.
    os.environ["CIRIS_TESTING_MODE"] = "true"
    print("[2/3] Starting backend (first-run mode, CIRIS_TESTING_MODE=true)...")
    cfg = ServerConfig(
        port=args.port,
        mock_llm=args.mock_llm,
        wipe_data=False,  # we already did it
        run_home=True,
        first_run_mode=True,
        startup_timeout=args.timeout,
    )
    server = ServerManager(cfg)
    status = server.start()
    if not status.running:
        print(f" [FAIL] backend failed: {status.error}")
        return 1

    # 3. Launch desktop app with the test-automation server enabled.
    print("[3/3] Launching desktop app (CIRIS_TEST_MODE=true)...")
    jar = _find_desktop_jar()
    if not jar:
        print(
            " [FAIL] No desktop jar found. It ships in the ciris-client wheel now, not gradle.\n"
            "        Install the pinned client, or vendor it with\n"
            "        tools/dev/vendor_desktop_jar.py <wheel-dir> ciris_engine/desktop_app"
        )
        server.stop()
        return 1
    env = os.environ.copy()
    env["CIRIS_TEST_MODE"] = "true"
    env["CIRIS_TEST_PORT"] = str(args.desktop_port)
    env["CIRIS_API_URL"], env["CIRIS_NODE_URL"] = _desktop_urls(server.base_url)
    # SAME HOME AS THE BACKEND, or the app cannot see the files the node writes
    # (the claim PIN in particular).
    if _home := _desktop_home(server):
        env["CIRIS_HOME"] = _home
    # ONE FILE PER LAUNCH. The gate launches the desktop app several times in a
    # job (no-AI setup, no-AI login, reset, with-AI setup, ...), and a fixed name
    # opened "w" meant the artifact carried only the LAST session's client log.
    # The no-AI hand-off -- the one session whose client behaviour we most needed
    # to read -- was overwritten by the with-AI pass every time, and a diagnosis
    # of "the client kept polling :8080 after the hand-off" was in fact read
    # from the with-AI client polling a backend that had died on a port collision
    # (run #34147279506; corrected on CIRISClient#43). The collector globs
    # ciris_desktop*.log, so a timestamped name is picked up with no other change.
    log_path = temp_path(f"ciris_desktop_setup.{_launch_stamp()}.log")
    with open(log_path, "w") as log:
        proc = subprocess.Popen(
            ["java", "-jar", str(jar)],
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
    print(f"  logs: {log_path}")

    server_url = _await_desktop_test_server(proc, Path(log_path), args.desktop_port)
    if server_url is None:
        _kill_desktop_app(proc)
        return 1

    print(f"[OK] First-run stack ready. Backend: {server.base_url} (first-run) Desktop: {server_url}")
    return 0


_IOS_IPROXY_PROCS: List[subprocess.Popen] = []


def _kill_iproxy_children() -> None:
    """Tear down every iproxy process spawned by run_ios_up().

    Idempotent — atexit may invoke this twice on abnormal exit paths.
    """
    while _IOS_IPROXY_PROCS:
        p = _IOS_IPROXY_PROCS.pop()
        try:
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
        except Exception:
            pass


#: How long to wait for a rendered reply. Must EXCEED the agent's own
#: `interaction_timeout` (APIAdapterConfig, 110s), because until interact returns
#: the client has nothing to render and a shorter deadline measures our patience
#: rather than the product. Set from CIRIS_QA_RESPONSE_DEADLINE for a slow host.
RESPONSE_DEADLINE_SECONDS = int(os.environ.get("CIRIS_QA_RESPONSE_DEADLINE", "150"))


_LOCALIZED_DIR = Path(__file__).resolve().parents[4] / "ciris_engine" / "data" / "localized"
_FAILURE_NOTICES_CACHE: Optional[Dict[str, str]] = None


def _task_failure_notices() -> Dict[str, str]:
    """Every text the agent posts when a task FAILED, in every locale: text -> its key.

    WorkProcessor._notify_task_failed sends ``agent.error_generic`` (or a provider-specific
    ``agent.error_llm_*``) through the communication bus as an ordinary agent message, so in
    /v1/agent/history it is message_type "agent", exactly like an answer. Without this list the
    gate read "I encountered an issue processing your request" as the agent answering.
    """
    global _FAILURE_NOTICES_CACHE
    if _FAILURE_NOTICES_CACHE is None:
        notices: Dict[str, str] = {}
        for f in sorted(_LOCALIZED_DIR.glob("*.json")):
            try:
                agent = json.loads(f.read_text(encoding="utf-8")).get("agent", {})
            except (OSError, ValueError, AttributeError):
                continue
            if not isinstance(agent, dict):
                continue
            for key, text in agent.items():
                if key.startswith("error_") and isinstance(text, str) and text.strip():
                    notices[text.strip()] = f"agent.{key} ({f.stem})"
        _FAILURE_NOTICES_CACHE = notices
    return _FAILURE_NOTICES_CACHE


def _failure_notice_key(content: str) -> Optional[str]:
    """The locale key when ``content`` is one of the agent's task-failed notices, else None."""
    return _task_failure_notices().get((content or "").strip())


def _is_new_agent_reply(msg: dict, baseline_ids: set, sent: str) -> bool:
    """Is this history row a NEW answer from the agent to the message we sent?

    Every clause closes a way this went green while the product was silent or
    broken:

      * NEW — absent from the pre-send baseline. Any agent row from an earlier
        interaction would otherwise satisfy "an agent replied".
      * message_type == "agent", NOT `is_agent`. routes/agent.py sets
        `is_agent = True` for message_type "system" AND "error" deliberately,
        so the agent does not re-observe its own notifications. Keying on
        is_agent accepts the error text emitted when processing FAILED as
        proof that it succeeded — green exactly when the product broke.
      * non-empty, and not the echo of what we sent.
      * not a task-failed notice ("I encountered an issue processing your request"): that is
        posted as message_type "agent" too, and is the product failing, not answering.
    """
    if msg.get("id") in baseline_ids:
        return False
    if msg.get("message_type") != "agent":
        return False
    content = (msg.get("content") or "").strip()
    return bool(content) and content != sent and _failure_notice_key(content) is None


def qa_log_dir() -> Path:
    """Where bring-up writes everything it learns, so CI can upload it.

    A FAILURE YOU CANNOT DIAGNOSE FROM THE ARTIFACT COSTS MORE THAN THE FAILURE.
    Every truncated `stderr[:200]` in a CI log is a round trip: someone re-runs
    the job with more logging to find out what the first run already knew. So the
    full stdout/stderr of every command lands in a file here, and the console
    keeps the short form for readability.

    Overridable with CIRIS_QA_LOG_DIR so the workflow can point it somewhere it
    already uploads.
    """
    d = Path(os.environ.get("CIRIS_QA_LOG_DIR") or (Path(tempfile.gettempdir()) / "ciris-qa-logs"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def _record(name: str, proc: subprocess.CompletedProcess, cmd: Optional[List[str]] = None) -> Path:
    """Persist a command's full result and return the file written."""
    path = qa_log_dir() / f"{name}.log"
    try:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"$ {' '.join(cmd or getattr(proc, 'args', []) or [name])}\n")
            fh.write(f"# returncode={proc.returncode}\n")
            if proc.stdout:
                fh.write("--- stdout ---\n" + str(proc.stdout) + "\n")
            if proc.stderr:
                fh.write("--- stderr ---\n" + str(proc.stderr) + "\n")
            fh.write("\n")
    except OSError:
        pass
    return path


def _fail(step: str, proc: Optional[subprocess.CompletedProcess] = None, hint: str = "") -> None:
    """One shape for every failure: what broke, the real error, where the rest is.

    Prints a TAIL of stderr rather than a fixed-width slice — the useful part of
    a toolchain error is almost always at the end, and `[:200]` reliably cuts it
    off mid-sentence.
    """
    print(f" [FAIL] {step}")
    if proc is not None:
        err = (proc.stderr or proc.stdout or "").strip()
        if err:
            tail = err.splitlines()[-6:]
            for line in tail:
                print(f"        {line[:220]}")
        print(f"        rc={proc.returncode}")
    if hint:
        for line in hint.splitlines():
            print(f"        {line}")
    print(f"        full output: {qa_log_dir()}")


def _ios_startup_state(udid: str, bundle_id: str) -> str:
    """One-line summary of how far the app has got, for the wait's progress lines.

    The app writes into Documents/ciris inside its data container, so the
    presence of a data dir, a database and log files is a coarse but honest
    progress bar for a startup that otherwise reports nothing until its HTTP
    server binds. "no container yet" and "logs but no db" are different failures
    and used to look identical from outside.
    """
    box = _simctl(["get_app_container", udid, bundle_id, "data"], timeout=30)
    root = (box.stdout or "").strip().splitlines()
    if not root or not root[0].startswith("/"):
        return "container=<none>"
    base = Path(root[0]) / "Documents" / "ciris"
    if not base.exists():
        return "container=ok ciris=<not created>"
    bits = []
    for name, pattern in (("logs", "logs/*.log"), ("db", "data/*.db")):
        hits = sorted(base.glob(pattern))
        bits.append(f"{name}={len(hits)}")
    newest = max((f.stat().st_mtime for f in base.rglob("*") if f.is_file()), default=0)
    age = f"{time.time() - newest:.0f}s" if newest else "n/a"
    return f"container=ok {' '.join(bits)} last-write={age}-ago"


def _ios_diagnostics(udid: str, bundle_id: str, process_name: str = "iosApp") -> None:
    """Dump everything that explains an iOS bring-up failure, to files.

    Collected on the FAILURE PATH ONLY, because `log show` is slow and large. The
    set is chosen from what actually gets asked when a simulator run misbehaves:
    is the device really booted, did the app install, did it launch, and what did
    it say on the way down.
    """
    print("  collecting iOS diagnostics…")
    probes = [
        ("ios-devices", ["xcrun", "simctl", "list", "devices"]),
        ("ios-listapps", ["xcrun", "simctl", "listapps", udid]),
        ("ios-container", ["xcrun", "simctl", "get_app_container", udid, bundle_id, "data"]),
        # The app's own os_log output — the only place a Swift/Kotlin crash or a
        # "test server refused to bind" message appears.
        #
        # MATCH THE EXECUTABLE, NOT A BUNDLE-ID FRAGMENT. launchd names the process
        # by its binary -- "Successfully spawned iosApp[27615]" -- while the
        # bundle id is ai.ciris.mobile. The old predicate took the last id
        # segment, "mobile", which matched Apple's mobileassetd and not one line
        # from our app: run 33706020778 produced 7 "hits", all asset-daemon
        # noise, and zero of the NSLog("[TestAutomation.ios] ...") lines that
        # say whether the server bound. And 3m from the failure point missed
        # the launch itself; the bring-up budget alone is 120s.
        (
            "ios-oslog",
            [
                "xcrun",
                "simctl",
                "spawn",
                udid,
                "log",
                "show",
                "--last",
                "10m",
                "--style",
                "syslog",
                "--predicate",
                f'process == "{process_name}" OR subsystem CONTAINS "{bundle_id}"',
            ],
        ),
    ]
    for name, cmd in probes:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            _record(name, proc, cmd)
            print(f"    {name}: rc={proc.returncode} -> {qa_log_dir() / (name + '.log')}")
        except Exception as exc:  # noqa: BLE001
            print(f"    {name}: could not collect ({type(exc).__name__})")

    # THE APP'S OWN LOGS, which os_log does not carry. The Python runtime writes
    # into Documents/ciris/logs inside the data container, and that is where a
    # startup that stalls mid-initialisation says WHY — os_log only shows that
    # the process is alive. Without these, a bring-up failure is diagnosable
    # only down to "it did not answer".
    try:
        # WHAT WAS EMBEDDED. The .fwork redirects in lib-dynload point at
        # Frameworks/<module>.framework/<module> inside the .app; if the build
        # phase embedded nothing, every stdlib C extension import dies with
        # "no such file". Listing the directory turns that from a Python
        # traceback into a one-line build fact.
        app_box = _simctl(["get_app_container", udid, bundle_id, "app"], timeout=60)
        app_root = (app_box.stdout or "").strip().splitlines()
        if app_root and app_root[0].startswith("/"):
            fw_dir = Path(app_root[0]) / "Frameworks"
            names = sorted(p.name for p in fw_dir.iterdir()) if fw_dir.is_dir() else []
            (qa_log_dir() / "ios-app-frameworks.txt").write_text("\n".join(names) + "\n", encoding="utf-8")
            ext = [
                n
                for n in names
                if n.endswith(".framework")
                and n not in ("shared.framework", "CIRISVerify.framework", "Python.framework")
            ]
            print(
                f"    app Frameworks/: {len(names)} entries, {len(ext)} Python extension framework(s); "
                f"_struct.framework {'present' if '_struct.framework' in names else 'MISSING'}"
            )
        box = _simctl(["get_app_container", udid, bundle_id, "data"], timeout=60)
        root = (box.stdout or "").strip().splitlines()
        base = Path(root[0]) / "Documents" / "ciris" if root and root[0].startswith("/") else None
        if base and base.exists():
            dest = qa_log_dir() / "ios-app-logs"
            dest.mkdir(parents=True, exist_ok=True)
            copied = 0
            for f in sorted(base.rglob("*.log")) + sorted(base.rglob("*.txt")):
                if f.is_file():
                    shutil.copy2(f, dest / f.name)
                    copied += 1
            # The embedded interpreter writes its OWN failure report one level up,
            # Documents/python_error.log -- the full traceback of why kmp_main did
            # not start. Documents/ciris/ is where the ENGINE logs; when the engine
            # never imported, that directory says nothing and this file says all.
            for f in sorted(base.parent.glob("*.log")):
                if f.is_file():
                    shutil.copy2(f, dest / f.name)
                    copied += 1
            print(f"    ios-app-logs: {copied} file(s) -> {dest}")
            # Surface the newest incident inline: the artifact is for later, but
            # the reason should be readable in the job log without a download.
            incidents = sorted(base.rglob("incidents_latest.log"))
            if incidents:
                tail = incidents[0].read_text(encoding="utf-8", errors="replace").splitlines()[-25:]
                print(f"    --- {incidents[0].name} (last {len(tail)} lines) ---")
                for line in tail:
                    print(f"      {line[:160]}")
        else:
            print("    ios-app-logs: no Documents/ciris in the container — the app " "had not started writing yet")
    except Exception as exc:  # noqa: BLE001
        print(f"    ios-app-logs: could not collect ({type(exc).__name__}: {exc})")


def _host_listener(port: int) -> Optional[str]:
    """Who is LISTENING on this host port, or None if nothing is or we cannot tell.

    Delegates to platform_procs.pids_listening_on, which speaks netstat on
    Windows and lsof elsewhere -- invoking lsof directly here made the whole QA
    runner POSIX-only, which is what tests/tools/qa_runner/
    test_no_posix_only_binaries.py exists to prevent.

    That helper returns [] when the port is free and None when it cannot
    determine the answer. Both map to None here, deliberately: we refuse to
    start only when we KNOW someone owns the port, and proceed when we do not
    know. A false "free" costs us the ambiguity this guard was added for; a
    false "owned" would block a run that should have proceeded.
    """
    from tools.qa_runner.platform_procs import pids_listening_on

    pids = pids_listening_on(port)
    if not pids:
        return None
    return f"pid {', '.join(str(p) for p in pids)}"


def _run_kind_to_forward() -> str:
    """The run-kind marker to forward (CIRISAgent#1245): ``qa`` unless the job declared ``battery``.

    Mobile app processes inherit nothing from the runner, so a marker set only
    in the workflow env never reached the Android or iOS backend, and live-model
    traces from those legs stayed `production`. A standalone run of this
    harness declares nothing, and is still a harness run: it forwards ``qa``.
    """
    from tools.qa_runner.run_kind import forwarded_run_kind

    return forwarded_run_kind()


def _forward_run_kind_ios(env: Dict[str, str]) -> None:
    """simctl only forwards SIMCTL_CHILD_-prefixed vars into the launched app."""
    from tools.qa_runner.run_kind import ios_simctl_env

    ios_simctl_env(env)


def _forward_run_kind_android(serial: Optional[str]) -> None:
    """Set the debug property the Android backend reads (mock_llm_guard.ANDROID_RUN_KIND_PROP).

    Always written, so a stale value from an earlier job on the same emulator
    cannot outlive the job that set it.
    """
    from tools.qa_runner.run_kind import android_setprop_args

    _adb(android_setprop_args(), serial=serial, timeout=10)


def _simctl(args: List[str], timeout: int = 120) -> subprocess.CompletedProcess:
    """Run `xcrun simctl ...`. Mirrors `_adb` so both bring-ups read alike."""
    cmd = ["xcrun", "simctl", *args]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        # No Xcode on this host. A TRACEBACK here is the worst possible outcome:
        # in CI it buries the actual condition ("this runner has no Xcode") under
        # a stack that points at subprocess.py, and the reader goes looking for a
        # bug in the automation. Fail as a normal non-zero result so the caller's
        # own diagnostics run and say something true.
        proc = subprocess.CompletedProcess(cmd, 127, "", "xcrun not found — this host has no Xcode command line tools.")
    except subprocess.TimeoutExpired:
        proc = subprocess.CompletedProcess(cmd, 124, "", f"timed out after {timeout}s")
    # Recorded unconditionally, not just on failure: the command BEFORE the one
    # that broke is usually what explains it, and by then it is too late to
    # re-run it in the same state.
    _record("simctl", proc, cmd)
    return proc


def _ios_pick_simulator(requested: Optional[str] = None) -> Optional[str]:
    """Resolve the simulator UDID to drive.

    `booted` is accepted verbatim — simctl understands it and it is what a
    developer with a simulator already open will pass. Otherwise prefer an
    already-booted device (nothing to wait for), then any available iPhone.

    Returns None when no usable simulator exists, which is a REAL failure rather
    than something to paper over: a run that silently targets the wrong device is
    worse than one that stops.
    """
    if requested and requested != "booted":
        return requested

    listing = _simctl(["list", "devices", "available", "-j"], timeout=60)
    if listing.returncode != 0:
        return None
    try:
        devices = json.loads(listing.stdout).get("devices", {})
    except (json.JSONDecodeError, AttributeError):
        return None

    flat = [d for runtime in devices.values() for d in runtime]
    for dev in flat:
        if dev.get("state") == "Booted":
            return dev.get("udid")
    for dev in flat:
        if "iPhone" in (dev.get("name") or ""):
            return dev.get("udid")
    return flat[0].get("udid") if flat else None


def _ios_find_app(explicit: Optional[str] = None) -> Optional[Path]:
    """Locate the built .app bundle for the simulator.

    A SIMULATOR BUILD, not a device build: the two have different architectures
    and a device .app cannot be installed into a simulator. DerivedData is
    searched because that is where xcodebuild puts it and pinning one path would
    break the moment the scheme or configuration changes.
    """
    if explicit:
        app = Path(explicit)
        return app if app.exists() else None

    repo_root = Path(__file__).resolve().parents[4]
    roots = [
        repo_root / "apps" / "ios" / "build",
        Path.home() / "Library" / "Developer" / "Xcode" / "DerivedData",
    ]
    candidates: List[Path] = []
    for root in roots:
        if not root.exists():
            continue
        # iphonesimulator, never iphoneos — see the docstring.
        candidates.extend(root.glob("**/Build/Products/*-iphonesimulator/*.app"))
        candidates.extend(root.glob("**/*-iphonesimulator/*.app"))
    if not candidates:
        return None
    # Newest wins: a stale bundle from a previous scheme is the classic way to
    # test something other than what you just built.
    return max(candidates, key=lambda p: p.stat().st_mtime)


async def run_ios_simulator_up(args: argparse.Namespace) -> int:
    """Bring up the CIRIS client on an iOS SIMULATOR and wait for its test server.

    WHY A SEPARATE FUNCTION FROM `run_ios_up`. That one is physical-device only:
    `devicectl process launch` plus `iproxy` USB tunnelling, and it resolves two
    different UDIDs because devicectl and libimobiledevice disagree about what a
    device's identifier is. None of that applies here, and bolting a mode switch
    onto it would leave one function serving two transports with almost nothing
    in common.

    NO PORT FORWARDING. A simulator shares the host's network stack, so the app's
    TestAutomationServer on 9091 is reachable at localhost:9091 directly — same
    as desktop. The 18091/18080 iproxy convention applies ONLY to physical
    devices; using it here points the driver at a dead port and reports "the app
    is not running in test mode", which names the wrong cause.

    Phases mirror `run_android_up` so the two read alike:
      1. Resolve + boot the simulator
      2. Locate the simulator .app (built separately; this does not build it)
      3. Install
      4. Launch with CIRIS_TEST_MODE=true
      5. Poll /health until the test server answers
    """
    print(" CIRIS ios-simulator-up")

    # 1. Resolve + boot.
    print("[1/5] Resolving iOS simulator…")
    udid = _ios_pick_simulator(getattr(args, "ios_udid", None))
    if not udid:
        # DISTINGUISH THE TWO CAUSES. "No simulator available" and "this host has
        # no Xcode" lead to completely different fixes, and reporting the former
        # for the latter sends the reader to `simctl list` on a machine where
        # simctl does not exist.
        if shutil.which("xcrun") is None:
            _fail(
                "no Xcode toolchain on this host",
                hint="`xcrun` is not on PATH, so no simulator can exist here.\n"
                "iOS bring-up requires a macOS runner with Xcode; on Linux/Windows\n"
                "this platform should be SKIPPED, not attempted.",
            )
        else:
            _fail(
                "no available iOS simulator",
                hint="`xcrun simctl list devices available` shows what this host has.\n"
                "A GitHub macos runner ships at least one iPhone runtime; if the list\n"
                "is empty the Xcode selection is probably wrong (check xcode-select -p).",
            )
        return 1
    print(f"  simulator: {udid}")

    boot = _simctl(["boot", udid], timeout=180)
    # "Unable to boot device in current state: Booted" is success for our
    # purposes — treating it as failure would make the function non-idempotent
    # and break every second local run.
    already = "current state: Booted" in (boot.stderr or "")
    if boot.returncode != 0 and not already:
        _fail(f"simctl boot {udid}", boot)
        return 1
    status = _simctl(["bootstatus", udid, "-b"], timeout=300)
    if status.returncode != 0:
        _fail("simulator never finished booting", status)
        _ios_diagnostics(udid, getattr(args, "ios_bundle_id", None) or "ai.ciris.mobile")
        return 1
    print("  booted")

    # 2. Locate the app.
    print("[2/5] Locating the simulator .app…")
    bundle_id = getattr(args, "ios_bundle_id", None) or "ai.ciris.mobile"
    app = _ios_find_app(getattr(args, "ios_app_path", None))
    if not app:
        # `apps/ios/scripts/rebuild_and_deploy.sh` — the script that ships to the
        # App Store — BUILDS AND INSTALLS. So the bundle can legitimately already
        # be on the simulator with no .app left for us to point at. Re-installing
        # is not required; relaunching it in test mode is.
        already = _simctl(["get_app_container", udid, bundle_id, "app"], timeout=60)
        if already.returncode == 0:
            print(f"  no .app located, but {bundle_id} is already installed — install skipped")
        else:
            _fail(
                "no *Debug-iphonesimulator*/*.app found and the bundle is not installed",
                hint="Build it with `bash apps/ios/scripts/rebuild_and_deploy.sh`, which\n"
                "runs xcodegen, rebuilds Resources.zip and lays down the SIMULATOR\n"
                "Python bundle — a bare `xcodebuild -scheme iosApp` skips all three\n"
                "and produces an app that launches to nothing.\n"
                "Or pass --ios-app-path explicitly.",
            )
            return 1
    else:
        print(f"  app: {app}")

    # THE HEALTH PROBE CANNOT TELL THE SIMULATOR'S BACKEND FROM THE HOST'S. A
    # simulator shares the host's loopback, and the app checks
    # http://localhost:8080/v1/system/health before it shows the Compose view.
    # In run 33708152999 the macOS desktop backend was still listening there, so
    # the iOS app "became healthy" against the wrong stack, showed its UI, and
    # scored a desktop backend as an iOS one -- while its own embedded Python
    # had died on its first import. Refuse to start into that ambiguity.
    # ONLY THE AUTOMATION PORT. This used to include the backend port as well,
    # which was wrong in principle: in the iOS flow the host backend on :8080 is
    # ours and expected -- the simulator shares the host's loopback, so that is
    # exactly where the app is supposed to look. Refusing to start on it blocked
    # the legitimate case (run 33822805017, "port 8080 is already owned by pid
    # 39622" -- our own backend). :9091 is different: if something else holds the
    # automation port, the driver talks to the wrong app and every result is
    # about a program we did not launch.
    for port in (9091,):
        owner = _host_listener(port)
        if owner:
            _fail(
                f"port {port} is already owned on the host by {owner}",
                hint="The simulator reaches the host's loopback, so the app's own health\n"
                "check and this gate's probes would both be answered by that process,\n"
                "not by the iOS app. Tear the previous platform down first.",
            )
            return 1

    # 3. Install (skipped when the build script already did it).
    print("[3/5] Installing…" if app else "[3/5] Install skipped — already present")
    install = _simctl(["install", udid, str(app)], timeout=300) if app else None
    if install is not None and install.returncode != 0:
        _fail(
            f"simctl install {app.name}",
            install,
            hint="A device (iphoneos) build cannot install into a simulator — the\n"
            "architectures differ. Confirm this bundle came from an\n"
            "-sdk iphonesimulator build.",
        )
        _ios_diagnostics(udid, getattr(args, "ios_bundle_id", None) or "ai.ciris.mobile")
        return 1

    # 4. Launch in test mode. simctl passes environment through to the app only
    # via the SIMCTL_CHILD_ prefix; setting CIRIS_TEST_MODE directly would set it
    # on simctl itself and the app would never see it.
    print("[4/5] Launching with CIRIS_TEST_MODE=true…")
    _simctl(["terminate", udid, bundle_id], timeout=60)  # idempotent; ignore rc
    env = dict(os.environ)
    env["SIMCTL_CHILD_CIRIS_TEST_MODE"] = "true"
    _forward_run_kind_ios(env)
    env["SIMCTL_CHILD_CIRIS_TESTING_MODE"] = "true"
    launch = subprocess.run(
        ["xcrun", "simctl", "launch", udid, bundle_id],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    _record("simctl-launch", launch, ["xcrun", "simctl", "launch", udid, bundle_id])
    if launch.returncode != 0:
        _fail(
            f"simctl launch {bundle_id}",
            launch,
            hint="If this says the bundle is unknown, the install silently targeted a\n"
            "different simulator — check the UDID above against `simctl listapps`.",
        )
        _ios_diagnostics(udid, bundle_id)
        return 1

    # 5. Poll /health — the same signal android-up waits on.
    port = getattr(args, "desktop_port", None) or 9091
    server_url = f"http://localhost:{port}"
    # 120s IS THE BUDGET, NOT A GUESS. iOS comes up in ~15-20s when it is
    # working, so if the test server has not bound in two minutes something is
    # WRONG and waiting longer just delays the report. What was missing was not
    # patience — it was any record of what the app was doing while we waited:
    # the failure said "no /health in 120s" and nothing about the state of the
    # thing that did not answer.
    wait_secs = int(os.environ.get("CIRIS_QA_IOS_HEALTH_SECONDS", "120"))
    print(f"[5/5] Waiting for the test server at {server_url} (up to {wait_secs}s)…")
    deadline = time.time() + wait_secs
    started = time.time()
    last_note = 0.0
    absent_streak = 0  # consecutive CONFIRMED absences; a failed query never counts
    while time.time() < deadline:
        try:
            r = requests.get(f"{server_url}/health", timeout=2)
            if r.status_code == 200:
                print(f" [OK] iOS simulator ready after {time.time() - started:.0f}s")
                # BEST-EFFORT WAIT ON THE EMBEDDED PYTHON BACKEND, as android-up does.
                # The KMP automation server binds first; the Python backend inside the
                # same process comes up 10-30s later. Since --no-launch moved the app's
                # launch to the start of this leg, the wizard's AI step (which lists
                # models through the backend) can otherwise arrive before it listens.
                api_port = getattr(args, "port", None) or 8080
                backend_url = f"http://127.0.0.1:{api_port}"
                b_deadline = time.time() + 30
                backend_ok = False
                while time.time() < b_deadline:
                    try:
                        rb = requests.get(f"{backend_url}/v1/system/health", timeout=2)
                        if rb.status_code in (200, 401, 403):
                            backend_ok = True
                            break
                    except Exception:  # noqa: BLE001
                        pass
                    time.sleep(2)
                if backend_ok:
                    print(f" [OK] embedded backend reachable at {backend_url}")
                else:
                    print(
                        f"  \u26a0\ufe0f  embedded backend not yet ready at {backend_url}; the wizard will proceed and the AI step may fail to list models"
                    )
                return 0
        except Exception:  # noqa: BLE001
            pass

        # A DEAD APP IS NOT A SLOW APP. Without this the two are indistinguishable
        # from the outside — both are "no answer on 9091" — and a crash burned the
        # whole window before reporting a timeout that named the wrong cause.
        # TIMESTAMPED PROGRESS, so the log shows WHERE it stopped rather than
        # only that it did. Each line carries the wall clock (to correlate with
        # os_log), the elapsed time, whether the process is still alive, and how
        # far the app has got in writing its own state into the container.
        elapsed = time.time() - started
        if elapsed - last_note >= 15:
            last_note = elapsed
            alive = _simctl(["spawn", udid, "launchctl", "list"], timeout=30)
            # A QUERY THAT FAILED IS NOT AN APP THAT DIED. `launchctl list` can
            # time out (rc=124) or error under load, and then stdout is empty --
            # which read as "bundle absent" and produced "the app EXITED after
            # 15s" for a process os_log showed alive a minute later (2026-09-04).
            # Only a query that SUCCEEDED and does not list the bundle counts,
            # and it has to say so twice in a row before we call it a crash.
            if alive.returncode != 0 or not (alive.stdout or "").strip():
                state = f"unknown (launchctl list rc={alive.returncode})"
                absent_streak = 0
            elif bundle_id in alive.stdout:
                state = "running"
                absent_streak = 0
            else:
                absent_streak += 1
                state = f"not listed ({absent_streak}/2)"
            stamp = datetime.now().strftime("%H:%M:%S")
            print(f"  [{stamp}] +{elapsed:.0f}s  app={state}  {_ios_startup_state(udid, bundle_id)}")
            # A DEAD APP IS NOT A SLOW APP. From outside both are "no answer on
            # 9091"; only one is worth waiting for, so stop as soon as we KNOW.
            if absent_streak >= 2:
                _fail(
                    f"the app EXITED while we waited for {server_url}/health after {elapsed:.0f}s",
                    hint="It launched and then stopped, so this is a crash on startup\n"
                    "rather than a slow one. The os_log dump below covers the\n"
                    "launch window.",
                )
                _ios_diagnostics(udid, bundle_id)
                return 1
        time.sleep(2)

    _fail(
        f"no /health from {server_url} within {wait_secs}s",
        hint="The app launched but its TestAutomationServer never answered.\n"
        "Most likely causes, in order:\n"
        "  1. CIRIS_TEST_MODE did not reach the app — simctl only forwards env\n"
        "     vars with the SIMCTL_CHILD_ prefix.\n"
        "  2. This build does not embed the test server.\n"
        "  3. The app crashed on launch — see the os_log dump below.\n"
        "A simulator needs NO port forward: 9091 is reached directly on the host.",
    )
    _ios_diagnostics(udid, bundle_id)
    return 1


async def run_ios_up(args: argparse.Namespace) -> int:
    """End-to-end iOS bring-up: devicectl process launch + iproxy forwards.

    Unlike run_desktop_up (which wipes data + completes setup), the iOS
    flow assumes the device app is already configured — device data is
    sovereign. We just:
      1. Pick the connected device (or honor --ios-device-id)
      2. devicectl process launch --terminate-existing with CIRIS_TEST_MODE=true
      3. Spawn iproxy <desktop_port>->9091 (iOS test server) and iproxy <api_port>->8080
      4. Poll both /health endpoints until ready (or fail)

    iproxy children are registered for cleanup at process exit; killing
    the runner SIGTERMs them so we don't leak port-forwards.
    """
    import atexit

    from ..mobile.ios.idevice_helper import IDeviceHelper

    print(" CIRIS ios-up")

    # 1. Resolve device
    # iOS has TWO UDIDs per device, depending on which tool is asking:
    #   - CoreDevice UUID (e.g. "A53DA92F-972A-5A28-86E3-E6E86E02EE79") — used by xcrun devicectl
    #   - libimobiledevice UDID (e.g. "00008110-0016395C1ED9401E") — used by iproxy, ideviceinstaller
    # We need both: devicectl for launching the app, iproxy for port-forwarding.
    try:
        ios = IDeviceHelper(device_id=args.ios_device_id)
    except RuntimeError as e:
        print(f" [FAIL] {e}")
        return 1
    devices = ios.get_devices()
    if not devices:
        print(" [FAIL] No physical iOS device connected. Plug in + trust, then retry.")
        return 1
    # CoreDevice UUID for devicectl
    devicectl_udid = args.ios_device_id or devices[0].identifier
    # libimobiledevice UDID for iproxy — query idevice_id directly
    try:
        idev_result = subprocess.run(["idevice_id", "-l"], capture_output=True, text=True, timeout=10)
        iproxy_udid = idev_result.stdout.strip().splitlines()[0] if idev_result.stdout.strip() else None
    except (FileNotFoundError, subprocess.TimeoutExpired):
        iproxy_udid = None
    if not iproxy_udid:
        print(
            "  ❌ Cannot resolve libimobiledevice UDID via `idevice_id -l`. "
            "Install libimobiledevice (brew install libimobiledevice)."
        )
        return 1
    print(f"[1/4] device: devicectl={devicectl_udid}  iproxy={iproxy_udid}")

    # 2. devicectl process launch with test-mode env vars.
    # CIRIS_TEST_MODE  → enables the iOS POSIX test-automation server on :9091
    # CIRIS_TESTING_MODE → relaxes the setup validator so 'admin' / qa creds
    #                      are accepted by /v1/setup/complete (mirrors what
    #                      run_desktop_up sets via os.environ on the host).
    IOS_TEST_ENV = '{"CIRIS_TEST_MODE":"true","CIRIS_TESTING_MODE":"true"}'
    print(f"[2/4] Launching {args.ios_bundle_id} (CIRIS_TEST_MODE=true, CIRIS_TESTING_MODE=true)...")
    launch_cmd = [
        "xcrun",
        "devicectl",
        "device",
        "process",
        "launch",
        "--device",
        devicectl_udid,
        "--terminate-existing",
        "--environment-variables",
        IOS_TEST_ENV,
        args.ios_bundle_id,
    ]
    try:
        result = subprocess.run(
            launch_cmd,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        print(" [FAIL] devicectl process launch timed out after 60s")
        return 1
    if result.returncode != 0:
        print(f" [FAIL] devicectl process launch failed: {result.stderr.strip() or result.stdout.strip()}")
        return 1
    print(" [OK] app launched")

    # 3. iproxy forwards — test-automation server + backend
    # iOS POSIX test server runs on device :9091 (matches Android emulator port,
    # NOT the desktop :8091 — see TestAutomationServer.ios.kt). Backend on :8080.
    IOS_TEST_REMOTE_PORT = 9091
    IOS_BACKEND_REMOTE_PORT = 8080
    print(
        f"[3/4] iproxy {args.desktop_port}->{IOS_TEST_REMOTE_PORT}, "
        f"{args.api_port}->{IOS_BACKEND_REMOTE_PORT} and {IOS_NODE_LOCAL_PORT}->{IOS_NODE_REMOTE_PORT}..."
    )
    atexit.register(_kill_iproxy_children)
    for local_port, remote_port, label in (
        (args.desktop_port, IOS_TEST_REMOTE_PORT, "test-automation"),
        (args.api_port, IOS_BACKEND_REMOTE_PORT, "backend api"),
        # The claim posts claim-remote to the NODE: the brain shadows /v1/setup.
        (IOS_NODE_LOCAL_PORT, IOS_NODE_REMOTE_PORT, "node read-API"),
    ):
        try:
            proc = subprocess.Popen(
                ["iproxy", str(local_port), str(remote_port), "-u", iproxy_udid],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            print(" [FAIL] iproxy not found. Install libimobiledevice (brew install libimobiledevice).")
            _kill_iproxy_children()
            return 1
        _IOS_IPROXY_PROCS.append(proc)
        print(f" [OK] iproxy {local_port}->{remote_port} ({label}) pid={proc.pid}")
        # Brief settle — iproxy needs a moment before the first connect
        await asyncio.sleep(0.4)

    # 4. Poll both endpoints until healthy
    print("[4/4] Waiting for test-automation + backend to respond...")
    test_url = f"http://localhost:{args.desktop_port}/health"
    api_url = f"http://localhost:{args.api_port}/v1/system/health"
    deadline = time.time() + 60
    test_ok = api_ok = False
    while time.time() < deadline:
        if not test_ok:
            try:
                if requests.get(test_url, timeout=2).status_code == 200:
                    test_ok = True
                    print(f" [OK] test-automation up at {test_url}")
            except Exception:
                pass
        if not api_ok:
            try:
                # backend health may return 200 OR 503 (degraded) — both prove the
                # process is up and forwarding; the walk-test will surface real
                # health from its own state assertions.
                if requests.get(api_url, timeout=2).status_code in (200, 503):
                    api_ok = True
                    print(f" [OK] backend api up at {api_url}")
            except Exception:
                pass
        if test_ok and api_ok:
            break
        await asyncio.sleep(1)

    if not test_ok:
        print(f" [FAIL] test-automation did not respond at {test_url} within 60s")
        _kill_iproxy_children()
        return 1
    if not api_ok:
        print(f" [WARN] backend api did not respond at {api_url} within 60s — walk will still try")

    # 5. First-run detection + auto-setup. If the device is at the Setup wizard,
    # the walk-test's login step will fail (no input_username on a Setup screen).
    # Hit /v1/setup/status via the iproxy-forwarded backend; if first_run is true,
    # POST /v1/setup/complete with the standard QA admin creds, then re-launch the
    # app so StartupViewModel re-checks status and routes to Login.
    api_base = f"http://localhost:{args.api_port}"
    if not await _ios_complete_setup_if_needed(
        api_base=api_base,
        devicectl_udid=devicectl_udid,
        bundle_id=args.ios_bundle_id,
        test_url=test_url,
        api_url=api_url,
    ):
        # Setup failed or relaunch didn't come back healthy. Bail with cleanup.
        _kill_iproxy_children()
        return 1

    print()
    print(
        f"✅ Ready. iOS test-automation: http://localhost:{args.desktop_port}  Backend: http://localhost:{args.api_port}"
    )
    return 0


#: Host-side forward of the device's node read-API (18xxx: physical-device convention).
IOS_NODE_LOCAL_PORT = 18243
IOS_NODE_REMOTE_PORT = 4243

#: The app's CIRIS_HOME inside its data container (the engine writes Documents/ciris).
IOS_APP_CIRIS_HOME = "Documents/ciris"


def _ios_fetch_claim_pin_home(
    udid: str, bundle_id: str, *, simulator: bool, dest: Path, timeout_s: float = 120.0, poll_s: float = 2.0
) -> "tuple[Optional[str], str]":
    """A local directory holding the app's `claim_pin`, read from the app's data container.

    Simulator: the container is on this host (`simctl get_app_container ... data`),
    so the app's CIRIS_HOME is used in place. Physical device: `devicectl device
    copy from --domain-type appDataContainer` copies the file into `dest`. The
    node writes the PIN during compose, so both wait for it up to `timeout_s`.
    Returns (None, reason) when it cannot be reached: the caller fails closed.
    The PIN itself is never printed.
    """
    deadline = time.monotonic() + timeout_s
    reason = "no claim_pin yet"
    while True:
        if simulator:
            box = _simctl(["get_app_container", udid, bundle_id, "data"], timeout=30)
            root = (box.stdout or "").strip().splitlines()
            if root and root[0].startswith("/"):
                home = Path(root[0]) / IOS_APP_CIRIS_HOME
                if (home / "claim_pin").is_file():
                    return str(home), ""
                reason = f"no claim_pin in {home}"
            else:
                reason = f"no data container for {bundle_id} ({(box.stderr or '').strip()[:200]})"
        else:
            target = dest / "claim_pin"
            cmd = [
                "xcrun",
                "devicectl",
                "device",
                "copy",
                "from",
                "--device",
                udid,
                "--domain-type",
                "appDataContainer",
                "--domain-identifier",
                bundle_id,
                "--source",
                f"{IOS_APP_CIRIS_HOME}/claim_pin",
                "--destination",
                str(target),
            ]
            try:
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
                if result.returncode == 0 and target.is_file() and target.stat().st_size > 0:
                    return str(dest), ""
                reason = f"devicectl copy failed: {(result.stderr or result.stdout).strip()[:200]}"
            except (OSError, subprocess.SubprocessError) as e:
                reason = f"devicectl copy failed: {type(e).__name__}: {e}"
        if time.monotonic() >= deadline:
            return None, reason
        time.sleep(poll_s)


async def _ios_complete_setup_if_needed(
    api_base: str,
    devicectl_udid: str,
    bundle_id: str,
    test_url: str,
    api_url: str,
) -> bool:
    """If the iOS device is at the Setup wizard, complete setup via API
    and re-launch the app so the UI routes to Login.

    Returns True if the device is ready (already configured OR successfully
    set up + relaunched), False on a real failure that should abort bring-up.

    The relaunch is necessary because iOS StartupViewModel only checks
    /v1/setup/status once at startup; without it, the UI stays on the
    Setup screen even though the backend has been told setup is complete.
    """
    # Probe setup status
    try:
        r = requests.get(f"{api_base}/v1/setup/status", timeout=5)
    except Exception as e:  # noqa: BLE001
        print(f" [WARN] /v1/setup/status probe failed: {e} — assuming configured, walk may fail at login")
        return True
    if r.status_code != 200:
        print(f" [WARN] /v1/setup/status returned {r.status_code} — assuming configured, walk may fail at login")
        return True
    data = r.json().get("data", r.json())  # tolerate either envelope
    first_run = bool(data.get("first_run") or data.get("firstRun") or data.get("is_first_run"))
    if not first_run:
        print(f" [INFO] device already configured (first_run=false) — skipping setup")
        return True

    # Every node is always claimed: the app's own claim PIN, read from its data
    # container (never from a log), claims the node before setup, or nothing does.
    pin_dir = Path(tempfile.mkdtemp(prefix="ciris-ios-claim-"))
    pin_home, why = await asyncio.to_thread(
        _ios_fetch_claim_pin_home, devicectl_udid, bundle_id, simulator=False, dest=pin_dir
    )
    if pin_home is None:
        print(f" [FAIL] cannot read the app's claim PIN ({why}); refusing to complete setup on an unowned node")
        return False
    import httpx

    from tools.qa_runner.node_claim import claim_like_the_wizard

    async with httpx.AsyncClient(timeout=60.0) as client:
        claim = await claim_like_the_wizard(
            client,
            api_base,
            [pin_home],
            TEST_ADMIN_USERNAME,
            TEST_ADMIN_PASSWORD,
            pin_timeout_s=5.0,
            node_url=f"http://localhost:{IOS_NODE_LOCAL_PORT}",
        )
    shutil.rmtree(pin_dir, ignore_errors=True)
    if not claim.ok:
        print(f" [FAIL] node claim ({claim.step}): {claim.detail}")
        return False
    print(f" [OK] node claimed by {TEST_ADMIN_USERNAME}")

    # Device needs setup. POST /v1/setup/complete with QA creds.
    print(f" device is first-run — completing setup via {api_base}/v1/setup/complete")
    payload = {
        # On iOS the embedded backend runs without mock-llm — use a placeholder
        # OpenAI config; the walk-test doesn't exercise the LLM path.
        "llm_provider": "openai",
        "llm_api_key": "test-key-for-ios-walk",
        "llm_model": "gpt-4",
        "template_id": "default",
        "enabled_adapters": ["api"],
        "adapter_config": {},
        "admin_username": TEST_ADMIN_USERNAME,
        "admin_password": TEST_ADMIN_PASSWORD,
        # agent_port is the *embedded* backend's port (always 8080 inside the
        # device sandbox), not the host-side iproxy-forwarded port.
        "agent_port": 8080,
    }
    try:
        r = requests.post(f"{api_base}/v1/setup/complete", json=payload, timeout=30)
    except Exception as e:  # noqa: BLE001
        print(f" [FAIL] /v1/setup/complete error: {e}")
        return False
    if r.status_code != 200:
        print(f" [FAIL] /v1/setup/complete returned {r.status_code}: {r.text[:300]}")
        return False
    print(f" [OK] setup completed — admin user '{TEST_ADMIN_USERNAME}' created")

    # Re-launch the app so the StartupViewModel re-checks setup status.
    # iproxy children stay running — the kernel-level forward survives the
    # app restart, the iOS-side socket gets rebound when the app comes back.
    print(f" re-launching {bundle_id} so the UI routes to Login...")
    relaunch_cmd = [
        "xcrun",
        "devicectl",
        "device",
        "process",
        "launch",
        "--device",
        devicectl_udid,
        "--terminate-existing",
        # Keep both env vars on the relaunch — TESTING_MODE no longer
        # strictly needed (setup already complete) but harmless, and
        # consistent with the initial launch is easier to reason about.
        "--environment-variables",
        '{"CIRIS_TEST_MODE":"true","CIRIS_TESTING_MODE":"true"}',
        bundle_id,
    ]
    try:
        result = subprocess.run(relaunch_cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        print(" [FAIL] devicectl re-launch timed out after 60s")
        return False
    if result.returncode != 0:
        print(f" [FAIL] re-launch failed: {result.stderr.strip() or result.stdout.strip()}")
        return False

    # Wait for both endpoints to come back. Same loop shape as the initial poll
    # — but with a longer test-automation timeout, because Compose has to do a
    # full re-mount before the embedded server rebinds :9091.
    print("  ⏳ waiting for test-automation + backend to come back after re-launch...")
    loop = asyncio.get_event_loop()
    deadline = loop.time() + 90
    test_ok = api_ok = False
    while loop.time() < deadline:
        if not test_ok:
            try:
                if requests.get(test_url, timeout=2).status_code == 200:
                    test_ok = True
                    print(" [OK] test-automation back up after re-launch")
            except Exception:
                pass
        if not api_ok:
            try:
                if requests.get(api_url, timeout=2).status_code in (200, 503):
                    api_ok = True
                    print(" [OK] backend api back up after re-launch")
            except Exception:
                pass
        if test_ok and api_ok:
            return True
        await asyncio.sleep(1)
    print(f" [FAIL] post-setup re-launch did not come back healthy (test_ok={test_ok}, api_ok={api_ok})")
    return False


async def run_flow_specs(args: argparse.Namespace) -> int:
    """Drive declarative UI flows — CIRISClient#39's canonical form, test direction.

    The whole point is that the assertions live in data next to the screens they
    drive, so a screen reorder cannot land without its flow moving in the same PR.
    This function only wires the pieces: connect, check the version floor, run each
    spec, report to the console AND to artifacts/flows/*.json.
    """
    from .flow_spec import FlowRunner, FlowSpec, SpecError, check_client_floor, discover
    from .platforms import build_platform

    paths = args.spec or ["tools/qa_runner/flows"]
    try:
        spec_files = discover(paths)
    except SpecError as exc:
        print(f"[FAIL] {exc}")
        return 1
    if not spec_files:
        print(f"[FAIL] no flow specs found in {paths}")
        return 1

    # LOAD EVERYTHING FIRST. A spec that does not parse should be reported before
    # an emulator is driven for ten minutes, not after.
    specs = []
    for path in spec_files:
        try:
            specs.append(FlowSpec.load(path))
        except SpecError as exc:
            print(f"[FAIL] {exc}")
            return 1

    client_version = None
    try:
        import importlib.metadata as _md

        client_version = _md.version("ciris-client")
    except Exception:  # noqa: BLE001 -- absence is not a refusal, see check_client_floor
        client_version = None

    server_url = f"http://localhost:{args.desktop_port}"
    helper = DesktopAppHelper(DesktopAppConfig(server_url=server_url))
    platform = build_platform(args)
    artifacts = Path(args.artifacts)

    if not await helper.start():
        print(f"[FAIL] the test server is not usable: nothing answered at {server_url}")
        return 1

    overall = 0
    # A flow whose FIRST step's `requires` does not hold never ran: its screen
    # is not what this client shows (FSD/CSD_STANDARD.md §5: "this flow cannot
    # start here" and "this element is broken" are different bugs with
    # different owners). Reported loudly, in the JSON and in the gallery, and
    # returned as exit 2 so the caller can warn instead of failing a leg on a
    # surface the pinned client does not carry yet (CIRISClient#45 is unmerged
    # as of 2026-09-08). A flow that started and then failed is exit 1.
    cannot_start: list = []
    try:
        for spec in specs:
            refusal = check_client_floor(spec.client_floor, client_version)
            if refusal:
                # The flow says which client it needs and this is not it: the
                # flow cannot start here. Reported, not failed -- and once the
                # floor is met, every expectation in it is binding.
                print(f"\n FLOW {spec.flow} — REFUSED\n   {refusal}")
                cannot_start.append((spec.flow, refusal))
                continue
            # REACH THE STARTING SCREEN FIRST. A flow states where it starts
            # (its first step's `requires: screen:`) and never encodes the hop;
            # the walk is the harness's job, through whichever shell the client
            # renders (desktop_app_helper.navigate_to_surface -> shell_nav). The step's own
            # `requires` then asserts arrival, so a hop that did not land is
            # reported as "this flow cannot start here", with the drivable set.
            start = spec.steps[0].requires.screen if spec.steps else None
            nav_err = None
            if start:
                nav_err = await helper.navigate_to_surface(start)
                if nav_err:
                    print(f"\n FLOW {spec.flow} — could not reach its starting screen {start!r}: {nav_err}")
                else:
                    print(f"\n FLOW {spec.flow} — on {start!r} via the app's navigation")
            runner = FlowRunner(helper, platform=platform, artifacts=artifacts)
            ok = await runner.run(spec)
            report = runner.write_report(spec)
            print(f"\n  {runner.summary(spec)}")
            if report:
                print(f"  report: {report}")
            if not ok:
                # "Cannot start" is ONLY: the sidebar hop did not land, or the
                # first step's `requires` did not hold. A first step whose
                # `expect` fails on the right screen is a real verdict -- an
                # entry card that stopped rendering must redden the leg, which
                # is what the flow exists to catch (review on #1158). What the
                # pinned client does not carry at all is the `client:` floor's
                # job, refused above.
                first = runner.results[0] if runner.results else None
                untouched = nav_err is not None or (
                    first is not None and len(runner.results) == 1 and first.phase == "requires"
                )
                if untouched:
                    cannot_start.append((spec.flow, first.detail))
                else:
                    overall = 1
    finally:
        await helper.stop()
    if cannot_start:
        print(f"\n {len(cannot_start)} flow(s) could not start on ciris-client {client_version or '?'}:")
        for flow, why in cannot_start:
            print(f"   {flow}: {why}")
        if overall == 0:
            return 2
    return overall


async def run_federation_walk(args: argparse.Namespace) -> int:
    """Walk the federation Network screens via the test-automation server.

    Targets the Compose-Desktop app (default) or a physical iOS device
    (`--platform ios`). On iOS the test-automation server runs in the
    embedded Beeware Python; iproxy forwards device:9091/8080 to host
    :18091/:18080. The walk itself is platform-agnostic — only the
    transport URLs and bring-up path differ.

    Exit codes:
        0 — all walk steps PASS
        1 — at least one FAIL / ERROR (or only-SKIP outside of expected cascade)
        2 — cannot reach the test-automation server
    """
    server_url = f"http://localhost:{args.desktop_port}"
    api_base_url = f"http://localhost:{args.api_port}"
    is_android = bool(getattr(args, "android", False))
    is_ios = bool(getattr(args, "ios", False))
    if is_android and is_ios:
        print("federation: --android and --ios are mutually exclusive")
        return 2
    target_label = "android emulator" if is_android else "ios device" if is_ios else "desktop app"

    # Optional full bring-up: backend + client, then walk.
    if args.launch:
        if is_android:
            print("federation: --launch --android — emulator + adb-forward bring-up")
            rc = await run_android_up(args)
        elif is_ios:
            print("federation: --launch --ios — devicectl + iproxy bring-up")
            rc = await run_ios_up(args)
        else:
            print("federation: --launch requested, bringing up backend + desktop first")
            rc = await run_desktop_up(args)
        if rc != 0:
            print(f"federation: bring-up failed (rc={rc})")
            return rc

    # Verify reachability
    print(f"federation: checking {target_label} test-automation server at {server_url}")
    if not await check_desktop_app_running(server_url):
        print()
        print(f"FATAL: cannot reach the {target_label}'s test-automation server at {server_url}.")
        if is_android:
            print("       Either re-run with --launch --android, or manually:")
            print("         ~/Android/Sdk/platform-tools/adb shell am force-stop ai.ciris.mobile.debug")
            print("         ~/Android/Sdk/platform-tools/adb install -r androidApp-debug.apk")
            print(
                "         ~/Android/Sdk/platform-tools/adb shell am start -n ai.ciris.mobile.debug/ai.ciris.mobile.MainActivity"
            )
            print(f"         ~/Android/Sdk/platform-tools/adb forward tcp:{args.desktop_port} tcp:9091")
        elif is_ios:
            print("       Make sure the iOS app is running with CIRIS_TEST_MODE=true")
            print("       and that iproxy is forwarding the device's :9091/:8080:")
            print()
            print("         xcrun devicectl device process launch -d <UDID> \\")
            print("           --terminate-existing \\")
            print('           --environment-variables \'{"CIRIS_TEST_MODE":"true"}\' \\')
            print("           ai.ciris.mobile")
            print(f"         iproxy {args.desktop_port} 9091 -u <UDID> &")
            print(f"         iproxy {args.api_port} 8080 -u <UDID> &")
            print()
            print("       or use --launch --ios to bring it all up automatically.")
        else:
            print("       Start the desktop app with CIRIS_TEST_MODE=true first, e.g.:")
            print("         export CIRIS_TEST_MODE=true")
            print("         cd client && ./gradlew :desktopApp:run")
            print("       or use --launch to bring up the full stack.")
        return 2

    config = DesktopAppConfig(
        server_url=server_url,
        screenshot_dir=args.output_dir,
        input_settle_s=_input_settle_for(getattr(args, "platform", "desktop")),
        # ciris-client 0.5.200 reports the iOS server now reads to Content-Length
        # (CIRISClient#35). The workaround becomes opt-in so the next run exercises
        # THEIR fix rather than my compensation for it. If POSTs come back empty
        # again, set CIRIS_QA_IOS_ONE_SEGMENT=1 and reopen the issue.
        one_segment_http=(os.environ.get("CIRIS_QA_IOS_ONE_SEGMENT") == "1"),
    )
    helper = DesktopAppHelper(config)
    await helper.start()
    try:
        walker = FederationWalkTest(
            helper=helper,
            verbose=args.verbose,
            login_username=args.username or "admin",
            login_password=args.password or "qa_test_password_12345",
            api_base_url=api_base_url,
        )
        report = await walker.run()
    finally:
        await helper.stop()
        if is_android and args.launch:
            _android_teardown(args, keep_open=args.keep_open)

    # Output
    report.print_summary()
    if args.json_report:
        Path(args.json_report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_report).write_text(report.to_json())
        print(f"federation: JSON report written to {args.json_report}")

    if report.all_passed:
        return 0
    return 1


#: Android and iOS apply /input asynchronously through a StateFlow that keeps
#: only the latest value, so consecutive inputs race the commit. 2.0s is the
#: interval apps/ios/CLAUDE.md already prescribes and login() already used --
#: this makes it the default for every caller.
_MOBILE_INPUT_SETTLE_S = 2.0

#: Desktop is NOT synchronous either (CIRISClient#240): through 0.5.231 its
#: /input posts to a latest-value holder, sleeps a fixed 100 ms and answers
#: success, so on a cold first launch the next input can overwrite one the UI
#: thread has not consumed yet. Five-platform run 40192130788 lost the YOU
#: step's username that way ("Username is required", Next disabled). Remove
#: when the client routes desktop /input through handleInput.
_DESKTOP_INPUT_SETTLE_S = 0.5


def _input_settle_for(platform: str) -> float:
    return _MOBILE_INPUT_SETTLE_S if platform in ("android", "ios") else _DESKTOP_INPUT_SETTLE_S


async def run_desktop_tests(args: argparse.Namespace) -> int:
    """Run desktop app tests."""
    # Check if desktop app is running
    print(" Checking CIRIS Desktop app...")
    server_url = f"http://localhost:{args.desktop_port}"

    if not await check_desktop_app_running(server_url):
        # SAY WHAT ANSWERED. This printed one message for three different
        # conditions and named only one of them, so on Android it announced that
        # the DESKTOP app was not in test mode seconds after bring-up had
        # reported the Android test server healthy on that very port.
        from .desktop_app_helper import attribute_device_failure, describe_test_server

        print(f"\n[FAIL] the test server is not usable: {await describe_test_server(server_url)}")
        platform = getattr(args, "platform", "desktop")
        # NAME THE OWNER. On a device the automation port and the embedded
        # backend are two listeners in one process, so asking the sibling turns
        # "something died" into "which layer died" — the difference between a
        # client bug and a process kill, which run 33704781359 could not settle.
        if platform in ("android", "ios"):
            backend_url = f"http://localhost:{getattr(args, 'port', 8080)}"
            node_url = None
            if getattr(args, "run_without_ai", False):
                node_url = getattr(args, "node_url", None) or "http://127.0.0.1:4243"
            print(f"  -> {await attribute_device_failure(server_url, backend_url, node_url)}")
        if platform == "android":
            print("\nAndroid: the app is launched with `--es CIRIS_TEST_MODE true` and")
            print("  `setprop debug.CIRIS_TEST_MODE true`, and a debug build should set")
            print("  BuildConfig.TEST_MODE_ENABLED itself. If /health is up but testMode")
            print("  is false, the build is not a test-mode build — check with:")
            print("    adb shell am start -n <pkg>/<activity> --es CIRIS_TEST_MODE true")
            print("    adb logcat -d | grep -i testmode")
        elif platform == "ios":
            print("\niOS: simctl forwards only SIMCTL_CHILD_-prefixed env vars;")
            print("  CIRIS_TEST_MODE must be set as SIMCTL_CHILD_CIRIS_TEST_MODE.")
        else:
            print("\nTo start the desktop app with test mode:")
            print("  export CIRIS_TEST_MODE=true")
            print("  ciris-desktop        # or: CIRIS_TEST_MODE=true ciris-agent")
        return 1

    print("[OK] Desktop app running with test mode")

    # Create and start runner
    config = DesktopAppConfig(
        server_url=server_url,
        screenshot_dir=args.output_dir,
        input_settle_s=_input_settle_for(getattr(args, "platform", "desktop")),
        # ciris-client 0.5.200 reports the iOS server now reads to Content-Length
        # (CIRISClient#35). The workaround becomes opt-in so the next run exercises
        # THEIR fix rather than my compensation for it. If POSTs come back empty
        # again, set CIRIS_QA_IOS_ONE_SEGMENT=1 and reopen the issue.
        one_segment_http=(os.environ.get("CIRIS_QA_IOS_ONE_SEGMENT") == "1"),
    )
    runner = DesktopAppTestRunner(config=config, verbose=args.verbose)

    try:
        await runner.start()

        if args.command == "desktop":
            # Just show element tree
            await runner.test_element_tree()
            return 0

        elif args.command == "desktop-login":
            success = await runner.test_login_flow(
                username=args.username or "admin",
                password=args.password or "qa_test_password_12345",
                run_without_ai=getattr(args, "run_without_ai", False),
            )
            runner.print_summary()
            return 0 if success else 1

        elif args.command == "desktop-stop-everything":
            success = await runner.test_stop_everything(api_port=getattr(args, "api_port", None) or 8080)
            runner.print_summary()
            return 0 if success else 1

        elif args.command == "desktop-chat":
            success = await runner.test_chat_flow(
                message=args.message or "Hello, can you hear me?",
            )
            runner.print_summary()
            return 0 if success else 1

        elif args.command == "desktop-setup":
            # First-run wizard (2.9.14, three screens):
            #   YOU (fed-ID + account + age) → JOIN_FEDERATION (consent)
            #   → [AI] → COMPLETE
            _byok_key = args.llm_key
            if not _byok_key and args.llm_key_file:
                _key_path = Path(args.llm_key_file).expanduser()
                if _key_path.is_file():
                    _byok_key = _key_path.read_text().strip()
                else:
                    print(f" [WARN] --llm-key-file not found: {_key_path} — falling back to keyless local")
            success = await runner.test_setup_wizard_flow(
                username=args.username or TEST_ADMIN_USERNAME,
                password=args.password or TEST_ADMIN_PASSWORD,
                fed_label=args.fed_label,
                announce=not args.no_announce,
                trace_opt_in=not args.no_trace_opt_in,
                llm_key_expect_rejected=getattr(args, "llm_key_expect_rejected", False),
                llm_require_live_models=getattr(args, "llm_require_live_models", False),
                llm_provider=args.llm_provider,
                llm_api_key=_byok_key,
                llm_model=args.llm_model,
                run_without_ai=getattr(args, "run_without_ai", False),
            )
            runner.print_summary()
            return 0 if success else 1

        elif args.command == "desktop-reset":
            # Log out + factory reset THROUGH THE CLIENT, so the .env (and with it
            # CIRIS_RUN_WITHOUT_AI) is cleared the way a user would clear it.
            success = await runner.test_reset_device_flow()
            runner.print_summary()
            return 0 if success else 1
        elif args.command == "desktop-catchup":
            # Catch-up "Add Federation ID" flow (AddFederationIdScreen):
            #   btn_add_federation_id → input_fed_label →
            #   toggle_announce_ownership (gates toggle_trace_opt_in) →
            #   btn_add_fedid_confirm
            success = await runner.test_catchup_add_fedid_flow(
                fed_label=args.fed_label,
                announce=not args.no_announce,
                trace_opt_in=not args.no_trace_opt_in,
            )
            runner.print_summary()
            return 0 if success else 1

    finally:
        await runner.stop()

    return 0


async def main() -> int:
    """Main entry point."""
    args = parse_args()

    # A standalone run of this harness is a harness run (CIRISAgent#1245):
    # declare it on the process env, so the backend ServerManager starts, the
    # desktop JAR and every device forwarder inherit "qa" (or the job's "battery").
    from tools.qa_runner.run_kind import declare_process_run_kind

    _run_kind_warning = declare_process_run_kind()
    if _run_kind_warning:
        print(f"[WARN] {_run_kind_warning}")

    # Handle list command
    if args.command == "list":
        list_tests()
        return 0

    # Handle desktop-up (full orchestration: wipe → setup → launch → login)
    if args.command == "desktop-up":
        return await run_desktop_up(args)

    # Federation Network screen walk-test
    if args.command == "federation":
        return await run_federation_walk(args)

    # Declarative UI flows (CIRISClient#39's canonical form). See
    # tools/qa_runner/flows/README.md.
    if args.command == "flow":
        return await run_flow_specs(args)

    # Node-client first-run setup wizard: --launch brings up backend in
    # FIRST-RUN mode + desktop app sitting on the Setup wizard, then drives it.
    if args.command == "desktop-setup" and args.launch:
        # BRING UP THE PLATFORM THAT WAS ASKED FOR.
        #
        # This called run_desktop_first_run_up() unconditionally, so
        # `--platform android` booted no emulator and installed no APK — it
        # started the DESKTOP app, on the Android port, and the whole run was then
        # reported as an Android result. A gate that claims five platforms while
        # exercising three is worse than one that admits to three.
        #
        # `--platform` is the single source of truth (platforms.py); bring-up is
        # the one place it legitimately changes behaviour.
        platform = getattr(args, "platform", None) or "desktop"
        if platform == "android":
            print("desktop-setup: --platform android — emulator + adb-forward bring-up")
            rc = await run_android_up(args)
        elif platform == "ios":
            print("desktop-setup: --platform ios — simulator bring-up")
            rc = await run_ios_simulator_up(args)
        else:
            rc = await run_desktop_first_run_up(args)
        if rc != 0:
            print(f"desktop-setup: {platform} bring-up failed (rc={rc})")
            return rc

    # Catch-up Add-Federation-ID flow: --launch brings up the full configured
    # + logged-in stack first (same bring-up as desktop-up).
    if args.command == "desktop-catchup" and args.launch:
        rc = await run_desktop_up(args)
        if rc != 0:
            print(f"desktop-catchup: bring-up failed (rc={rc})")
            return rc

    # Handle desktop commands (connect to already-running app)
    if args.command.startswith("desktop"):
        return await run_desktop_tests(args)

    # Legacy browser-based testing
    # Ensure Playwright is installed
    print(" Checking Playwright installation...")
    try:
        ensure_playwright_installed()
        print("[OK] Playwright ready")
    except Exception as e:
        print(f"[FAIL] Playwright setup failed: {e}")
        print("   Run: pip install playwright && playwright install firefox")
        return 1

    # Build configs
    server_config = ServerConfig(
        port=args.port,
        wipe_data=args.wipe and not args.no_wipe,
        mock_llm=args.mock_llm,
        startup_timeout=args.timeout,
    )

    browser_config = BrowserConfig(
        headless=args.headless,
        slow_mo=args.slow_mo,
        screenshot_dir=args.output_dir,
    )

    test_config = WebUITestConfig.from_env()
    test_config.llm_provider = args.provider

    if args.api_key:
        test_config.llm_api_key = args.api_key

    if args.model:
        test_config.llm_model = args.model

    # Get tests to run
    tests = get_test_list(args.command, args.tests)

    # Create runner
    runner = WebUITestRunner(
        server_config=server_config,
        browser_config=browser_config,
        test_config=test_config,
        keep_open=args.keep_open,
    )

    # Run tests
    if tests:
        suite = await runner.run_selected_tests(tests)
    else:
        suite = await runner.run_e2e_flow()

    # Print summary and save report
    runner.print_summary(suite)
    report_path = runner.save_report(suite)
    print(f" Report saved: {report_path}")

    return 0 if suite.success else 1


async def _main_with_capture() -> int:
    """Run the command, and on SUCCESS capture the final screen.

    Wrapped here rather than inside each command so every flow — today's
    `interact`, tomorrow's p2p chat or video — gets the same review artifact
    without opting in.

    ON SUCCESS *AND* FAILURE. This was success-only on the theory that the
    gallery should show "what shipped", not "what broke". That cost a whole
    run: the reply assertion failed, there was no screenshot, and the one
    question worth answering — was the answer on screen? — could not be settled
    from the artifacts at all. The failing screen is the single most useful
    frame in the run, and the gallery already labels each tile PASS/FAIL, so a
    red tile with a photograph beats a red tile with a gap.

    The capture NEVER changes the exit code. It is evidence for a human, not an
    assertion: a run that answered correctly but could not be photographed still
    passed, and failing it would make the gallery a source of false red.
    """
    rc = await main()

    dest = getattr(_LAST_ARGS, "screenshot_on_success", None) if _LAST_ARGS else None
    if not dest:
        return rc

    try:
        from pathlib import Path as _Path

        from .platforms import CaptureKind, build_platform

        platform = build_platform(_LAST_ARGS)
        written = platform.capture(CaptureKind.SCREENSHOT, _Path(dest))
        if written:
            print(f" [OK] screenshot ({platform.name}) -> {written}")
        else:
            # Say so rather than leaving a silently absent file: an empty slot in
            # the gallery should be explained, not mysterious.
            print(f" [WARN] {platform.name}: no screenshot captured (endpoint or tool unavailable)")
    except Exception as exc:  # noqa: BLE001
        print(f" [WARN] screenshot capture failed (non-fatal): {type(exc).__name__}: {exc}")
    return rc


def run() -> None:
    """Entry point for console script."""
    try:
        sys.exit(asyncio.run(_main_with_capture()))
    except KeyboardInterrupt:
        print("\n[WARN] Test interrupted by user")
        sys.exit(130)


if __name__ == "__main__":
    run()
