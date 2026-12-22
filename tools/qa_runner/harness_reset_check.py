"""The reset check: Reset (or Wipe) pressed in the desktop window, on an install started the way a person starts it.

After the leg's first run this closes the leg's agent and app and starts `ciris-agent`, the launcher, which starts
both. Then, in the window: Me, Data, the act, its confirmation. The agent must come back as a first run with its AI
assistant, the window must say the act is done, the old session must be refused and must be nowhere in the home. Then
the wizard runs again with the live key, and the key must outlast a restart.

It deletes a home, so it runs only on a CI runner. The session's value is never printed: what is reported is whether
it was found.

    python -m tools.qa_runner.harness_reset_check --agent-python <venv python> --home <home> --report <json> --act reset
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Callable, Dict, List, Optional

from tools.qa_runner import harness_adapters as host
from tools.qa_runner import harness_live_probe as probe
from tools.qa_runner.harness_restart_check import restart_env
from tools.qa_runner.harness_screen import AutomationScreen, ScreenError

AGENT = f"http://127.0.0.1:{host.AGENT_PORT}"
NODE = f"http://127.0.0.1:{host.NODE_PORT}"
#: act -> the button on the Data screen, its confirmation, the kind the app's check names
ACTS = {
    "reset": ("btn_reset_account", "btn_reset_confirm", "RESET_ACCOUNT"),
    "wipe": ("btn_wipe_signing_key", "btn_wipe_key_confirm", "WIPE_KEY"),
}
WINDOWS = os.name == "nt"
#: The app's log line with its answer to "is this a first run?"
FIRST_RUN_LINE = "First run check result:"
#: Not a reset: the same install started with its key line empty.
NO_KEY = "no-key"
#: What the app's own record of a due check is made of (client 0.6.19). It holds the app's session, so none of these may
#: be in the home; the record belongs in the app's own store. The app's log names the act in plain words, which is no
#: record, so under logs/ only the record's own name and its JSON count.
RECORD_MARKS = ("RESET_ACCOUNT", "WIPE_KEY", "ciris_reset_check_due")
LOG_MARKS = ('"kind":"RESET_ACCOUNT"', '"kind":"WIPE_KEY"', "ciris_reset_check_due")
#: The claim's line on the wizard's last step, its Try again, and the note under the list (client 0.7.0: ApplyLine
#: tags its line `tag.key` and its Try again `tag__act.key`; the claim's key is `claim`).
CLAIM_ROW, CLAIM_AGAIN, APPLY_NOTE = "row_setup_apply.claim", "row_setup_apply__act.claim", "txt_setup_review_apply_note"


def holders(home: Path, needle: bytes) -> List[str]:
    """The files under `home` whose bytes hold `needle`, by relative path. Never what is around it."""
    found = []
    for path in sorted(home.rglob("*")):
        try:
            if path.is_file() and needle in path.read_bytes():
                found.append(str(path.relative_to(home)))
        except OSError:
            continue  # gone or in use: the running agent's own files come and go
    return found


def record_marks(home: Path) -> List[str]:
    """`mark in file` for every mark of the app's record found in the home."""
    found = []
    for marks, in_logs in ((RECORD_MARKS, False), (LOG_MARKS, True)):
        for mark in marks:
            found += [f"{mark} in {name}" for name in holders(home, mark.encode())
                      if (Path(name).parts[0] == "logs") is in_logs]
    return found


def _open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def window_log(home: Path) -> str:
    """The app's console output, also after a reset deleted the file: Linux keeps it readable through the process.
    Windows does not delete it while the app holds it."""
    try:
        return (home / "logs" / "desktop_app_output.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            argv = (proc / "cmdline").read_bytes().split(b"\0")
            if argv[0].endswith(b"java") and any(b"CIRIS-" in a and a.endswith(b".jar") for a in argv):
                return (proc / "fd" / "1").read_text(encoding="utf-8", errors="replace")
        except (OSError, IndexError):
            continue
    return ""


class Clock:
    """What happened when, in seconds after the confirm: each thing once, at its first sight."""

    def __init__(self, home: Path) -> None:
        self.t0 = time.monotonic()
        self.home = home
        self.seen: Dict[str, float] = {}
        self._closed = False
        self._lines = window_log(home).count(FIRST_RUN_LINE)

    def note(self, what: str) -> None:
        self.seen.setdefault(what, round(time.monotonic() - self.t0, 1))

    def look(self) -> None:
        up = _open(host.NODE_PORT)
        if not up:
            self._closed = True
            self.note("node port closed")
        elif self._closed:
            self.note("node port open again")
        lines = [x for x in window_log(self.home).splitlines() if FIRST_RUN_LINE in x]
        if len(lines) > self._lines:
            self.note(f"app read {lines[self._lines].split(FIRST_RUN_LINE)[1].strip()!r} as its first-run answer")


def _until(ask: Callable[[], bool], seconds: float, every: float = 1.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if ask():
                return True
        except ScreenError:
            pass
        time.sleep(every)
    return False


class Window:
    """The launcher's window, by its automation server."""

    def __init__(self, evidence: Path) -> None:
        self.drv = AutomationScreen(base_url=f"http://127.0.0.1:{host.TEST_PORT}")
        self.evidence = evidence

    def shows(self, tag: str) -> bool:
        return any(e.test_tag == tag for e in self.drv.tree())

    def text(self, tag: str) -> str:
        return next((e.text or "" for e in self.drv.tree() if e.test_tag == tag), "")

    def press(self, tag: str, seconds: float = 30.0) -> bool:
        if not _until(lambda: self.shows(tag), seconds):
            return False
        for _ in range(25):  # a control below the fold is composed and refuses the click until it is on screen
            try:
                self.drv.click(tag)
                return True
            except ScreenError:
                self.drv.scroll_to(tag)
                time.sleep(0.3)
        self.drv.click(tag)  # raises, with what is on screen
        return True

    def still(self, name: str) -> None:
        self.drv.screenshot(str((self.evidence / f"{name}.png").resolve()))

    def where(self) -> str:
        try:
            tags = sorted({e.test_tag for e in self.drv.tree() if e.test_tag})
            return f"screen {self.drv.screen()!r}, tags {tags[:40]}"
        except ScreenError as e:
            return str(e)


class Launcher:
    """`ciris-agent` with its window, as a person's desktop runs it."""

    def __init__(self, python: str, home: Path, evidence: Path) -> None:
        self.python, self.home, self.evidence = Path(python), home, evidence
        self.pidfile = home.parent / host.AGENT_PID
        self.starts = 0

    def start(self) -> Path:
        self.starts += 1
        log = self.evidence / f"launcher-{self.starts}.log"
        env = restart_env(host._agent_env(), self.home)
        env.update({"CIRIS_TEST_MODE": "true", "CIRIS_TEST_PORT": str(host.TEST_PORT),
                    "PATH": f"{self.python.parent}{os.pathsep}{env.get('PATH', '')}"})
        # On Windows ciris-agent.exe hands over to this same command and ends; started directly, the pid stays ours.
        command = [str(self.python), "-m", "ciris_engine.cli"] if WINDOWS else [str(self.python.parent / "ciris-agent")]
        wrap = ["xvfb-run", "-a", "-s", "-screen 0 1600x1200x24"] if sys.platform == "linux" else []
        host._start([*wrap, *command], env, log, self.pidfile, self.home.parent.parent, cwd=self.home.parent)
        return log

    def stop(self) -> str:
        t0 = time.monotonic()
        said = f"{host._stop(self.pidfile, grace_s=5.0 if WINDOWS else 60.0)} in {time.monotonic() - t0:.0f}s"
        free, ports = host._free_ports(60.0, "harness reset check")
        return said if free else f"{said}; ports still held: {ports}"


def _sign_in(window: Window) -> bool:
    """The signed-in shell, signing in with the leg's own user when the window asks for it."""
    if _until(lambda: window.shows("btn_stop_everything") or window.shows("btn_local_login"), 150):
        if window.shows("btn_stop_everything"):
            return True
        window.press("btn_local_login")
        if _until(lambda: window.shows("input_password"), 15):
            window.drv.input("input_username", probe.USERNAME)
            window.drv.input("input_password", probe.PASSWORD)
            window.press("btn_login_submit")
    return _until(lambda: window.shows("btn_stop_everything"), 60)


def _session() -> str:
    _, body = probe._call("POST", f"{NODE}/v1/auth/login", {"username": probe.USERNAME, "password": probe.PASSWORD}, "", 30)
    token = probe._data(body, "access_token")
    return token if isinstance(token, str) else ""


def _first_run(model: str, evidence: Path) -> "subprocess.CompletedProcess[str]":
    from ciris_harness import with_ai  # noqa: PLC0415

    argv = [sys.executable, "-m", "ciris_harness", "run", "new_id_with_agent", "--mode", "agent",
            "--test-url", f"http://127.0.0.1:{host.TEST_PORT}", "--node-url", NODE, "--agent-url", AGENT,
            "--record", str(evidence / "second_first_run.json"), *with_ai.text_argv(model)]
    done = subprocess.run(argv, capture_output=True, text=True, timeout=400)
    (evidence / "second_first_run.log").write_text(done.stdout + done.stderr, encoding="utf-8")
    return done


def _owner() -> str:
    """Who the node says owns it, "" when nobody does."""
    _, body = probe._call("GET", f"{NODE}/v1/setup/owned-nodes", None, "", 15)
    owner = probe._data(body, "owner")
    return owner if isinstance(owner, str) and owner.startswith("urn:") else ""


def _set_up() -> bool:
    _, body = probe._call("GET", f"{AGENT}/v1/setup/status", None, "", 15)
    return probe._data(body, "setup_required") is False


def _try_again(report: probe.Report, window: Window) -> bool:
    """The second setup did not finish. Where it stopped at the claim, do what the window offers: Try again.

    A reset keeps the person's key, and on server 0.7.6 the claim that follows is refused until the record that goes
    with that key is back in the node's store (CIRISServer#1092): 27 s after the restart in one run, 56 s in another.
    `set_up_again` stays failed, because a person who finishes the wizard in that time reads a failed line. This says
    whether Try again then gets them through, and the rest of the check goes on from there.
    """
    offered = _until(lambda: window.shows(CLAIM_AGAIN), 20)
    window.still("claim-did-not-land")
    reads = f"the claim's line reads {window.text(CLAIM_ROW)!r}, the note under the list {window.text(APPLY_NOTE)!r}"
    if not report.add("claim_offers_try_again", offered, reads if offered else f"{reads}; {window.where()}"):
        return False
    t0 = time.monotonic()
    owned = _until(lambda: bool(_owner()), 240, every=2.0)
    waited = time.monotonic() - t0
    window.press(CLAIM_AGAIN)
    done = _until(_set_up, 180, every=2.0)
    took = time.monotonic() - t0 - waited
    window.still("after-try-again")
    return report.add(
        "try_again_sets_up", done,
        (f"the node read as owned again {waited:.0f} s later" if owned else "the node did not read as owned in 240 s")
        + f"; Try again pressed; {f'set up {took:.0f} s after that' if done else 'not set up 180 s after that'}"
        + ("" if done else f"; {reads}; {window.where()}"))


def _act(report: probe.Report, window: Window, home: Path, act: str) -> bool:
    """Press the act in the window and read what it left. True when the wizard is there again."""
    button, confirm, _ = ACTS[act]
    session = _session()
    accepted, _ = probe._call("GET", f"{NODE}/v1/auth/me", None, session, 15)
    if not report.add("session_before", bool(session) and accepted == 200, f"GET /v1/auth/me: {accepted}"):
        return False
    reached = window.press("destination_me") and window.press("nav_me_data") and window.press(button)
    if not report.add("act_opened", reached, "" if reached else window.where()):
        return False
    window.still(f"{act}-sheet")
    if not report.add("act_confirmed", window.press(confirm), window.where()):
        return False
    clock = Clock(home)
    t0 = clock.t0
    early: set[str] = set()

    def answered() -> bool:
        if time.monotonic() - t0 < 30:  # the record is written as the act is answered, before the agent is back
            early.update(record_marks(home))
        clock.look()
        if window.shows("btn_data_act_leftover_continue"):  # what stayed is said first, then it goes on
            clock.note("the window said what stays until the restart")
            window.still(f"{act}-leftover")
            window.press("btn_data_act_leftover_continue")
        return window.shows("txt_reset_check_verdict")

    seen = _until(answered, 240, every=0.3)
    took = f"{time.monotonic() - t0:.0f}s after the confirm"
    if seen:
        window.still(f"{act}-verdict")
    verdict = window.text("txt_reset_check_verdict") if seen else ""
    came_back = "node port open again" in clock.seen
    report.add("backend_went_and_came_back", came_back, f"seconds after the confirm: {clock.seen}")
    done = seen and window.shows("sheet_reset_check") and ("is done" in verdict or "data_check_done" in verdict)
    report.add("window_says_done", done, f"{took}: {verdict!r} {window.text('txt_reset_check_why') if seen else window.where()}")
    if seen:
        window.press("btn_reset_check_ok")

    refused, _ = probe._call("GET", f"{NODE}/v1/auth/me", None, session, 15)
    report.add("old_session_refused", refused == 401, f"GET /v1/auth/me: {refused}")
    _, body = probe._call("GET", f"{NODE}/v1/auth/signin-state", None, "", 15)
    claimed = probe._data(body, "claimed")
    report.add("unclaimed", claimed is False, f"claimed={claimed!r}")
    kept = holders(home, session.encode())
    report.add("old_session_gone", not kept, f"found in the home: {'yes, in ' + str(kept) if kept else 'no'}")
    report.add("no_check_record_during", not early, f"found in the home: {sorted(early) or 'no'}")
    late = record_marks(home)
    report.add("no_check_record_after", not late, f"found in the home: {late or 'no'}")
    # The AI assistant itself is back, not a bare node in its place.
    status, _ = probe._call("GET", f"{AGENT}/v1/system/health", None, "", 15)
    report.add("assistant_is_back", status == 200, f"GET :{host.AGENT_PORT}/v1/system/health: {status}")
    wizard = _until(lambda: window.drv.screen() == "Setup", 60)
    window.still(f"{act}-after")
    return report.add("wizard_again", wizard, f"{time.monotonic() - t0:.0f}s after the confirm; {window.where()}")


def empty_the_key(home: Path) -> bool:
    """`OPENAI_API_KEY=""` in the home's settings, as client 0.6.19-rc2 left it. True when there was a line to empty."""
    path = home / ".env"
    lines = path.read_text(encoding="utf-8").splitlines()
    at = [i for i, line in enumerate(lines) if line.startswith("OPENAI_API_KEY=")]
    for i in at:
        lines[i] = 'OPENAI_API_KEY=""'
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return bool(at)


def _no_key(report: probe.Report, window: Window, provider: str, model: str) -> None:
    """The window on a home without a key: signed in, says no AI, and answers once a key is saved."""
    status, body = probe._call("GET", f"{NODE}/v1/system/health", None, "", 30)
    warnings = probe._data(body, "warnings")
    codes = [w.get("code") for w in warnings if isinstance(w, dict)] if isinstance(warnings, list) else []
    report.add("node_says_no_ai", probe._data(body, "degraded_mode") is True and "agent.no_llm_provider" in codes,
               f"{status} on :{host.NODE_PORT}, degraded_mode={probe._data(body, 'degraded_mode')!r}, warnings {codes}")
    row = next((w for w in warnings if isinstance(w, dict) and w.get("code") == "agent.no_llm_provider"), {}) \
        if isinstance(warnings, list) else {}
    report.add("the_warning_leads_to_the_settings", row.get("action_url") == "/settings/llm",
               f"the row reads {row.get('message')!r}; a press goes to {row.get('action_url')!r}")
    window.still("no-key-landing")
    landed = window.where()
    opened = window.press("destination_assistant")
    time.sleep(5)
    window.still("no-key-assistant")
    report.add("assistant_screen_opens", opened, f"landed on {landed}; then {window.where()}")
    token = _session()
    _, body = probe._call("POST", f"{NODE}/v1/agent/interact", {"message": probe.QUESTION}, token, 60)
    report.add("says_so_in_chat", "LLM" in str(probe._data(body, "response")), f"{probe._data(body, 'response')!r}")
    ok, said = probe._set_llm(NODE, token, provider, model, probe_key(provider))
    if report.add("key_saved", ok, said):
        # The save writes the home's .env and leaves a note; the agent reads both about a second later and starts the
        # AI. Asked sooner, it still says no key is set (run 51157784683), so this waits for it and says how long.
        t0 = time.monotonic()
        read = _until(lambda: _key_is_read(token), 30, every=0.5)
        report.add("the_agent_reads_the_saved_key", read, f"{time.monotonic() - t0:.1f} s after the save" if read
                   else "GET /v1/setup/config still says llm_api_key_set=false 30 s after the save")
        report.tests.extend(probe.probe(AGENT, 60, 120, provider, model, "", True).tests)
        window.still("no-key-after-saving-one")


def _key_is_read(token: str) -> bool:
    _, body = probe._call("GET", f"{AGENT}/v1/setup/config", None, token, 15)
    return probe._data(body, "llm_api_key_set") is True


def probe_key(provider: str) -> str:
    return {"openrouter": "OPENROUTER_API_KEY", "deepinfra": "DEEPINFRA_API_KEY"}.get(provider, "")


def check(python: str, home: Path, evidence: Path, act: str, model_spec: str) -> probe.Report:
    report = probe.Report()
    provider, _, model = model_spec.partition(":")
    logs, kept = home / "logs", home.parent / "logs-first-start"
    shutil.rmtree(kept, ignore_errors=True)
    if logs.is_dir():
        shutil.copytree(logs, kept, symlinks=True)
    for pidfile in (host.APP_PID, host.AGENT_PID):
        host._stop(home.parent / pidfile)
    host._free_ports(60.0, "harness reset check")
    if act == NO_KEY and not report.add("key_emptied", empty_the_key(home), "OPENAI_API_KEY in the home's .env"):
        return report
    launcher, window = Launcher(python, home, evidence), Window(evidence)
    log = launcher.start()
    try:
        if not report.add("signed_in_window", _sign_in(window), window.where()):
            report.tests[-1].why += f"; {host._tail(log)}"
            return report
        if act == NO_KEY:
            _no_key(report, window, provider, model)
            return report
        if not _act(report, window, home, act):
            return report
        again = _first_run(model_spec, evidence)
        said = f"exit {again.returncode}: {(again.stdout + again.stderr)[-400:]}"
        if not report.add("set_up_again", again.returncode == 0, said) and not _try_again(report, window):
            return report
        time.sleep(10)  # the app's checks and its first billing read are over: what it saved is what stays
        report.tests.extend(probe.probe(AGENT, 120, 180, provider, model, "", True, str(home)).tests)
        stopped = launcher.stop()
        log = launcher.start()
        # The agent's port answers a few seconds before the node can sign anyone in (503, "identity service starting").
        back = _until(lambda: host._http_ok(f"{AGENT}/v1/system/health") and bool(_session()), 180)
        if report.add("started_again", back, f"{stopped}; {'' if back else host._tail(log)}"):
            report.tests.extend(probe.probe(AGENT, 120, 180, provider, model, "", True, str(home)).tests)
    except ScreenError as e:
        report.add("window_answers", False, str(e))
    finally:
        report.add("last_stop", True, launcher.stop())  # said, not judged
        if logs.is_dir():
            shutil.copytree(logs, evidence / f"{act}-logs", dirs_exist_ok=True)
        if kept.is_dir():  # the log gate reads the first agent's logs after the suites
            shutil.rmtree(logs, ignore_errors=True)
            shutil.copytree(kept, logs, symlinks=True, dirs_exist_ok=True)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--agent-python", required=True)
    ap.add_argument("--home", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--act", choices=[*sorted(ACTS), NO_KEY], default="reset")
    ap.add_argument("--model", default=os.environ.get("HARNESS_MODEL", ""))
    args = ap.parse_args(argv)
    if os.environ.get("GITHUB_ACTIONS") != "true":
        print("refused: this deletes a CIRIS home and its keys, and runs only on a CI runner", file=sys.stderr)
        return 2
    if args.model.partition(":")[0] in ("", "mock"):
        print("the reset check needs a real provider: the mock model is not saved in the home", file=sys.stderr)
        return 2
    out = Path(args.report)
    out.parent.mkdir(parents=True, exist_ok=True)
    report = check(args.agent_python, Path(args.home), out.parent, args.act, args.model)
    out.write_text(json.dumps(asdict(report), indent=2) + "\n", encoding="utf-8")
    for case in report.tests:
        print(f"{case.status:7s} {case.name}: {case.why}", flush=True)
    return 0 if report.tests and all(c.status == "passed" for c in report.tests) else 1


if __name__ == "__main__":
    raise SystemExit(main())
