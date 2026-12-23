"""CIRISAgent's implementations of the CIRISHarness ports (ciris_harness.harness_ports). Not engine: this stays here.

The manifest (`ciris-harness.json`, member `adapters`) names this module. The engine imports it the first time it
needs a host part and calls `register_host()`. What `pin` means for the server and the client is the manifest's
`pins` member (read from requirements.txt), so the resolve job never imports this module. Everything heavy is
imported inside the function that needs it, so registering costs nothing.

  screen     harness_screen.AutomationScreen: the app's automation server (the CIRISClient app's, same routes, same
             tags), which the card first run drives (the cards from ciris-harness.json `cards_bundle`)
  navigator  the app's own /navigate route, then a wait for that screen
  platform   AgentDesktopHost on linux, macos and windows; IOSHost on ios (the simulator) and AndroidHost on
             android (the emulator): their docstrings say what each step does

THE DESKTOP LEGS (what five-platform-modular-qa.yml's desktop bring-up does, in the engine's order). macOS and
Windows differ from Linux only in the display (their runners have a desktop session, so no xvfb-run) and in
processes on Windows (a process group stopped with `taskkill /T`; the venv's `Scripts\\python.exe`):

  boot      nothing to boot; a Java 17+ must exist, and on Linux the display wrapper (`xvfb-run`, which the setup
            hook .github/actions/harness-platform installs). Sets leg.vars incidents_log / llm_args, before the mesh clock,
            because the log gate measures {incidents_log} as the clock starts.
  install   the run's own agent wheel (`agent: build`; the manifest's build.agent, HARNESS_AGENT_WHEEL), the desktop
            jar inside it, pip-installed into a venv under the leg's work directory: the wheel a user receives, not
            this checkout. Its versions and jar are read from that venv and named in the record.
  node      the agent's app EMBEDS its backend: the agent API on :8080 (which also proxies the node), started from
            that venv as five-platform-modular-qa.yml's desktop-setup did (`-m main --adapter api`, a fresh
            CIRIS_HOME in the leg's work directory, CIRIS_TESTING_MODE, the identity TTL the engine derived, and
            --mock-llm), outside the checkout and without its PYTHONPATH. The ports are proven free first.
            The engine's node_url is the node the agent folds in (:4243): it keeps serving after a run-without-AI
            first run hands the process to it and :8080 goes away. The app, the suites and leg.agent_url use :8080.
  launch    the wheel's desktop jar (under xvfb-run on Linux) with CIRIS_TEST_MODE, the automation server on :8091,
            CIRIS_API_URL and CIRIS_NODE_URL as the product sets them (desktop_launcher.desktop_app_env), the same CIRIS_HOME.
  health    the automation server answers and has composed a UI, and GET :8080/v1/system/health answers.
  entry     the app reached an entry screen (Setup for a fresh home), a screenshot in the evidence.
  teardown  the app and the agent stopped by their process groups (pidfiles, so a fresh instance can do it), the
            ports freed, the agent's logs and the app's log copied into the evidence. Safe twice, and on a leg that
            never started.

  ai        (a with-AI first run) the mock model (`model: mock:<name>`): the agent `node` started already runs with
            --mock-llm, so this hands the engine that agent (leg.agent_url). A real provider
            (`model: openrouter:<model id>`): `node` started the agent with NO model, as a person's install
            starts, and the card first run types the provider, the model and the key into the wizard; it never
            falls back to mock.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional, Protocol, Tuple, Union

from tools.qa_runner import harness_lifecycle as lifecycle_part
from tools.qa_runner.harness_screen import ENTRY_SCREENS, AutomationScreen, ScreenError

if TYPE_CHECKING:  # the engine is installed in the harness's jobs, not in the agent's own environment
    from ciris_harness.harness_ports import Host

ROOT = Path(__file__).resolve().parents[2]
AGENT_PORT = 8080
#: The node the agent folds in (ciris-server's read API). After a run-without-AI first run the agent hands its
#: process to the node and :8080 goes away ([RUN-WITHOUT-AI], CIRISAgent#1149); the node stays here throughout.
NODE_PORT = 4243
TEST_PORT = 8091
#: Every port a previous app, agent or node may still hold (five-platform-modular-qa.yml's teardown list).
PORTS = (AGENT_PORT, 9091, TEST_PORT, 4242, 4243)
PLATFORMS = ("linux", "windows", "macos", "android", "ios")
DESKTOP = ("linux", "windows", "macos")
AGENT_PID, APP_PID = "agent.pid", "app.pid"
#: The folder a desktop leg's home is in (LegPaths.home says why it is this name).
HOME_NAME = "franc"
IS_WINDOWS = os.name == "nt"
#: The harness's mock-model provider (ciris_harness.with_ai.MOCK): `mock:<name>` is a with-AI run on the mock model.
MOCK_PROVIDER = "mock"


def wants_mock(leg: "LegLike") -> bool:
    """Whether this leg's agent starts on the mock model. Only a real provider asked for by name
    (`model: <provider>:<model id>`) starts it without: then the wizard sets the model, as on a person's install.
    The engine sets leg.model before bring-up; HARNESS_MODEL is the same text on the leg step, read when a host
    part runs before the engine has filled leg.model in."""
    provider = str((getattr(leg, "model", None) or {}).get("provider", ""))
    if not provider:
        provider = os.environ.get("HARNESS_MODEL", "").partition(":")[0]
    return provider in ("", MOCK_PROVIDER)


def llm_args(leg: "LegLike") -> str:
    return "--mock-llm" if wants_mock(leg) else ""


def _live_ai(leg: "LegLike", agent: str, how: str) -> str:
    """The `ai` part on a real provider: the agent must be up and must NOT be on the mock model."""
    if "--mock-llm" in leg.vars.get("llm_args", "").split():
        raise LegFailed(f"{leg.model.get('asked', 'a real provider')!r} was asked for and the agent was started "
                        "on the mock model; a live leg never runs on mock")
    if not agent or not _answers(f"{agent}/v1/system/health"):
        raise LegFailed(f"the agent at {agent or '(not started)'} does not answer /v1/system/health")
    leg.agent_url = agent
    leg.info["model_asked"] = f"{leg.model.get('provider', '')}:{leg.model.get('id', '')}"
    return (f"the agent at {agent} was started with no model ({how}); the card first run types "
            f"{leg.model.get('provider', '')}:{leg.model.get('id', '')} and its key into the wizard")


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
    model: dict[str, str]
    agent_url: str
    builds: dict[str, dict[str, object]]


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
        """The leg's CIRIS home. Its name starts with `f` on purpose: on Windows the path then holds a backslash
        followed by `f`, which a settings file read with escapes turns into a form feed. That stopped every start for
        one person across three releases (the data folder could not be made: WinError 123). The check that held a home
        of this shape has not run since 3.0.10 (windows-desktop-ui.yml drives buttons the app no longer has), so
        every desktop leg does."""
        return self.work / HOME_NAME

    @property
    def incidents_log(self) -> Path:
        return self.home / "logs" / "incidents_latest.log"

    @property
    def venv(self) -> Path:
        return self.work / "agent-venv"

    @property
    def python(self) -> Path:
        return self.venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

    @property
    def agent_log(self) -> Path:
        return self.evidence / "agent.log"

    @property
    def app_log(self) -> Path:
        return self.evidence / "desktop-app.log"


def _answers(url: str, within_s: float = 30.0) -> bool:
    """`url` answers 200 within `within_s`, asked again while it does not. One 3 s ask is not a reading of a phone's
    agent: on a CI emulator it missed a healthy agent that was busy loading the setup screen's adapters (run
    50667551922, android `ai`: health passed 8 s before and the agent logged requests 3 s before)."""
    deadline = time.monotonic() + within_s
    while True:
        if _http_ok(url, timeout=5.0):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(2.0)


def _http_ok(url: str, timeout: float = 3.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return bool(200 <= r.status < 300)
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _tail(path: Path, chars: int = 800) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-chars:]
    except OSError:
        return f"<{path.name} unreadable>"


# ─── processes ────────────────────────────────────────────────────────────────


def _agent_env() -> dict[str, str]:
    """The runner's environment without the checkout on PYTHONPATH (the harness's jobs put it there): the installed
    wheel, not this source tree, is what runs. Every process the host starts is a harness run, so it carries a run
    kind (CIRIS_TRACE_RUN_KIND, CIRISAgent#1245): the harness job's own (`qa`), else `qa`."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["CIRIS_TRACE_RUN_KIND"] = env.get("CIRIS_TRACE_RUN_KIND", "").strip() or "qa"
    return env


@dataclass(frozen=True)
class InstalledAgent:
    """What the installed wheel says about itself, read with its own interpreter."""

    agent: str
    server: str
    client: str
    jar: str


#: Run by the venv's interpreter: the three versions and the jar the installed ciris_engine finds.
_FACTS = (
    "import json\n"
    "from importlib import metadata\n"
    "from ciris_engine.desktop_launcher import find_desktop_jar\n"
    "def v(d):\n"
    "    try:\n"
    "        return metadata.version(d)\n"
    "    except metadata.PackageNotFoundError:\n"
    "        return ''\n"
    "jar = find_desktop_jar()\n"
    "print(json.dumps({'agent': v('ciris-agent'), 'server': v('ciris-server'), 'client': v('ciris-client'),"
    " 'jar': str(jar) if jar else ''}))\n"
)


def _installed_facts(python: Path, timeout_s: float) -> InstalledAgent:
    r = subprocess.run([str(python), "-c", _FACTS], capture_output=True, text=True, env=_agent_env(),
                       cwd=str(python.parent), timeout=timeout_s)
    if r.returncode != 0:
        raise LegFailed(f"the installed agent could not say what it is (exit {r.returncode}): {r.stderr[-600:]}")
    try:
        doc = json.loads(r.stdout.strip().splitlines()[-1])
        facts = InstalledAgent(agent=str(doc["agent"]), server=str(doc["server"]), client=str(doc["client"]),
                               jar=str(doc["jar"]))
    except (ValueError, KeyError, IndexError):
        raise LegFailed(f"the installed agent answered {r.stdout[-300:]!r}, not its facts") from None
    missing = [n for n, v in (("ciris-agent", facts.agent), ("ciris-server", facts.server),
                              ("ciris-client", facts.client)) if not v]
    if missing:
        raise LegFailed(f"the agent wheel installed without {missing}")
    return facts


#: Run by the venv's interpreter: desktop_launcher.desktop_app_env (the ONE definition of the app's environment) of
#: the base environment on stdin, for the node URL in argv[1].
_APP_ENV = (
    "import json, sys\n"
    "from ciris_engine.desktop_launcher import desktop_app_env\n"
    "print(json.dumps(desktop_app_env(sys.argv[1], json.load(sys.stdin))))\n"
)


def _installed_app_env(python: Path, node_url: str, base: dict[str, str]) -> dict[str, str]:
    """The app's environment as the installed agent defines it. The host's own process never imports ciris_engine:
    the harness's Python has the harness and PyYAML, not the agent's dependencies."""
    r = subprocess.run([str(python), "-c", _APP_ENV, node_url], input=json.dumps(base), capture_output=True,
                       text=True, env=_agent_env(), cwd=str(python.parent), timeout=60)
    if r.returncode != 0:
        raise LegFailed(f"the installed agent's desktop_app_env failed (exit {r.returncode}): {r.stderr[-600:]}")
    try:
        doc = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise LegFailed(f"desktop_app_env answered {r.stdout[-300:]!r}, not an environment") from None
    if not isinstance(doc, dict):
        raise LegFailed(f"desktop_app_env answered {type(doc).__name__}, not an environment")
    return {str(k): str(v) for k, v in doc.items()}


def find_java() -> str:
    """JAVA_HOME's java (the declaration's `java: "17"` sets it up), else `java` on PATH; "" when neither."""
    home = os.environ.get("JAVA_HOME", "")
    if home:
        exe = Path(home) / "bin" / ("java.exe" if os.name == "nt" else "java")
        if exe.is_file():
            return str(exe)
    return shutil.which("java") or ""


def java_major(java: str) -> Tuple[int, str]:
    """(major version, the `java -version` line that says it); (0, what it said) when it says none."""
    try:
        r = subprocess.run([java, "-version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 0, str(e)
    out = r.stderr or r.stdout
    for line in out.splitlines():
        m = re.search(r'version "(\d+)', line)
        if m:
            return int(m.group(1)), line.strip()
    return 0, out.strip()[:200]


def agent_wheel(leg: "LegLike") -> Path:
    """The run's own agent wheel: the engine's leg.builds["agent"], else HARNESS_AGENT_WHEEL. A leg without one is
    `unimplemented`: this host installs the agent the run built (`agent: build`), never this checkout."""
    built = (getattr(leg, "builds", None) or {}).get("agent") or {}
    path = str(built.get("wheel") or "") or os.environ.get("HARNESS_AGENT_WHEEL", "")
    if not path:
        raise _unimplemented("the agent desktop leg installs the run's own agent wheel, and this run built none "
                             "(the caller's `agent` is not `build`; ciris-harness.json build.agent)")
    wheel = Path(path)
    if not wheel.is_file():
        raise LegFailed(f"the run's agent wheel {wheel} is not a file")
    return wheel


def _start(argv: List[str], env: dict[str, str], log: Path, pidfile: Path, work_root: Path,
           cwd: Path = ROOT) -> "subprocess.Popen[bytes]":
    """A process in its own group, its output in `log`, its pid in `pidfile`, registered with the engine's teardown.

    POSIX: a new session (its pgid is its pid), registered with the engine's teardown, which stops process groups.
    Windows: a new process group (CREATE_NEW_PROCESS_GROUP), not registered: the engine's teardown has no killpg
    there and says the job's end stops them. Our own teardown stops the tree with `taskkill /T` (`_stop`)."""
    log.parent.mkdir(parents=True, exist_ok=True)
    pidfile.parent.mkdir(parents=True, exist_ok=True)
    with log.open("wb") as fh:
        if IS_WINDOWS:
            proc = subprocess.Popen(
                argv, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT, env=env,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
        else:
            proc = subprocess.Popen(
                argv, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT, env=env,
                start_new_session=True,
            )
    pidfile.write_text(str(proc.pid), encoding="utf-8")
    if not IS_WINDOWS:
        try:
            from ciris_harness import teardown as engine_teardown  # noqa: PLC0415

            engine_teardown.register_process(work_root, os.getpgid(proc.pid))
        except ImportError:
            pass  # outside the harness (a unit test): our own teardown still stops it by its pidfile
    return proc


def _group_runs(pgid: int) -> bool:
    """Is anything in the group still running? A process that ended and was not yet waited for by its parent (this
    one, or the leg's) still takes a signal: agents that closed in 6 s were reported killed after 60 (run
    51113576957)."""
    try:
        os.waitpid(pgid, os.WNOHANG)
    except (ChildProcessError, OSError):
        pass  # not our child, or collected already
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # macOS says so of a group with only ended processes left in it (run 51328509520): their states decide
    from tools.qa_runner.platform_procs import group_states  # noqa: PLC0415

    states = group_states(pgid)
    return True if states is None else any(state != "Z" for state in states)


def _stop(pidfile: Path, grace_s: float = 20.0) -> str:
    """Stop the process group named by `pidfile`: SIGTERM, then SIGKILL after `grace_s`. Tolerates a gone process."""
    if not pidfile.is_file():
        return "none started"
    try:
        pid = int(pidfile.read_text(encoding="utf-8").strip())
    except ValueError:
        pidfile.unlink(missing_ok=True)
        return "unreadable pidfile removed"
    if IS_WINDOWS:
        return _stop_windows(pidfile, pid, grace_s)
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        pidfile.unlink(missing_ok=True)
        return f"pid {pid} already gone"
    os.killpg(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        if not _group_runs(pgid):
            pidfile.unlink(missing_ok=True)
            return f"pid {pid} stopped"
        time.sleep(0.5)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        if _group_runs(pgid):
            raise
    pidfile.unlink(missing_ok=True)
    return f"pid {pid} killed after {grace_s:.0f}s"


def _windows_alive(pid: int) -> bool:
    r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, timeout=30)
    return str(pid) in r.stdout


def _stop_windows(pidfile: Path, pid: int, grace_s: float) -> str:
    """The process tree under `pid`: `taskkill /T` (asks each window to close), then `/T /F` after `grace_s`."""
    if not _windows_alive(pid):
        pidfile.unlink(missing_ok=True)
        return f"pid {pid} already gone"
    subprocess.run(["taskkill", "/T", "/PID", str(pid)], capture_output=True, timeout=30)
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        if not _windows_alive(pid):
            pidfile.unlink(missing_ok=True)
            return f"pid {pid} stopped"
        time.sleep(0.5)
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, timeout=30)
    pidfile.unlink(missing_ok=True)
    return f"pid {pid} killed (taskkill /T /F) after {grace_s:.0f}s"


def _free_ports(timeout_s: float, label: str) -> Tuple[bool, str]:
    r = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "dev" / "free_ports.py"), *map(str, PORTS),
         "--timeout", f"{timeout_s:.0f}", "--label", label],
        capture_output=True, text=True, timeout=timeout_s + 30,
    )
    return r.returncode == 0, (r.stdout + r.stderr).strip()[-600:]


# ─── the platforms ────────────────────────────────────────────────────────────


class AgentDesktopHost:
    """The agent's desktop app on one runner: Linux, macOS or Windows. One class; the differences are the display
    (Linux has none, so the jar runs under xvfb-run; macOS and Windows runners have a desktop session) and processes
    (Windows: a process group, `taskkill /T` to stop it, `Scripts\\python.exe` in the venv)."""

    def __init__(self, platform: str) -> None:
        if platform not in DESKTOP:
            raise LegFailed(f"{platform!r} is not a desktop platform")
        self.platform = platform

    # boot

    def boot(self, leg: LegLike, timeout_s: float) -> str:
        if self.platform == "linux" and not shutil.which("xvfb-run"):
            raise LegFailed("xvfb-run is not installed; the Compose desktop needs a display and a runner has none "
                            "(the setup hook .github/actions/harness-platform installs xvfb)")
        java = find_java()
        if not java:
            raise LegFailed("no Java found (the declaration's `java: \"17\"` sets one up)")
        major, version = java_major(java)
        if major < 17:
            raise LegFailed(f"Java 17+ is required, found {version!r} at {java}")
        paths = LegPaths(Path(leg.work), Path(leg.evidence))
        # Set before the mesh clock: the log gate measures {incidents_log} as the clock starts (the `node` step).
        leg.vars.update({"incidents_log": str(paths.incidents_log), "llm_args": llm_args(leg),
                         "ciris_home": str(paths.home), "java": java, "serial": ""})  # serial: a phone leg's
        leg.info["java"] = f"{java} ({version})"
        display = "xvfb-run" if self.platform == "linux" else "the runner's desktop session"
        return f"no device: the desktop app runs on the runner itself ({display}; Java {version})"

    # install

    def install(self, leg: LegLike, timeout_s: float) -> str:
        wheel = agent_wheel(leg)
        paths = LegPaths(Path(leg.work), Path(leg.evidence))
        deadline = time.monotonic() + timeout_s - 10
        steps = [
            [sys.executable, "-m", "venv", str(paths.venv)],
            [str(paths.python), "-m", "pip", "install", "--quiet", "--disable-pip-version-check", str(wheel)],
        ]
        log = Path(leg.evidence) / "agent-install.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        for argv in steps:
            left = deadline - time.monotonic()
            if left <= 0:
                raise LegFailed(f"the install ran out of its {timeout_s:.0f}s before `{' '.join(argv)}`")
            with log.open("ab") as out:
                out.write(f"+ {' '.join(argv)}\n".encode())
                out.flush()
                try:
                    rc = subprocess.run(argv, stdout=out, stderr=subprocess.STDOUT, env=_agent_env(), timeout=left,
                                        cwd=str(leg.work)).returncode
                except subprocess.TimeoutExpired:
                    raise LegFailed(f"`{' '.join(argv)}` did not finish within the install's limit") from None
            if rc != 0:
                raise LegFailed(f"exit {rc}: {' '.join(argv)}: {_tail(log)}")
        facts = _installed_facts(paths.python, timeout_s=max(10.0, deadline - time.monotonic()))
        if not facts.jar:
            raise LegFailed(f"{wheel.name} installed no CIRIS-*.jar in ciris_engine/desktop_app/: the build vendors "
                            "it before the wheel (tools/dev/harness_build.py wheel)")
        leg.vars.update({"agent_python": str(paths.python), "agent_jar": facts.jar, "harness_python": sys.executable})
        leg.info.update({"agent_wheel": wheel.name, "jar": Path(facts.jar).name, "ciris-agent": facts.agent,
                         "ciris-server": facts.server, "ciris-client": facts.client,
                         "agent_commit": os.environ.get("HARNESS_AGENT_BUILT", "")})
        paths.home.mkdir(parents=True, exist_ok=True)
        return (f"{wheel.name} into {paths.venv}: ciris-agent {facts.agent} (server {facts.server}, client "
                f"{facts.client}), {Path(facts.jar).name}; home {paths.home}")

    # node

    def node(self, leg: LegLike, timeout_s: float) -> str:
        paths = LegPaths(Path(leg.work), Path(leg.evidence))
        free, said = _free_ports(min(60.0, timeout_s / 3), "harness node")
        if not free:
            raise LegFailed(f"ports {list(PORTS)} are still held, so an agent started now would not be this run's: {said}")
        python = leg.vars.get("agent_python", "")
        if not python or not Path(python).is_file():
            raise LegFailed(f"no installed agent ({python or 'install did not run'})")
        env = {
            **_agent_env(),
            "PYTHONUNBUFFERED": "1",
            "CIRIS_HOME": str(paths.home),
            "CIRIS_TESTING_MODE": "true",
            **leg.node_env,
        }
        argv = [python, "-m", "main", "--adapter", "api", "--port", str(AGENT_PORT),
                *leg.vars.get("llm_args", llm_args(leg)).split()]
        proc = _start(argv, env, paths.agent_log, Path(leg.work) / AGENT_PID, Path(leg.work).parent,
                      cwd=Path(leg.work))
        agent = f"http://127.0.0.1:{AGENT_PORT}"
        node = f"http://127.0.0.1:{NODE_PORT}"
        leg.vars["agent_url"] = agent
        # The engine's `node_url` is the node: the destination's holds are the node's (setup status, owned nodes),
        # and the node outlives :8080 on the run-without-AI path. The app and the suites talk to the agent.
        leg.node_url = node
        waits = {"agent": f"{agent}/v1/system/health", "node": f"{node}/v1/setup/status"}
        deadline = time.monotonic() + timeout_s - 5
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise LegFailed(f"the agent exited ({proc.returncode}) before it served: {_tail(paths.agent_log)}")
            waits = {k: u for k, u in waits.items() if not _http_ok(u)}
            if not waits:
                return (f"the agent serves {agent} and its node {node} (home {paths.home}, {' '.join(argv[2:])}, "
                        f"TTL {leg.node_env})")
            time.sleep(2)
        raise LegFailed(f"never served within {timeout_s:.0f}s: {sorted(waits.values())}: {_tail(paths.agent_log)}")

    # launch

    def launch(self, leg: LegLike, timeout_s: float) -> str:
        paths = LegPaths(Path(leg.work), Path(leg.evidence))
        jar = Path(leg.vars["agent_jar"]) if leg.vars.get("agent_jar") else None
        java = leg.vars.get("java", "")
        if jar is None or not jar.is_file() or not java:
            raise LegFailed(f"jar {jar}, java {java!r}: install and boot found both, and one is gone")
        env = _installed_app_env(Path(leg.vars["agent_python"]), leg.vars["agent_url"], {
            **_agent_env(),
            "CIRIS_TEST_MODE": "true",
            "CIRIS_TEST_PORT": str(TEST_PORT),
            "CIRIS_HOME": str(paths.home),
            **leg.node_env,
        })
        # The agent's app embeds the agent, so its wizard draws the "Your agent" step: the card context's mode is
        # `agent` (CSD-083), with or without a model. The engine reads it for mode `run`; a caller's own value wins.
        os.environ.setdefault("HARNESS_CARD_MODE", "agent")
        argv = self.app_argv(java, jar)
        proc = _start(argv, env, paths.app_log, Path(leg.work) / APP_PID, Path(leg.work).parent,
                      cwd=Path(leg.work))
        leg.test_url = f"http://127.0.0.1:{TEST_PORT}"
        time.sleep(min(3.0, timeout_s / 10))
        if proc.poll() is not None:
            raise LegFailed(f"the desktop app exited ({proc.returncode}) at launch: {_tail(paths.app_log)}")
        return f"{' '.join([*argv[:-3], 'java'])} -jar {jar.name}, test mode on {leg.test_url}, the agent at " \
               f"{leg.vars['agent_url']}"

    def app_argv(self, java: str, jar: Path) -> List[str]:
        """The desktop app's command line: under xvfb-run on Linux (no display), as is on macOS and Windows."""
        wrap = ["xvfb-run", "-a", "-s", "-screen 0 1600x1200x24"] if self.platform == "linux" else []
        return [*wrap, java, "-jar", str(jar)]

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
        agent = leg.vars["agent_url"]
        if not _answers(f"{agent}/v1/system/health"):
            raise LegFailed(f"the agent stopped answering {agent}/v1/system/health: {_tail(paths.agent_log)}")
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

    # ai (the with-AI first run)

    def ai(self, leg: LegLike, timeout_s: float) -> str:
        if not wants_mock(leg):
            return _live_ai(leg, leg.vars.get("agent_url", ""), "no --mock-llm")
        if "--mock-llm" not in leg.vars.get("llm_args", "").split():
            raise LegFailed(f"the mock model was asked for and the agent was started with {leg.vars.get('llm_args')!r}")
        agent = leg.vars.get("agent_url", "")
        if not agent or not _answers(f"{agent}/v1/system/health"):
            raise LegFailed(f"the agent at {agent or '(not started)'} does not answer /v1/system/health")
        leg.agent_url = agent
        leg.info["model_answered"] = f"mock:{leg.model.get('id', '')} (the agent's --mock-llm)"
        return f"the agent at {leg.agent_url} runs the mock model (--mock-llm); the with-AI first run reads it there"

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


#: The iOS app's bundle id, its CIRIS_HOME inside the data container, and its automation server's port (the
#: simulator shares the runner's loopback, so no forwards: :8080, :4243 and this answer on 127.0.0.1).
IOS_BUNDLE = "ai.ciris.mobile"
IOS_HOME = "Documents/ciris"
IOS_TEST_PORT = 9091


def _simctl(args: List[str], timeout_s: float, env: Optional[dict[str, str]] = None) -> "subprocess.CompletedProcess[str]":
    try:
        return subprocess.run(["xcrun", "simctl", *args], capture_output=True, text=True, timeout=timeout_s, env=env)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(["xcrun", "simctl", *args], 124, "", f"timed out after {timeout_s:.0f}s")


def _said(r: "subprocess.CompletedProcess[str]") -> str:
    return f"exit {r.returncode}: {(r.stderr or r.stdout or '').strip()[-400:]}"


def ios_launch_env(node_env: dict[str, str], base: dict[str, str], mock: bool = True) -> dict[str, str]:
    """`simctl launch`'s environment: simctl forwards into the app only what is prefixed SIMCTL_CHILD_.

    The app embeds its agent (and the agent its node) in the app's own process, so what a desktop agent gets on
    its command line or environment arrives here: test mode, the mock model (CIRIS_MOCK_LLM, which CIRISRuntime
    reads: bootstrap_helpers), the run kind, and the identity TTL the engine derived (leg.node_env)."""
    child = {
        "CIRIS_TEST_MODE": "true",
        "CIRIS_TEST_PORT": str(IOS_TEST_PORT),
        "CIRIS_TESTING_MODE": "true",
        **({"CIRIS_MOCK_LLM": "true"} if mock else {}),  # a real provider: no model until the wizard sets one
        "CIRIS_TRACE_RUN_KIND": base.get("CIRIS_TRACE_RUN_KIND") or "qa",
        # A test-mode build does not put its node to sleep in the background unless it is told to (NodeLifecycle.swift,
        # DEBUG builds only). The harness tells it: the app is in front for the whole of every other run, so this
        # changes only a run that backgrounds it (a `cycles` run spec, CIRISHarness#47).
        lifecycle_part.IOS_SLEEP_ENV: "true",
        **node_env,
    }
    return {**base, **{f"SIMCTL_CHILD_{k}": v for k, v in child.items()}}


class IOSHost:
    """The agent's iOS app on a simulator (the macOS runner). The setup hook built it from this checkout and
    installed it without launching it (apps/ios/scripts/rebuild_and_deploy.sh --quick --no-launch, HARNESS_IOS_APP).

      boot      the simulator the hook booted (else an available iPhone), `bootstatus -b`
      install   `simctl uninstall` then `install` of HARNESS_IOS_APP: a fresh data container, so a fresh home; sets
                {incidents_log} in that container, before the clock (the log gate measures it there)
      node      the app embeds its agent and the agent its node, so `node` LAUNCHES THE APP (the clock starts with
                the node): SIMCTL_CHILD_ test mode, the mock model and the identity TTL; then the agent on :8080
                and the node on :4243 answer. node_url is the node, as on the desktop (run-without-AI)
      launch    the app is up; the automation server's address and the card mode
      health    the automation server answers and has composed a UI; the agent is healthy
      entry     the app on an entry screen, a `simctl io screenshot` in the evidence
      teardown  terminate the app, copy the container's logs and the hook's build logs into the evidence
    """

    platform = "ios"
    #: how the mock model reaches the app's embedded agent (named in the record)
    MOCK_HOW = "SIMCTL_CHILD_CIRIS_MOCK_LLM"

    def _udid(self, leg: LegLike) -> str:
        udid = leg.vars.get("udid", "")
        if not udid:
            raise LegFailed("no simulator (boot did not run)")
        return udid

    def boot(self, leg: LegLike, timeout_s: float) -> str:
        if not shutil.which("xcrun"):
            raise LegFailed("no Xcode toolchain (xcrun) on this runner")
        listing = _simctl(["list", "devices", "available", "-j"], 60)
        if listing.returncode != 0:
            raise LegFailed(f"simctl list: {_said(listing)}")
        devices = [d for rt in (json.loads(listing.stdout).get("devices") or {}).values() for d in rt]
        booted = [d for d in devices if d.get("state") == "Booted"]
        phones = [d for d in devices if "iPhone" in str(d.get("name", ""))]
        pick = (booted or phones or [{}])[0]
        udid = str(pick.get("udid", ""))
        if not udid:
            raise LegFailed("no available iOS simulator on this runner")
        if not booted:
            b = _simctl(["boot", udid], 180)
            if b.returncode != 0 and "current state: Booted" not in (b.stderr or ""):
                raise LegFailed(f"simctl boot {udid}: {_said(b)}")
        status = _simctl(["bootstatus", udid, "-b"], max(30.0, timeout_s - 60))
        if status.returncode != 0:
            raise LegFailed(f"the simulator {udid} never finished booting: {_said(status)}")
        # a phone leg has no agent venv: a suite's {agent_python} is the harness's own interpreter (standard library
        # suites only, e.g. tools.qa_runner.harness_live_probe)
        leg.vars.update({"udid": udid, "llm_args": llm_args(leg), "agent_python": sys.executable, "serial": ""})
        leg.info["simulator"] = f"{pick.get('name', '?')} {udid}"
        return f"simulator {pick.get('name', '?')} ({udid}) booted"

    def install(self, leg: LegLike, timeout_s: float) -> str:
        udid = self._udid(leg)
        given = os.environ.get("HARNESS_IOS_APP", "").strip()
        app = Path(given)
        if not given or not app.is_dir():
            raise LegFailed(f"no simulator app at HARNESS_IOS_APP={given!r}: the setup hook "
                            "(.github/actions/harness-platform) builds it with rebuild_and_deploy.sh")
        _simctl(["terminate", udid, IOS_BUNDLE], 60)
        _simctl(["uninstall", udid, IOS_BUNDLE], 120)  # a fresh data container: a fresh home
        r = _simctl(["install", udid, str(app)], max(60.0, timeout_s - 120))
        if r.returncode != 0:
            raise LegFailed(f"simctl install {app.name}: {_said(r)}")
        box = _simctl(["get_app_container", udid, IOS_BUNDLE, "data"], 60)
        root = (box.stdout or "").strip().splitlines()
        if box.returncode != 0 or not root:
            raise LegFailed(f"no data container for {IOS_BUNDLE} after install: {_said(box)}")
        home = Path(root[0]) / IOS_HOME
        leg.vars.update({"ciris_home": str(home), "incidents_log": str(home / "logs" / "incidents_latest.log")})
        leg.info.update({"ios_app": str(app), "agent_commit": os.environ.get("HARNESS_AGENT_BUILT", "")})
        return f"{app.name} installed on {udid} (built from this checkout); home {home}"

    def node(self, leg: LegLike, timeout_s: float) -> str:
        udid = self._udid(leg)
        free, said = _free_ports(min(60.0, timeout_s / 4), "harness node")
        if not free:
            raise LegFailed(f"ports {list(PORTS)} are still held, so the app's backend would not be this run's: {said}")
        _simctl(["terminate", udid, IOS_BUNDLE], 60)
        r = _simctl(["launch", udid, IOS_BUNDLE], 120, env=ios_launch_env(leg.node_env, dict(os.environ), mock=wants_mock(leg)))
        if r.returncode != 0:
            raise LegFailed(f"simctl launch {IOS_BUNDLE}: {_said(r)}")
        # the `lifecycle` part is handed a device name, not this leg: tell it which simulator and which home
        lifecycle_part.export_leg(
            lifecycle_part.PhoneLeg(platform="ios", device_id=udid, home=leg.vars.get("ciris_home", ""))
        )
        agent = f"http://127.0.0.1:{AGENT_PORT}"
        node = f"http://127.0.0.1:{NODE_PORT}"
        leg.vars["agent_url"] = agent
        leg.node_url = node
        waits = {"agent": f"{agent}/v1/system/health", "node": f"{node}/v1/setup/status"}
        deadline = time.monotonic() + timeout_s - 5
        while time.monotonic() < deadline:
            waits = {k: u for k, u in waits.items() if not _http_ok(u)}
            if not waits:
                return f"the app's embedded agent serves {agent} and its node {node} (TTL {leg.node_env}, {'mock model' if wants_mock(leg) else 'no model yet'})"
            time.sleep(3)
        raise LegFailed(f"the app's embedded backend never served within {timeout_s:.0f}s: {sorted(waits.values())}: "
                        f"{_tail(Path(leg.vars.get('ciris_home', '.')) / 'logs' / 'kmp_runtime.log')}")

    def launch(self, leg: LegLike, timeout_s: float) -> str:
        udid = self._udid(leg)
        running = _simctl(["spawn", udid, "launchctl", "list"], 30)
        if running.returncode == 0 and IOS_BUNDLE not in running.stdout:
            raise LegFailed(f"{IOS_BUNDLE} is not running on {udid}: it served at `node` and has exited since")
        os.environ.setdefault("HARNESS_CARD_MODE", "agent")
        leg.test_url = f"http://127.0.0.1:{IOS_TEST_PORT}"
        return f"{IOS_BUNDLE} runs on {udid} in test mode (launched at `node`); automation at {leg.test_url}"

    def health(self, leg: LegLike, timeout_s: float) -> str:
        drv = AutomationScreen(base_url=leg.test_url)
        start = time.monotonic()
        try:
            drv.wait_for_server(timeout=timeout_s * 0.6)
        except ScreenError as e:
            raise LegFailed(str(e)) from None
        left = max(5.0, timeout_s - (time.monotonic() - start) - 5)
        n = drv.wait_for_ui(timeout=left)
        if n == 0:
            raise LegFailed(f"the automation server answers and the app composed nothing in {left:.0f}s")
        if not _http_ok(f"{leg.vars['agent_url']}/v1/system/health"):
            raise LegFailed(f"the app's agent stopped answering {leg.vars['agent_url']}/v1/system/health")
        return f"the automation server answers at {leg.test_url} ({n} elements drawn); the agent is healthy"

    def entry(self, leg: LegLike, timeout_s: float) -> str:
        drv = AutomationScreen(base_url=leg.test_url)
        try:
            landed = drv.wait_for_any_screen(ENTRY_SCREENS, timeout=max(5.0, timeout_s - 30))
        except ScreenError as e:
            raise LegFailed(str(e)) from None
        shot = Path(leg.evidence) / "entry.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        took = _simctl(["io", self._udid(leg), "screenshot", str(shot)], 60).returncode == 0
        tags = sorted(e.test_tag for e in drv.tree() if e.test_tag)
        leg.info.update({"entry_screen": landed, "entry_tags": ", ".join(tags[:60])})
        return f"entry {landed} ({len(tags)} tags drawn; screenshot {'taken' if took else 'failed'})"

    def ai(self, leg: LegLike, timeout_s: float) -> str:
        if not wants_mock(leg):
            return _live_ai(leg, leg.vars.get("agent_url", ""), f"no {self.MOCK_HOW}")
        agent = leg.vars.get("agent_url", "")
        if not agent or not _answers(f"{agent}/v1/system/health"):
            raise LegFailed(f"the app's agent at {agent or '(not launched)'} does not answer /v1/system/health")
        leg.agent_url = agent
        leg.info["model_answered"] = f"mock:{leg.model.get('id', '')} (the app's CIRIS_MOCK_LLM, by {self.MOCK_HOW})"
        return f"the app's agent at {agent} runs the mock model ({self.MOCK_HOW})"

    def teardown(self, leg: LegLike, timeout_s: float) -> str:
        notes: List[str] = []
        ev = Path(leg.evidence)
        udid = leg.vars.get("udid", "")
        if udid:
            r = _simctl(["spawn", udid, "log", "show", "--last", "30m", "--style", "compact", "--predicate",
                         'process == "iosApp"'], 120)
            ev.mkdir(parents=True, exist_ok=True)
            (ev / "ios-oslog.txt").write_text(r.stdout or r.stderr or "", encoding="utf-8")
            notes.append(f"os_log: {len((r.stdout or '').splitlines())} lines")
            notes.append(f"app: terminate exit {_simctl(['terminate', udid, IOS_BUNDLE], 60).returncode}")
        given = leg.vars.get("ciris_home", "")
        home = Path(given)
        if given and (home / "logs").is_dir():
            shutil.copytree(home / "logs", ev / "agent-logs", dirs_exist_ok=True, ignore_dangling_symlinks=True)
            notes.append("logs: copied")
        built = os.environ.get("HARNESS_IOS_BUILD_LOGS", "")
        if built and Path(built).is_dir():
            shutil.copytree(built, ev / "ios-build", dirs_exist_ok=True)
            notes.append("build logs: copied")
        if udid:
            notes.append(f"ports: {(_free_ports(30.0, 'harness teardown')[1].splitlines() or [''])[-1]}")
        return "; ".join(notes) or "nothing was started"


#: The debug APK's package and activity, the AVD the setup hook proved, and the app's files inside its private
#: storage (relative to `run-as`'s working directory, the app's data dir).
ANDROID_PACKAGE = "ai.ciris.mobile.debug"
ANDROID_ACTIVITY = "ai.ciris.mobile.MainActivity"
ANDROID_AVD = "ciris_qa"
ANDROID_LOGS = "files/ciris/logs"
MIRROR_PID, EMULATOR_PID = "mirror.pid", "emulator.pid"
#: The harness's debug.ciris.* properties: mobile_main.apply_harness_properties maps them into the embedded
#: Python's environment on a debuggable build (the run kind: mock_llm_guard.ANDROID_RUN_KIND_PROP).
ANDROID_PROPS = {"CIRIS_NODE_IDENTITY_TTL_S": "debug.ciris.node_identity_ttl_s"}


def android_props(node_env: dict[str, str], run_kind: str, mock: bool = True) -> List[Tuple[str, str]]:
    """The `setprop`s the app reads at start, in place of the environment a desktop agent gets: test mode, the
    mock model, the run kind and the identity TTL the engine derived (leg.node_env)."""
    # A property outlives the app on an emulator, so a real provider sets the mock one to false, not just leaves it.
    props = [("debug.CIRIS_TEST_MODE", "true"), ("debug.ciris.mock_llm", "true" if mock else "false"),
             ("debug.ciris.trace_run_kind", run_kind or "qa"),
             # A test-mode build does not put its node to sleep in the background unless this is set (NodeLifecycle.kt,
             # debuggable builds only). The app is in front for the whole of every other run, so it changes only a
             # run that backgrounds it (a `cycles` run spec, CIRISHarness#47).
             (lifecycle_part.ANDROID_SLEEP_PROP, "true")]
    props += [(ANDROID_PROPS[k], v) for k, v in node_env.items() if k in ANDROID_PROPS]
    unknown = sorted(set(node_env) - set(ANDROID_PROPS))
    if unknown:
        raise LegFailed(f"leg.node_env carries {unknown}, which the Android app has no property for")
    return props


class AndroidHost:
    """The agent's Android app (the debug APK) on an emulator (the Linux runner). The setup hook installed the
    emulator and proved the AVD; the leg's build line built the APK from this checkout with the pinned client .aar
    (tools/dev/harness_build.py android).

      boot      the AVD headless (swiftshader), registered with the engine's teardown, to sys.boot_completed
      install   `adb install -r` of the APK; {incidents_log} is a runner file mirrored from the app (run-as), set
                before the clock
      node      the app embeds its agent and the agent its node, so `node` STARTS THE APP: the debug.ciris.*
                properties first (an app takes no environment from `am start`), the forwards (:8080, :4243 and the
                automation port), `am start`, the incidents mirror; then the agent and the node answer
      launch    the app is up; the automation server's address and the card mode
      health    the automation server answers and has composed a UI; the agent is healthy
      entry     the app on an entry screen, an `adb screencap` in the evidence
      teardown  the mirror's last copy, the app's logs and logcat into the evidence, the forwards and the emulator
    """

    platform = "android"
    MOCK_HOW = "the debug.ciris.mock_llm property"

    def __init__(self) -> None:
        sdk = Path(os.environ.get("ANDROID_SDK_ROOT") or os.environ.get("ANDROID_HOME") or "/usr/local/lib/android/sdk")
        self.adb = str(sdk / "platform-tools" / "adb")
        self.emulator = str(sdk / "emulator" / "emulator")

    def _adb(self, leg: LegLike, args: List[str], timeout_s: float = 60) -> "subprocess.CompletedProcess[str]":
        serial = leg.vars.get("serial", "")
        argv = [self.adb, *(["-s", serial] if serial else []), *args]
        try:
            return subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(argv, 124, "", f"timed out after {timeout_s:.0f}s")

    def boot(self, leg: LegLike, timeout_s: float) -> str:
        if not Path(self.emulator).is_file():
            raise LegFailed(f"no emulator at {self.emulator} (the setup hook installs it and proves the AVD)")
        work = Path(leg.work)
        log = Path(leg.evidence) / "emulator.log"
        argv = [self.emulator, "-avd", ANDROID_AVD, "-no-snapshot-save", "-no-audio", "-no-boot-anim", "-no-window",
                "-gpu", "swiftshader_indirect"]
        proc = _start(argv, dict(os.environ), log, work / EMULATOR_PID, work.parent, cwd=work)
        deadline = time.monotonic() + timeout_s - 10
        serial = ""
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise LegFailed(f"the emulator exited ({proc.returncode}): {_tail(log)}")
            if not serial:
                lines = self._adb(leg, ["devices"], 15).stdout.splitlines()[1:]
                serial = next((ln.split()[0] for ln in lines if ln.startswith("emulator-") and ln.split()[-1] == "device"), "")
                leg.vars["serial"] = serial
            elif self._adb(leg, ["shell", "getprop", "sys.boot_completed"], 15).stdout.strip() == "1":
                leg.vars["llm_args"] = llm_args(leg)
                leg.vars["agent_python"] = sys.executable  # no agent venv on a phone leg: the harness's interpreter
                leg.vars.setdefault("ciris_home", "")  # the app's home is on the device: a suite cannot read it here
                leg.info["emulator"] = f"{ANDROID_AVD} ({serial})"
                return f"AVD {ANDROID_AVD} booted as {serial}"
            time.sleep(3)
        raise LegFailed(f"the emulator did not finish booting in {timeout_s:.0f}s (serial {serial or 'none'}): {_tail(log)}")

    def install(self, leg: LegLike, timeout_s: float) -> str:
        apks = sorted((ROOT / "apps" / "android" / "build" / "outputs" / "apk" / "debug").glob("*-debug.apk"))
        if len(apks) != 1:
            raise LegFailed(f"{len(apks)} debug APKs built (the leg's build line: tools/dev/harness_build.py android)")
        self._adb(leg, ["shell", "am", "force-stop", ANDROID_PACKAGE], 30)
        self._adb(leg, ["uninstall", ANDROID_PACKAGE], 60)  # a fresh data dir: a fresh home
        r = self._adb(leg, ["install", "-r", str(apks[0])], max(60.0, timeout_s - 60))
        if "Success" not in r.stdout:
            raise LegFailed(f"adb install {apks[0].name}: {_said(r)}")
        mirror = Path(leg.work) / "android-mirror" / "incidents_latest.log"
        mirror.parent.mkdir(parents=True, exist_ok=True)
        mirror.write_bytes(b"")
        leg.vars["incidents_log"] = str(mirror)
        leg.info.update({"apk": apks[0].name, "agent_commit": os.environ.get("HARNESS_AGENT_BUILT", "")})
        return f"{apks[0].name} ({apks[0].stat().st_size >> 20} MB, built from this checkout) on {leg.vars['serial']}"

    def node(self, leg: LegLike, timeout_s: float) -> str:
        free, said = _free_ports(min(60.0, timeout_s / 4), "harness node")
        if not free:
            raise LegFailed(f"ports {list(PORTS)} are still held, so the forwards would not reach this run's app: {said}")
        props = android_props(leg.node_env, os.environ.get("CIRIS_TRACE_RUN_KIND", ""), mock=wants_mock(leg))
        for prop, value in props:
            r = self._adb(leg, ["shell", "setprop", prop, value], 15)
            if r.returncode != 0:
                raise LegFailed(f"setprop {prop}: {_said(r)}")
        for port in (AGENT_PORT, NODE_PORT, IOS_TEST_PORT):
            r = self._adb(leg, ["forward", f"tcp:{port}", f"tcp:{port}"], 15)
            if r.returncode != 0:
                raise LegFailed(f"adb forward tcp:{port}: {_said(r)}")
        self._adb(leg, ["shell", "am", "force-stop", ANDROID_PACKAGE], 30)
        # the same intent the `lifecycle` part brings the app back with: an equal intent returns the running task
        r = self._adb(leg, list(lifecycle_part.ANDROID_START), 60)
        if r.returncode != 0 or "Error" in r.stdout:
            raise LegFailed(f"am start: {_said(r)} {r.stdout.strip()[-300:]}")
        # the `lifecycle` part is handed a device name, not this leg: tell it which device
        lifecycle_part.export_leg(
            lifecycle_part.PhoneLeg(platform="android", device_id=leg.vars["serial"], adb=self.adb)
        )
        _start([sys.executable, str(ROOT / "tools" / "qa_runner" / "harness_android_mirror.py"), "--adb", self.adb,
                "--serial", leg.vars["serial"], "--package", ANDROID_PACKAGE,
                "--remote", f"{ANDROID_LOGS}/incidents_latest.log", "--out", leg.vars["incidents_log"]],
               dict(os.environ), Path(leg.evidence) / "mirror.log", Path(leg.work) / MIRROR_PID, Path(leg.work).parent,
               cwd=Path(leg.work))
        agent = f"http://127.0.0.1:{AGENT_PORT}"
        node = f"http://127.0.0.1:{NODE_PORT}"
        leg.vars["agent_url"] = agent
        leg.node_url = node
        waits = {"agent": f"{agent}/v1/system/health", "node": f"{node}/v1/setup/status"}
        deadline = time.monotonic() + timeout_s - 5
        while time.monotonic() < deadline:
            waits = {k: u for k, u in waits.items() if not _http_ok(u)}
            if not waits:
                return (f"the app's embedded agent serves {agent} and its node {node} (properties "
                        f"{', '.join(f'{p}={v}' for p, v in props)})")
            time.sleep(3)
        raise LegFailed(f"the app's embedded backend never served within {timeout_s:.0f}s: {sorted(waits.values())}")

    def launch(self, leg: LegLike, timeout_s: float) -> str:
        pid = self._adb(leg, ["shell", "pidof", ANDROID_PACKAGE], 15).stdout.strip()
        if not pid:
            raise LegFailed(f"{ANDROID_PACKAGE} is not running: it served at `node` and has exited since")
        os.environ.setdefault("HARNESS_CARD_MODE", "agent")
        leg.test_url = f"http://127.0.0.1:{IOS_TEST_PORT}"
        return f"{ANDROID_PACKAGE} runs (pid {pid}, started at `node`); automation at {leg.test_url} (adb forward)"

    health = IOSHost.health
    ai = IOSHost.ai

    def entry(self, leg: LegLike, timeout_s: float) -> str:
        drv = AutomationScreen(base_url=leg.test_url)
        try:
            landed = drv.wait_for_any_screen(ENTRY_SCREENS, timeout=max(5.0, timeout_s - 30))
        except ScreenError as e:
            raise LegFailed(str(e)) from None
        shot = Path(leg.evidence) / "entry.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        try:
            png = subprocess.run([self.adb, "-s", leg.vars["serial"], "exec-out", "screencap", "-p"],
                                 capture_output=True, timeout=60).stdout
        except (OSError, subprocess.SubprocessError):
            png = b""
        if png:
            shot.write_bytes(png)
        tags = sorted(e.test_tag for e in drv.tree() if e.test_tag)
        leg.info.update({"entry_screen": landed, "entry_tags": ", ".join(tags[:60])})
        return f"entry {landed} ({len(tags)} tags drawn; screenshot {'taken' if png else 'failed'})"

    def teardown(self, leg: LegLike, timeout_s: float) -> str:
        notes: List[str] = []
        work, ev = Path(leg.work), Path(leg.evidence)
        notes.append(f"mirror: {_stop(work / MIRROR_PID, grace_s=5)}")
        if leg.vars.get("serial") and leg.vars.get("incidents_log"):
            from tools.qa_runner.harness_android_mirror import pull  # noqa: PLC0415

            ok = pull(self.adb, leg.vars["serial"], ANDROID_PACKAGE, f"{ANDROID_LOGS}/incidents_latest.log",
                      Path(leg.vars["incidents_log"]))
            notes.append(f"incidents: last copy {'ok' if ok else 'failed'}")
            ev.mkdir(parents=True, exist_ok=True)
            try:
                tar = subprocess.run([self.adb, "-s", leg.vars["serial"], "exec-out", "run-as", ANDROID_PACKAGE,
                                      "tar", "-cf", "-", ANDROID_LOGS], capture_output=True, timeout=120).stdout
                # unpacked into text files: the evidence gate ships only what the scrub could read, and a tar it
                # cannot is deleted (run 49076667805 lost its logs that way)
                dest = ev / "agent-logs"
                dest.mkdir(parents=True, exist_ok=True)
                with tarfile.open(fileobj=io.BytesIO(tar)) as tf:
                    files = [m for m in tf.getmembers() if m.isfile()]
                    for m in files:
                        src = tf.extractfile(m)
                        if src is not None:
                            (dest / Path(m.name).name).write_bytes(src.read())
                notes.append(f"logs: {len(files)} file(s) to agent-logs/")
            except (OSError, subprocess.SubprocessError, tarfile.TarError) as e:
                notes.append(f"logs: {type(e).__name__}")
            cat = self._adb(leg, ["logcat", "-d", "-v", "time"], 120)
            (ev / "logcat.txt").write_text(cat.stdout or cat.stderr or "", encoding="utf-8")
            notes.append(f"logcat: {len((cat.stdout or '').splitlines())} lines")
            self._adb(leg, ["forward", "--remove-all"], 15)
            self._adb(leg, ["emu", "kill"], 30)
        notes.append(f"emulator: {_stop(work / EMULATOR_PID)}")
        return "; ".join(notes)


# ─── the ports ────────────────────────────────────────────────────────────────


def platform(name: str) -> "AgentDesktopHost | IOSHost | AndroidHost":
    if name not in PLATFORMS:
        raise LegFailed(f"CIRISAgent has no {name!r} leg")
    if name in DESKTOP:
        return AgentDesktopHost(name)
    return IOSHost() if name == "ios" else AndroidHost()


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


#: One for the process: the session it signs in before a cycle is the one it presents after it.
app_lifecycle = lifecycle_part.PhoneLifecycle(lifecycle_part.AppLifecycle())

#: The card input that is a fact of the device and not a choice of the person (CIRISClient CSD-083), and the member
#: of the app's `GET /state` that says it.
ON_DEVICE_FACT = "device.on_device"
ON_DEVICE_STATE_KEY = "onDeviceModel"


class StateScreen(Protocol):
    """As much of the engine's Screen as `facts` reads."""

    def state(self) -> dict[str, object]: ...


#: Real providers the wizard reaches through "Another provider" (a typed address, key and model). The engine types the
#: address it knows for the provider (ciris_harness.with_ai.BASE_URLS).
OTHER_PROVIDERS = frozenset({"openrouter", "deepinfra"})


def ai_answers(model: str) -> dict[str, Union[str, bool]]:
    """The provider the wizard must pick for the run's `model`. The mock asks nothing: it answers whatever was picked.

    Unsaid, the plan takes the shortest way, a server the person runs, so a live desktop run checked
    http://localhost:11434 and stopped there (run 51062876874). A provider with no way in is refused by name."""
    provider = model.strip().partition(":")[0]
    if provider in ("", MOCK_PROVIDER):
        return {}
    if provider not in OTHER_PROVIDERS:
        raise ValueError(f"model {model!r}: the wizard cannot be driven to {provider!r}; it can to {sorted(OTHER_PROVIDERS)}")
    return {"provider": "other_provider"}


def facts(device: str, drv: StateScreen) -> dict[str, Union[str, bool]]:
    """The engine's `facts` part (CIRISHarness v0.9.0, facts.py): what the plan must know before it is made.

    On a run with a real provider, which one the wizard picks (`ai_answers`, from HARNESS_MODEL). And one fact of the
    device: `device.on_device`, as the app itself reports it (`GET /state` `onDeviceModel`): a phone offers a
    model on the device and a desktop does not, and the plan to `new_id_with_agent` differs by it. It is asked once,
    after the app is up and before the plan, and sits UNDER every explicit answer (default < fact < observed <
    spec < asked).

    THAT KEY only when the app says it. The engine refuses, by name and before any step, a key the cards
    do not declare, and the cards and the app come from one client release: an app that reports the member has cards
    that declare the input, and one that does not (a client before the member existed, a desktop) offers no fact,
    so its plan is what it was before there were facts. An app that does not answer `/state` offers none either.
    """
    said = ai_answers(os.environ.get("HARNESS_MODEL", ""))
    try:
        value = drv.state().get(ON_DEVICE_STATE_KEY)
    except ScreenError:
        return said
    if isinstance(value, (bool, str)):
        said[ON_DEVICE_FACT] = value
    return said


def host_parts(host_fields: "set[str] | frozenset[str]") -> dict[str, object]:
    """The parts this host registers with an engine whose Host has `host_fields`.

    `lifecycle` (cycles) and `facts` are offered only to an engine that has the part: `harness_ports.register`
    refuses a part it does not know, so offering either to an older engine (the pinned v0.7.2) would fail every run
    of every leg.
    """
    parts: dict[str, object] = {"screen": screen, "navigator": navigator, "platform": platform}
    if "lifecycle" in host_fields:
        parts["lifecycle"] = app_lifecycle
    if "facts" in host_fields:
        parts["facts"] = facts
    return parts


def register_host() -> "Host":
    import dataclasses  # noqa: PLC0415

    from ciris_harness import harness_ports as ports  # noqa: PLC0415

    fields = frozenset(f.name for f in dataclasses.fields(ports.Host))
    return ports.register("CIRISAgent", **host_parts(fields))


def main(argv: Optional[List[str]] = None) -> int:
    print("this module is CIRISHarness's adapters for CIRISAgent (ciris-harness.json `adapters`); it has no CLI",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
