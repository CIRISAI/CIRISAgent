"""The desktop/mobile app's automation server, as CIRISHarness's `Screen` port (ciris_harness.harness_ports.Screen).

The agent's app IS the CIRISClient app (the uber-jar vendored into ciris_engine/desktop_app/), so its automation
server is CIRISClient's: the same routes and the same test tags. This is a synchronous, standard-library driver for
those routes, shaped like CIRISClient's testing/driver.py (TestAutomationServer), which the harness's card runner
drives through: `tree`, `click`, `input`, `scroll_to`, `inject_file`, `screen`, `state`, plus the waits the agent's
PlatformHost uses during bring-up.

The rules that driver learned and this one keeps: a body that says `success: false` has failed whatever the HTTP
status; no answer at all is a `ScreenError` (never an empty result); a /tree read is retried while waiting, since a
read mid-transition is not an answer.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import time
from pathlib import Path
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import List, Optional, Union

#: The screens a freshly launched app may land on (CIRISClient testing/gate/run_platform.py ENTRY_SCREENS).
ENTRY_SCREENS = frozenset({"Login", "Setup", "Interact", "Contacts", "ManageNodes"})

#: Once after setup the node asks a desktop's owner whether it may open a port on the router (server 0.7.7), over whatever
#: page is up, so a run stalls on the page beneath. A run answers "not now". It never presses what says yes: that would
#: open a port on the router of whoever runs it, unless the variable says that this is what the run is for.
ROUTER_NOT_NOW = "btn_direct_connect_not_now"
ROUTER_YES = frozenset({"btn_direct_connect_allow", "btn_direct_connect_turn_on"})
ROUTER_YES_ENV = "CIRIS_QA_MAY_OPEN_A_ROUTER_PORT"

#: What a route answers: a JSON object, a JSON list, plain text, or nothing.
Answer = Union["JsonObject", List["JsonValue"], str, None]
JsonValue = Union[str, int, float, bool, None, "JsonObject", List["JsonValue"]]
JsonObject = dict[str, JsonValue]


def _device_screenshot(target: Path) -> bool:
    """The phone's screen from outside the app, for the leg the PlatformHost exported; False when there is none."""
    from tools.qa_runner import harness_lifecycle as lifecycle_part  # the phone leg's record; no import cycle

    try:
        leg = lifecycle_part.exported_leg()
    except Exception:  # noqa: BLE001 - no phone leg exported (a desktop leg): nothing to take it with
        return False
    try:
        if leg.platform == "android":
            png = subprocess.run([leg.adb or "adb", "-s", leg.device_id, "exec-out", "screencap", "-p"],
                                 capture_output=True, timeout=60).stdout
            if png:
                target.write_bytes(png)
        elif leg.platform == "ios":
            subprocess.run(["xcrun", "simctl", "io", leg.device_id, "screenshot", str(target)],
                           capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return target.is_file() and target.stat().st_size > 0


class ScreenError(RuntimeError):
    """The automation server did not do what was asked, or did not answer."""


@dataclass(frozen=True)
class Element:
    """One element as /tree reports it. `input_value` is a text field's value (None for anything else)."""

    test_tag: str
    text: Optional[str] = None
    input_value: Optional[str] = None
    can_click: Optional[bool] = None
    can_input: Optional[bool] = None

    @classmethod
    def from_json(cls, d: JsonObject) -> "Element":
        def opt_str(v: JsonValue) -> Optional[str]:
            return v if isinstance(v, str) else None

        def opt_bool(v: JsonValue) -> Optional[bool]:
            return v if isinstance(v, bool) else None

        tag = d.get("testTag") or d.get("test_tag") or ""
        return cls(
            test_tag=tag if isinstance(tag, str) else "",
            text=opt_str(d.get("text")),
            input_value=opt_str(d.get("inputValue")),
            can_click=opt_bool(d.get("canClick")),
            can_input=opt_bool(d.get("canInput")),
        )


@dataclass
class AutomationScreen:
    """A live connection to one running app's automation server."""

    base_url: str = "http://127.0.0.1:8091"
    timeout: float = 10.0
    trace: List[str] = field(default_factory=list)

    def _call(self, method: str, route: str, body: Optional[JsonObject] = None) -> Answer:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{self.base_url}{route}", data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise ScreenError(f"{method} {route} -> HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:400]}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ScreenError(f"{method} {route} -> no answer from {self.base_url}: {e}") from None
        self.trace.append(f"{method} {route}")
        if not raw.strip():
            return None
        try:
            parsed: Answer = json.loads(raw)
        except json.JSONDecodeError:
            return raw
        if isinstance(parsed, dict) and parsed.get("success") is False:
            raise ScreenError(f"{method} {route} -> {parsed.get('error') or parsed}")
        return parsed

    # reads

    def health(self) -> JsonObject:
        r = self._call("GET", "/health")
        return r if isinstance(r, dict) else {}

    def screen(self) -> str:
        r = self._call("GET", "/screen")
        if isinstance(r, dict):
            v = r.get("screen") or r.get("currentScreen") or ""
            return v if isinstance(v, str) else ""
        return r.strip() if isinstance(r, str) else ""

    def state(self) -> JsonObject:
        r = self._call("GET", "/state")
        return r if isinstance(r, dict) else {}

    def _read_tree(self) -> List[Element]:
        r = self._call("GET", "/tree")
        raw = r.get("elements", []) if isinstance(r, dict) else (r if isinstance(r, list) else [])
        return [Element.from_json(e) for e in (raw if isinstance(raw, list) else []) if isinstance(e, dict)]

    def tree(self) -> List[Element]:
        """What is on screen, after the question about the router's port has been answered with "not now"."""
        elements = self._read_tree()
        if not any(e.test_tag == ROUTER_NOT_NOW for e in elements):
            return elements
        try:
            self._call("POST", "/click", {"testTag": ROUTER_NOT_NOW})
        except ScreenError:
            return elements  # not pressable yet, or gone already: the next read sees it
        time.sleep(0.5)
        return self._read_tree()

    # writes

    def click(self, tag: str) -> Answer:
        if tag in ROUTER_YES and os.environ.get(ROUTER_YES_ENV) != "1":
            raise ScreenError(f"refused: {tag} opens a port on the router of whoever runs this ({ROUTER_YES_ENV}=1 allows it)")
        return self._call("POST", "/click", {"testTag": tag})

    def input(self, tag: str, text: str) -> Answer:
        return self._call("POST", "/input", {"testTag": tag, "text": text, "clearFirst": True})

    def scroll_to(self, tag: str, direction: str = "down") -> Answer:
        return self._call("POST", "/scroll", {"testTag": tag, "direction": direction, "amount": 300})

    def inject_file(self, name: str, media_type: str, data: bytes, target: str = "files") -> Answer:
        body: JsonObject = {
            "filename": name,
            "mediaType": media_type,
            "dataBase64": base64.b64encode(data).decode("ascii"),
            "sizeBytes": len(data),
        }
        if target != "chat":
            body["target"] = target
        return self._call("POST", "/inject-file", body)

    def navigate(self, screen: str) -> Answer:
        return self._call("POST", "/navigate", {"screen": screen})

    def screenshot(self, path: str) -> bool:
        """A PNG of the screen at `path`, and True only when the file is there.

        The app writes the file itself, in ITS working directory, so it is handed an absolute path: the engine's
        stills name theirs relative to the run (capture/stills/<moment>/<device>.png), and a desktop app started
        in the leg's work directory wrote them where nobody read them (run 50665573472: "answered, and no file was
        written", 0 of 8 moments on every leg). A phone app cannot write to the runner at all, so when no file
        appears the picture is taken from outside: adb's screencap, or the simulator's (the leg the host exported).
        """
        target = Path(path).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._call("POST", "/screenshot", {"path": str(target)})
        except ScreenError:
            pass
        if target.is_file() and target.stat().st_size > 0:
            return True
        return _device_screenshot(target)

    # waits

    def wait_for_server(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        last = ""
        while time.monotonic() < deadline:
            try:
                self.health()
                return
            except ScreenError as e:
                last = str(e)
                time.sleep(1.0)
        raise ScreenError(f"the automation server never answered within {timeout:.0f}s: {last}")

    def wait_for_ui(self, timeout: float) -> int:
        """The number of elements once the app has composed something (the server answers before the window)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                n = len(self.tree())
                if n > 0:
                    return n
            except ScreenError:
                pass
            time.sleep(0.5)
        return 0

    def wait_for_any_screen(self, screens: frozenset[str], timeout: float) -> str:
        deadline = time.monotonic() + timeout
        seen: List[str] = []
        while time.monotonic() < deadline:
            try:
                cur = self.screen()
            except ScreenError:
                cur = "<no answer>"
            if cur in screens:
                return cur
            if not seen or seen[-1] != cur:
                seen.append(cur)
            time.sleep(0.5)
        raise ScreenError(
            f"none of {sorted(screens)} was reached within {timeout:.0f}s (saw: {' -> '.join(seen) or '<none>'})"
        )
