"""CIRISAgent's implementations of the CIRISHarness ports (ciris_harness.harness_ports). Not engine: this stays here.

The manifest (`ciris-harness.json`, member `adapters`) names this module. The engine imports it the first time it
needs a host part and calls `register_host()`; the resolve job calls `pins()`. Everything heavy is imported inside
the function that needs it, so registering costs nothing.

  screen     harness_screen.AutomationScreen: the app's automation server (the CIRISClient app's, same routes, same
             tags), for the card first run once the cards reach this repo (see ciris-harness.json, `cards_bundle`)
  navigator  the app's own /navigate route, then a wait for that screen
  platform   AgentDesktopHost on linux; every other platform raises the engine's StepUnimplemented at `boot`, by
             name, until its bring-up is ported (five-platform-modular-qa.yml still carries it)
  pins()     what `pin` means here for the reusable workflow's `resolve`: the ciris-server and ciris-client versions
             requirements.txt pins, each mapped to the commit of its release tag

THE LINUX LEG (what five-platform-modular-qa.yml's linux bring-up does, in the engine's order):

  boot      nothing to boot; the display wrapper (`xvfb-run`, which the setup hook .github/actions/harness-platform
            installs) and a Java 17+ must exist. Sets leg.vars incidents_log / llm_args, before the mesh clock,
            because the log gate measures {incidents_log} as the clock starts.
  install   the agent wheel tools/dev/harness_build.py built and installed, with the client uber-jar vendored in;
            checked here (the jar, ciris_engine importable) and named in the record.
  node      the agent's app EMBEDS its backend: the agent API on :8080 (which also proxies the node), started from
            this checkout as five-platform-modular-qa.yml's desktop-setup did (main.py --adapter api, a fresh
            CIRIS_HOME in the leg's work directory, CIRIS_TESTING_MODE, the identity TTL the engine derived, and the
            LLM flags: --mock-llm unless the run names a model). The ports are proven free first (free_ports.py).
  launch    the desktop jar under xvfb-run with CIRIS_TEST_MODE, the automation server on :8091, CIRIS_API_URL and
            CIRIS_NODE_URL at the agent (desktop_launcher.desktop_app_env), and the same CIRIS_HOME.
  health    the automation server answers and has composed a UI, and GET :8080/v1/system/health answers.
  entry     the app reached an entry screen (Setup for a fresh home), a screenshot in the evidence.
  teardown  the app and the agent stopped by their process groups (pidfiles, so a fresh instance can do it), the
            ports freed, the agent's logs and the app's log copied into the evidence. Safe twice, and on a leg that
            never started.

With-AI (`ai`) is not here yet: a with-AI leg is `unimplemented` by name (the engine's rule), never a mock run.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional, Protocol, Tuple

from tools.qa_runner.harness_screen import ENTRY_SCREENS, AutomationScreen, ScreenError

if TYPE_CHECKING:  # the engine is installed in the harness's jobs, not in the agent's own environment
    from ciris_harness.harness_ports import Host

ROOT = Path(__file__).resolve().parents[2]
AGENT_PORT = 8080
TEST_PORT = 8091
#: Every port a previous app, agent or node may still hold (five-platform-modular-qa.yml's teardown list).
PORTS = (AGENT_PORT, 9091, TEST_PORT, 4242, 4243)
PLATFORMS = ("linux", "windows", "macos", "android", "ios")
DESKTOP = ("linux", "windows", "macos")
AGENT_PID, APP_PID = "agent.pid", "app.pid"


class LegFailed(RuntimeError):
    """A step did not do what it says; the message is the record's."""


class LegLike(Protocol):
    """The engine's `platform_leg.Leg`, as far as this host reads and writes it."""

    platform: str
    work: Path
    evidence: Path
    test_url: str
    node_url: str
    node_env: dict[str, str]
    vars: dict[str, str]
    info: dict[str, str]


def _unimplemented(why: str) -> Exception:
    """The engine's StepUnimplemented (the leg is `unimplemented`, by name), imported when a leg asks."""
    from ciris_harness.platform_leg import StepUnimplemented  # noqa: PLC0415

    return StepUnimplemented(why)


@dataclass(frozen=True)
class LegPaths:
    """Where one leg keeps its things: everything under the engine's work and evidence directories."""

    work: Path
    evidence: Path

    @property
    def home(self) -> Path:
        return self.work / "ciris-home"

    @property
    def incidents_log(self) -> Path:
        return self.home / "logs" / "incidents_latest.log"

    @property
    def agent_log(self) -> Path:
        return self.evidence / "agent.log"

    @property
    def app_log(self) -> Path:
        return self.evidence / "desktop-app.log"


def _http_ok(url: str, timeout: float = 3.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return 200 <= r.status < 300
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _tail(path: Path, chars: int = 800) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-chars:]
    except OSError:
        return f"<{path.name} unreadable>"


# ─── processes ────────────────────────────────────────────────────────────────


def _start(argv: List[str], env: dict[str, str], log: Path, pidfile: Path, work_root: Path) -> "subprocess.Popen[bytes]":
    """A process in its own group, its output in `log`, its pid in `pidfile`, registered with the engine's teardown."""
    log.parent.mkdir(parents=True, exist_ok=True)
    pidfile.parent.mkdir(parents=True, exist_ok=True)
    with log.open("wb") as fh:
        proc = subprocess.Popen(
            argv, cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT, env=env,
            start_new_session=True,
        )
    pidfile.write_text(str(proc.pid), encoding="utf-8")
    try:
        from ciris_harness import teardown as engine_teardown  # noqa: PLC0415

        engine_teardown.register_process(work_root, os.getpgid(proc.pid))
    except ImportError:
        pass  # outside the harness (a unit test): our own teardown still stops it by its pidfile
    return proc


def _stop(pidfile: Path, grace_s: float = 20.0) -> str:
    """Stop the process group named by `pidfile`: SIGTERM, then SIGKILL after `grace_s`. Tolerates a gone process."""
    if not pidfile.is_file():
        return "none started"
    try:
        pid = int(pidfile.read_text(encoding="utf-8").strip())
    except ValueError:
        pidfile.unlink(missing_ok=True)
        return "unreadable pidfile removed"
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        pidfile.unlink(missing_ok=True)
        return f"pid {pid} already gone"
    os.killpg(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            pidfile.unlink(missing_ok=True)
            return f"pid {pid} stopped"
        time.sleep(0.5)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    pidfile.unlink(missing_ok=True)
    return f"pid {pid} killed after {grace_s:.0f}s"


def _free_ports(timeout_s: float, label: str) -> Tuple[bool, str]:
    r = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "dev" / "free_ports.py"), *map(str, PORTS),
         "--timeout", f"{timeout_s:.0f}", "--label", label],
        capture_output=True, text=True, timeout=timeout_s + 30,
    )
    return r.returncode == 0, (r.stdout + r.stderr).strip()[-600:]


# ─── the platforms ────────────────────────────────────────────────────────────


class AgentDesktopHost:
    """The agent's desktop app on one runner. Linux only for now; macOS and Windows raise StepUnimplemented at
    `boot` until their differences (no xvfb; the Windows process and path rules) are ported and proven."""

    def __init__(self, platform: str) -> None:
        if platform not in DESKTOP:
            raise LegFailed(f"{platform!r} is not a desktop platform")
        self.platform = platform

    # boot

    def boot(self, leg: LegLike, timeout_s: float) -> str:
        if self.platform != "linux":
            raise _unimplemented(
                f"the agent's {self.platform} desktop leg is not ported to the harness yet "
                "(five-platform-modular-qa.yml still runs it)"
            )
        if not shutil.which("xvfb-run"):
            raise LegFailed("xvfb-run is not installed; the Compose desktop needs a display and a runner has none "
                            "(the setup hook .github/actions/harness-platform installs xvfb)")
        from ciris_engine.desktop_launcher import _check_java_version, find_java  # noqa: PLC0415

        java = find_java()
        if not java:
            raise LegFailed("no Java found (the declaration's `java: \"17\"` sets one up)")
        ok, version = _check_java_version(java)
        if not ok:
            raise LegFailed(f"Java 17+ is required, found {version} at {java}")
        paths = LegPaths(Path(leg.work), Path(leg.evidence))
        # Set before the mesh clock: the log gate measures {incidents_log} as the clock starts (the `node` step).
        leg.vars.update({"incidents_log": str(paths.incidents_log), "llm_args": "--mock-llm",
                         "ciris_home": str(paths.home)})
        leg.info["java"] = f"{java} ({version})"
        return f"no device: the desktop app runs on the runner itself (xvfb-run; Java {version})"

    # install

    def install(self, leg: LegLike, timeout_s: float) -> str:
        from importlib import metadata  # noqa: PLC0415

        from ciris_engine.desktop_launcher import find_desktop_jar  # noqa: PLC0415

        jar = find_desktop_jar()
        if jar is None:
            raise LegFailed("no CIRIS-*.jar in ciris_engine/desktop_app/: tools/dev/harness_build.py desktop "
                            "vendors it from the pinned ciris-client wheel")
        versions = {}
        for dist in ("ciris-agent", "ciris-server", "ciris-client"):
            try:
                versions[dist] = metadata.version(dist)
            except metadata.PackageNotFoundError:
                raise LegFailed(f"{dist} is not installed: tools/dev/harness_build.py desktop installs the agent "
                                "wheel, which requires it") from None
        leg.info.update({"jar": jar.name, **versions, "agent_commit": os.environ.get("GITHUB_SHA", "")})
        paths = LegPaths(Path(leg.work), Path(leg.evidence))
        paths.home.mkdir(parents=True, exist_ok=True)
        return f"ciris-agent {versions['ciris-agent']} (server {versions['ciris-server']}, client " \
               f"{versions['ciris-client']}), {jar.name}; home {paths.home}"

    # node

    def node(self, leg: LegLike, timeout_s: float) -> str:
        paths = LegPaths(Path(leg.work), Path(leg.evidence))
        free, said = _free_ports(min(60.0, timeout_s / 3), "harness node")
        if not free:
            raise LegFailed(f"ports {list(PORTS)} are still held, so an agent started now would not be this run's: {said}")
        env = {
            **os.environ,
            "PYTHONUNBUFFERED": "1",
            "CIRIS_HOME": str(paths.home),
            "CIRIS_TESTING_MODE": "true",
            **leg.node_env,
        }
        argv = [sys.executable, str(ROOT / "main.py"), "--adapter", "api", "--port", str(AGENT_PORT),
                *leg.vars.get("llm_args", "--mock-llm").split()]
        proc = _start(argv, env, paths.agent_log, Path(leg.work) / AGENT_PID, Path(leg.work).parent)
        leg.node_url = f"http://127.0.0.1:{AGENT_PORT}"
        url = f"{leg.node_url}/v1/system/health"
        deadline = time.monotonic() + timeout_s - 5
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise LegFailed(f"the agent exited ({proc.returncode}) before it served: {_tail(paths.agent_log)}")
            if _http_ok(url):
                return f"the agent serves {url} (home {paths.home}, {' '.join(argv[2:])}, TTL {leg.node_env})"
            time.sleep(2)
        raise LegFailed(f"the agent never served {url} within {timeout_s:.0f}s: {_tail(paths.agent_log)}")

    # launch

    def launch(self, leg: LegLike, timeout_s: float) -> str:
        from ciris_engine.desktop_launcher import desktop_app_env, find_desktop_jar, find_java  # noqa: PLC0415

        paths = LegPaths(Path(leg.work), Path(leg.evidence))
        jar, java = find_desktop_jar(), find_java()
        if jar is None or java is None:
            raise LegFailed(f"jar {jar}, java {java}: install and boot checked both, and one is gone")
        env = desktop_app_env(leg.node_url, {
            **os.environ,
            "CIRIS_TEST_MODE": "true",
            "CIRIS_TEST_PORT": str(TEST_PORT),
            "CIRIS_HOME": str(paths.home),
            **leg.node_env,
        })
        # The agent's app embeds the agent, so its wizard draws the "Your agent" step: the card context's mode is
        # `agent` (CSD-083), with or without a model. The engine reads it for mode `run`; a caller's own value wins.
        os.environ.setdefault("HARNESS_CARD_MODE", "agent")
        argv = ["xvfb-run", "-a", "-s", "-screen 0 1600x1200x24", java, "-jar", str(jar)]
        proc = _start(argv, env, paths.app_log, Path(leg.work) / APP_PID, Path(leg.work).parent)
        leg.test_url = f"http://127.0.0.1:{TEST_PORT}"
        time.sleep(min(3.0, timeout_s / 10))
        if proc.poll() is not None:
            raise LegFailed(f"the desktop app exited ({proc.returncode}) at launch: {_tail(paths.app_log)}")
        return f"{jar.name} under xvfb-run, test mode on {leg.test_url}, the agent at {leg.node_url}"

    # health

    def health(self, leg: LegLike, timeout_s: float) -> str:
        paths = LegPaths(Path(leg.work), Path(leg.evidence))
        drv = AutomationScreen(base_url=leg.test_url)
        start = time.monotonic()
        try:
            drv.wait_for_server(timeout=timeout_s * 0.6)
        except ScreenError as e:
            raise LegFailed(f"{e}; the app said: {_tail(paths.app_log)}") from None
        left = max(5.0, timeout_s - (time.monotonic() - start) - 5)
        n = drv.wait_for_ui(timeout=left)
        if n == 0:
            raise LegFailed(f"the automation server answers and the app composed nothing in {left:.0f}s: "
                            f"{_tail(paths.app_log)}")
        if not _http_ok(f"{leg.node_url}/v1/system/health"):
            raise LegFailed(f"the agent stopped answering {leg.node_url}/v1/system/health: {_tail(paths.agent_log)}")
        return f"the automation server answers at {leg.test_url} ({n} elements drawn); the agent is healthy"

    # entry

    def entry(self, leg: LegLike, timeout_s: float) -> str:
        drv = AutomationScreen(base_url=leg.test_url)
        try:
            landed = drv.wait_for_any_screen(ENTRY_SCREENS, timeout=max(5.0, timeout_s - 10))
        except ScreenError as e:
            raise LegFailed(str(e)) from None
        shot = Path(leg.evidence) / "entry.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        took = drv.screenshot(str(shot.resolve()))
        tags = sorted(e.test_tag for e in drv.tree() if e.test_tag)
        leg.info.update({"entry_screen": landed, "entry_tags": ", ".join(tags[:60])})
        return f"entry {landed} ({len(tags)} tags drawn; screenshot {'taken' if took else 'declined'})"

    # teardown

    def teardown(self, leg: LegLike, timeout_s: float) -> str:
        notes: List[str] = []
        paths = LegPaths(Path(leg.work), Path(leg.evidence))

        def part(name: str, fn: "PartFn") -> None:
            try:
                notes.append(f"{name}: {fn()}")
            except Exception as e:  # noqa: BLE001 - one part failing must not hide the others
                notes.append(f"{name}: {type(e).__name__}: {e}")

        part("app", lambda: _stop(Path(leg.work) / APP_PID))
        part("agent", lambda: _stop(Path(leg.work) / AGENT_PID))
        part("ports", lambda: _free_ports(30.0, "harness teardown")[1].splitlines()[-1:][0]
             if Path(leg.work).exists() else "nothing started")
        part("logs", lambda: _copy_logs(paths))
        return "; ".join(notes)


class PartFn(Protocol):
    def __call__(self) -> str: ...


def _copy_logs(paths: LegPaths) -> str:
    src = paths.home / "logs"
    if not src.is_dir():
        return "no agent logs"
    dest = paths.evidence / "agent-logs"
    shutil.copytree(src, dest, dirs_exist_ok=True)
    return f"{sum(1 for p in dest.rglob('*') if p.is_file())} file(s) to {dest.name}/"


class NotPortedHost:
    """A platform whose bring-up is not ported yet: StepUnimplemented at `boot`, nothing to tear down."""

    WHY = {
        "android": "the emulator, the APK with the client .aar, `adb install`, and the identity TTL into the app (am "
                   "start takes no environment: a system property or sentinel is needed)",
        "ios": "the simulator app built by apps/ios/scripts/rebuild_and_deploy.sh, `simctl install`, SIMCTL_CHILD_* "
               "test mode, and the substrate bundle",
    }

    def __init__(self, platform: str) -> None:
        self.platform = platform

    def boot(self, leg: LegLike, timeout_s: float) -> str:
        raise _unimplemented(f"the agent's {self.platform} leg is not ported to the harness yet: "
                             f"{self.WHY.get(self.platform, 'no bring-up')}")

    def _never(self, leg: LegLike, timeout_s: float) -> str:
        raise LegFailed("unreachable: boot is unimplemented on this platform")

    install = node = launch = health = entry = _never

    def teardown(self, leg: LegLike, timeout_s: float) -> str:
        return "nothing was started"


# ─── the ports ────────────────────────────────────────────────────────────────


def platform(name: str) -> "AgentDesktopHost | NotPortedHost":
    if name not in PLATFORMS:
        raise LegFailed(f"CIRISAgent has no {name!r} leg")
    return AgentDesktopHost(name) if name in DESKTOP else NotPortedHost(name)


def screen(base_url: str) -> AutomationScreen:
    return AutomationScreen(base_url=base_url)


def navigator(has_agent: bool = False) -> "NavigateFn":
    """Reach a card's screen through the app's own /navigate route."""

    def go(drv: AutomationScreen, other: dict[str, str]) -> Optional[str]:
        target = other.get("screen") or ""
        if not target:
            return "no screen named"
        try:
            drv.navigate(target)
            drv.wait_for_any_screen(frozenset({target}), timeout=30.0)
        except ScreenError as e:
            return str(e)
        return None

    return go


class NavigateFn(Protocol):
    def __call__(self, drv: AutomationScreen, other: dict[str, str]) -> Optional[str]: ...


def register_host() -> "Host":
    from ciris_harness import harness_ports as ports  # noqa: PLC0415

    return ports.register("CIRISAgent", screen=screen, navigator=navigator, platform=platform)


# ─── pins ─────────────────────────────────────────────────────────────────────

#: requirements.txt name -> (harness component, the repository whose release tag carries the version)
PINNED = {"ciris-server": ("server", "CIRISAI/CIRISServer"), "ciris-client": ("client", "CIRISAI/CIRISClient")}


def _requirement_pin(name: str) -> str:
    from tools.dev.harness_build import pinned  # noqa: PLC0415

    return pinned(name, ROOT / "requirements.txt")


def pins() -> dict[str, Tuple[str, str]]:
    """{component: (label, commit)}: each pin requirements.txt records, as the release tag `v<version>` of its
    repository and that tag's commit (read with `gh`, the resolve job's GH_TOKEN)."""
    from ciris_harness import components as comp  # noqa: PLC0415

    out: dict[str, Tuple[str, str]] = {}
    for dist, (component, repo) in PINNED.items():
        tag = f"v{_requirement_pin(dist)}"
        out[component] = (tag, comp.gh_commit(repo, tag))
    return out


def main(argv: Optional[List[str]] = None) -> int:
    """`python3 -m tools.qa_runner.harness_adapters pins`: print what `pin` resolves to (needs `gh` and the engine)."""
    args = argv if argv is not None else sys.argv[1:]
    if args[:1] == ["pins"]:
        print(json.dumps(pins(), indent=1))
        return 0
    print("usage: python3 -m tools.qa_runner.harness_adapters pins", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
