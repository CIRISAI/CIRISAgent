"""The ring check: the desktop ring of the installed app stops when it is told to.

A ring that kept sounding through the call it announced was a field fault of client 0.6.18 on Linux: the ring's thread
was told to stop with an interrupt alone, and Java's own output line swallows an interrupt while it waits for room.
No run through the app can see that: in test mode the app's ring is silent by design (QuietRingSound). So this drives
the ring's own class, `DesktopRingSound`, out of the installed desktop jar, on a real output line:

- THE LINE IS PACED. A private PulseAudio server with one null sink, reached through ALSA's default device, takes
  samples at real time. The ring's thread then fills the line's buffer and waits inside `write`, which is where the
  fault is. A device that discards at once never makes it wait, and every ring stops.
- THE CONTROL MUST FAIL. The same rounds run against the jar of a client that has the fault (0.6.18). When that one
  stops too, the line was not paced or was not there, and this check says so and fails: it proved nothing.
- NOTHING IS HEARD. The server is this run's own, on a socket in the work directory, and its only sink is the null
  one. It refuses to run outside CI or a container: on a desk, Java could find the real sound card.

    python -m tools.qa_runner.harness_ring_check --jar <CIRIS-*.jar> --java <java> --work <dir> --report <json>
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from dataclasses import asdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from tools.qa_runner import harness_live_probe as probe

#: A client whose desktop ring has the fault (the field call was on it).
CONTROL_CLIENT = "0.6.18"
#: How long each round rings before it is told to stop, ms. 0 and 60 are a ring told to stop before its line has
#: filled; the long ones are told to stop while the line takes samples at real time.
RING_MS = (3200, 1500, 700, 0, 3500, 60, 450, 2600, 1000, 4000)
#: A ring that has sounded this long is past its line's start-up. On a PulseAudio line the first 1.5 to 2 s after a
#: line opens take no samples (measured on the null sink), and a ring told to stop then ends when that is over.
STEADY_MS = 3000
#: A ring is gone this long after `stop()`, ms: any ring, and one past its line's start-up. The fault never ends.
STOP_WITHIN_MS = 3000
STEADY_STOP_WITHIN_MS = 1000
NO_LINE = "no output line"

#: Run by `java -cp <the app's jar> RingCheck.java`: the class is found by name, so one source fits every client.
JAVA = r"""
import java.lang.reflect.Constructor;
import java.lang.reflect.Method;
import java.util.function.BooleanSupplier;

public class RingCheck {
    static long rings() {
        return Thread.getAllStackTraces().keySet().stream()
            .filter(t -> t.isAlive() && "ciris-ring".equals(t.getName())).count();
    }

    static boolean within(BooleanSupplier ok, long ms) throws InterruptedException {
        long end = System.nanoTime() + ms * 1_000_000L;
        while (System.nanoTime() < end) {
            if (ok.getAsBoolean()) return true;
            Thread.sleep(5);
        }
        return ok.getAsBoolean();
    }

    /** Where a ring that did not end is: its stack, one line. */
    static void where(String what) {
        Thread.getAllStackTraces().forEach((t, stack) -> {
            if (!t.isAlive() || !"ciris-ring".equals(t.getName())) return;
            StringBuilder at = new StringBuilder();
            for (int i = 0; i < Math.min(stack.length, 8); i++) at.append(i == 0 ? "" : " < ").append(stack[i]);
            System.out.println("STUCK " + what + " state=" + t.getState() + " at " + at);
        });
    }

    /** Streams playing on the run's own sound server, or -1 when it cannot be asked. */
    static int streams(String server) {
        try {
            Process p = new ProcessBuilder("pactl", "-s", server, "list", "short", "sink-inputs")
                .redirectErrorStream(true).start();
            String out = new String(p.getInputStream().readAllBytes());
            return p.waitFor() == 0 ? (int) out.lines().filter(l -> !l.isBlank()).count() : -1;
        } catch (Exception e) {
            return -1;
        }
    }

    public static void main(String[] args) throws Exception {
        String[] ringMs = args[0].split(",");
        long stopWithin = Long.parseLong(args[1]);
        String server = args[2];
        Class<?> k = Class.forName("ai.ciris.mobile.shared.calls.DesktopRingSound");
        Constructor<?> c = k.getDeclaredConstructor();
        c.setAccessible(true);
        Object ring = c.newInstance();
        Method start = k.getMethod("start"), stop = k.getMethod("stop");
        boolean ok = true;
        for (int i = 0; i < ringMs.length && ok; i++) {
            long ms = Long.parseLong(ringMs[i]);
            start.invoke(ring);
            boolean began = within(() -> rings() == 1, 2000);
            Thread.sleep(ms);
            long ringing = rings();
            int playing = ms >= 400 ? streams(server) : -2;
            if (i == 0 && ringing == 1 && playing == 0) {
                // The ring is sounding somewhere that is not this run's sink: end it now.
                stop.invoke(ring);
                System.out.println("ROUND {\"round\": 0, \"elsewhere\": true}");
                Runtime.getRuntime().halt(4);
            }
            long t0 = System.nanoTime();
            stop.invoke(ring);
            boolean ended = within(() -> rings() == 0, stopWithin);
            long took = (System.nanoTime() - t0) / 1_000_000L;
            int after = -2;
            long again = -1;
            boolean endedAgain = false;
            if (ended) {
                within(() -> streams(server) <= 0, stopWithin);
                after = streams(server);
                // A ring made again at once is one ring: the old one left its thread beside the new one.
                start.invoke(ring);
                Thread.sleep(600);
                again = rings();
                stop.invoke(ring);
                endedAgain = within(() -> rings() == 0, stopWithin);
            }
            if (!ended) where("round " + i + " after stop()");
            else if (!endedAgain) where("round " + i + " after the second stop()");
            System.out.println("ROUND {\"round\": " + i + ", \"rang_ms\": " + ms + ", \"began\": " + began
                + ", \"ringing\": " + ringing + ", \"playing\": " + playing + ", \"ended\": " + ended
                + ", \"stop_ms\": " + took + ", \"playing_after\": " + after + ", \"again\": " + again
                + ", \"ended_again\": " + endedAgain + "}");
            ok = ended && endedAgain;  // a thread left behind makes every later round mean nothing
        }
        System.out.flush();
        Runtime.getRuntime().halt(ok ? 0 : 1);
    }
}
"""


class RingError(RuntimeError):
    """The check could not run; the message says what was missing."""


def somewhere_safe() -> bool:
    """A CI runner or a container: no sound card of a person's that Java could find instead of this run's sink."""
    return os.environ.get("GITHUB_ACTIONS") == "true" or Path("/.dockerenv").exists()


class PacedLine:
    """This run's own PulseAudio server with one null sink, and the ALSA settings that send Java's default line to it."""

    def __init__(self, work: Path) -> None:
        self.work = work
        self.socket = work / "pulse" / "native"
        self.alsa = work / "asound.conf"
        self.log = work / "pulseaudio.log"
        self.proc: Optional["subprocess.Popen[bytes]"] = None

    @property
    def server(self) -> str:
        return f"unix:{self.socket}"

    def env(self) -> Dict[str, str]:
        return {**os.environ, "ALSA_CONFIG_PATH": str(self.alsa), "PULSE_SERVER": self.server,
                "CIRIS_HOME": str(self.work / "home")}

    def start(self) -> str:
        if sys.platform != "linux":
            raise RingError(f"a paced line is set up on Linux only, not {sys.platform}")
        self.work.mkdir(parents=True, exist_ok=True)
        if not shutil.which("pulseaudio") and os.environ.get("GITHUB_ACTIONS") == "true":
            # A runner has no sound server. Its package lists may be stale, so they are read again first.
            with (self.work / "apt.log").open("wb") as log:
                for argv in (["sudo", "apt-get", "update", "-q"],
                             ["sudo", "apt-get", "install", "-y", "-q", "--no-install-recommends", "pulseaudio",
                              "pulseaudio-utils", "libasound2-plugins"]):
                    subprocess.run(argv, stdout=log, stderr=subprocess.STDOUT, timeout=600)
        missing = [tool for tool in ("pulseaudio", "pactl") if not shutil.which(tool)]
        if missing:
            raise RingError(f"{' and '.join(missing)} not installed: there is no paced line to ring on; "
                            f"{host_tail(self.work / 'apt.log')}")
        self.socket.parent.mkdir(parents=True, exist_ok=True)
        (self.work / "home").mkdir(exist_ok=True)
        # The whole of ALSA's settings for the Java process: one device, and it is this run's server.
        self.alsa.write_text(
            f'pcm.!default {{ type pulse; server "{self.server}" }}\n'
            f'ctl.!default {{ type pulse; server "{self.server}" }}\n', encoding="utf-8")
        env = {**os.environ, "PULSE_RUNTIME_PATH": str(self.work / "pulse" / "run"),
               "PULSE_STATE_PATH": str(self.work / "pulse" / "state"), "XDG_RUNTIME_DIR": str(self.work / "pulse")}
        argv = ["pulseaudio", "-n", "--daemonize=no", "--exit-idle-time=-1", "--disable-shm=yes",
                f"--log-target=file:{self.log}",
                f"--load=module-native-protocol-unix socket={self.socket} auth-anonymous=1",
                "--load=module-null-sink sink_name=ciris_ring_check"]
        self.proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                break
            r = subprocess.run(["pactl", "-s", self.server, "list", "short", "sinks"], capture_output=True, text=True)
            if r.returncode == 0 and "ciris_ring_check" in r.stdout:
                return r.stdout.strip().splitlines()[0]
            time.sleep(0.3)
        raise RingError(f"the sound server did not come up: {host_tail(self.log)}")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def host_tail(path: Path, chars: int = 400) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-chars:]
    except OSError:
        return f"<{path.name} not there>"


def control_jar(work: Path, python: str, version: str) -> Path:
    """The desktop jar of client `version`, out of its wheel for this machine."""
    dest = work / f"control-{version}"
    dest.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PIP_")}
    env["PIP_USER"] = "0"
    r = subprocess.run([python, "-m", "pip", "download", "--quiet", "--no-deps", "--only-binary=:all:", "-d",
                        str(dest), f"ciris-client=={version}"], capture_output=True, text=True, env=env, timeout=600)
    wheels = sorted(dest.glob("ciris_client-*.whl"))
    if r.returncode != 0 or not wheels:
        raise RingError(f"ciris-client=={version} was not downloaded: {(r.stdout + r.stderr)[-300:]}")
    with zipfile.ZipFile(wheels[0]) as z:
        names = [n for n in z.namelist() if n.endswith(".jar") and "CIRIS-" in n]
        if not names:
            raise RingError(f"{wheels[0].name} holds no desktop jar")
        z.extract(names[0], dest)
    return dest / names[0]


def run_rounds(java: str, jar: Path, line: PacedLine, source: Path, log: Path) -> Tuple[int, List[Dict[str, object]], str]:
    """(exit code, the rounds it printed, everything it said) of the ring's rounds against `jar`."""
    argv = [java, "-cp", str(jar), str(source), ",".join(map(str, RING_MS)), str(STOP_WITHIN_MS), line.server]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, env=line.env(), timeout=300, cwd=str(line.work))
        code, said = r.returncode, r.stdout + r.stderr
    except subprocess.TimeoutExpired as e:
        parts = [x.decode("utf-8", "replace") if isinstance(x, bytes) else (x or "") for x in (e.stdout, e.stderr)]
        code, said = -1, "".join(parts) + "\nthe rounds did not end within 300 s"
    log.write_text(said, encoding="utf-8")
    rounds = []
    for row in said.splitlines():
        if row.startswith("ROUND "):
            try:
                rounds.append(json.loads(row[6:]))
            except ValueError:
                continue
    return code, rounds, said


def rang_on_the_line(rounds: List[Dict[str, object]], said: str) -> Tuple[bool, str]:
    """Did the ring sound on this run's line at all? Without one its thread ends at once, which looks like a stop."""
    if NO_LINE in said:
        return False, f"the app said {NO_LINE!r}: Java found no output device"
    if any(r.get("elsewhere") for r in rounds):
        return False, "the ring's stream was not on this run's sink: it was sounding somewhere else, and was ended"
    long_rounds = [r for r in rounds if isinstance(r.get("rang_ms"), int) and r["rang_ms"] >= 400]  # type: ignore[operator]
    if not long_rounds:
        return False, "no round rang long enough to fill the line"
    quiet = [r["round"] for r in long_rounds if r.get("ringing") != 1 or r.get("playing") != 1]
    return not quiet, (f"rounds {quiet} had no ring thread or no stream on the sink while ringing" if quiet
                       else f"{len(long_rounds)} round(s) with one ring thread and one stream on the sink")


def judge(report: probe.Report, control: Tuple[int, List[Dict[str, object]], str],
          test: Tuple[int, List[Dict[str, object]], str], control_version: str) -> None:
    code, rounds, said = control
    rang, why = rang_on_the_line(rounds, said)
    report.add("control_rings", rang, f"client {control_version}: {why}")
    left = [r for r in rounds if r.get("ended") is False]
    report.add("control_does_not_stop", rang and code == 1 and bool(left),
               f"client {control_version}: " + (f"its ring was still running {STOP_WITHIN_MS} ms after stop() in round "
                                               f"{left[0]['round']} (rang {left[0]['rang_ms']} ms): this check sees the fault"
                                               if left else f"every ring stopped (exit {code}): the line was not paced, "
                                                            "so this check cannot tell a ring that stops from one that does not"))
    code, rounds, said = test
    rang, why = rang_on_the_line(rounds, said)
    report.add("ring_sounds_on_the_line", rang, why)
    full = len(rounds) == len(RING_MS)
    ended = [r for r in rounds if r.get("ended") is True and isinstance(r.get("stop_ms"), int)]
    stops = [int(str(r["stop_ms"])) for r in ended]
    steady = [int(str(r["stop_ms"])) for r in ended if int(str(r.get("rang_ms", 0))) >= STEADY_MS]
    left = [r for r in rounds if r.get("ended") is False or r.get("ended_again") is False]
    slow = bool(steady) and max(steady) > STEADY_STOP_WITHIN_MS
    report.add("ring_stops", rang and code == 0 and full and not left and bool(steady) and not slow,
               (f"{len(stops)} of {len(RING_MS)} rings gone within {max(stops)} ms of stop() (limit {STOP_WITHIN_MS}); "
                f"the {len(steady)} told to stop past the line's start-up within {max(steady)} ms "
                f"(limit {STEADY_STOP_WITHIN_MS})"
                if stops and steady and not left else f"exit {code}, {len(rounds)} of {len(RING_MS)} rounds; still running "
                                                      f"after stop(): {[r['round'] for r in left]}; {said[-300:]}"))
    doubled = [r["round"] for r in rounds if r.get("ended") is True and r.get("again") != 1]
    report.add("ring_again_is_one_ring", rang and full and not doubled,
               (f"rounds {doubled}: not one thread" if doubled else "a ring started right after a stop is one thread"
                if rang and full else "not shown: the rounds did not all run"))
    sounding = [r["round"] for r in rounds if r.get("ended") is True and r.get("playing_after") != 0]
    report.add("sound_ends", rang and full and not sounding,
               (f"rounds {sounding}: a stream was still on the sink after the stop" if sounding
                else "no stream is left on the sink after a stop" if rang and full
                else "not shown: the rounds did not all run"))


def check(jar: Path, java: str, work: Path, python: str, control_version: str,
          control_path: Optional[Path] = None) -> probe.Report:
    report = probe.Report()
    work.mkdir(parents=True, exist_ok=True)
    line = PacedLine(work)
    try:
        report.add("paced_line", True, f"this run's sound server: {line.start()}")
        source = work / "RingCheck.java"
        source.write_text(JAVA, encoding="utf-8")
        old = control_path or control_jar(work, python, control_version)
        control = run_rounds(java, old, line, source, work / "ring-control.log")
        test = run_rounds(java, jar, line, source, work / "ring.log")
        judge(report, control, test, control_version)
    except RingError as e:
        report.add("could_run", False, str(e))
    finally:
        line.stop()
    return report


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--jar", required=True, help="the installed app's desktop jar")
    ap.add_argument("--java", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--control", default=CONTROL_CLIENT, help="a client version whose ring has the fault")
    ap.add_argument("--control-jar", default="", help="that client's desktop jar, when it is already on disk")
    args = ap.parse_args(argv)
    if not somewhere_safe():
        print("refused: outside CI or a container Java could ring on this machine's own sound card", file=sys.stderr)
        return 2
    out = Path(args.report)
    out.parent.mkdir(parents=True, exist_ok=True)
    report = check(Path(args.jar), args.java, Path(args.work), sys.executable, args.control,
                   Path(args.control_jar) if args.control_jar else None)
    out.write_text(json.dumps(asdict(report), indent=2) + "\n", encoding="utf-8")
    for name in ("ring.log", "ring-control.log", "pulseaudio.log", "apt.log"):
        if (Path(args.work) / name).is_file():
            shutil.copy(Path(args.work) / name, out.parent / name)
    for case in report.tests:
        print(f"{case.status:7s} {case.name}: {case.why}", flush=True)
    return 0 if report.tests and all(c.status == "passed" for c in report.tests) else 1


if __name__ == "__main__":
    raise SystemExit(main())
