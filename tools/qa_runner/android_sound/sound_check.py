"""Do calls and the ring have sound on Android, and a picture? Measured on an emulator, behind the phone's loudspeaker.

    python3 tools/qa_runner/android_sound/sound_check.py --apk <soundcheck.apk> --out out

The emulator runs on a PulseAudio with two silent devices: `phone_mic`, whose monitor is the phone's microphone, and
`phone_out`, where its loudspeaker goes. This plays 440 Hz into the first for as long as the app runs, records the
second, and compares the recording with the app's own lines ("<name>: <n> Hz begins" ... "ends").

SILENCE is an error: a silent phone gives nothing at all, so the limits are low, and a slow machine does not reach them.
Stuttering and missing frames are only remarked: they depend on the machine, and on a cold codec in the first call.
A STARVED PICTURE is an error, too: an encoder that leaves more than half of its bits unused on a scene with grain gives
a smeared one. That does not depend on the machine, because the pictures carry their own clock.

It says something about the client's code on Android's real sound system, and nothing about a real phone's hardware.
"""

from __future__ import annotations

import argparse
import array
import math
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

RATE = 48_000
PIECE = RATE // 20  # 50 ms
MIC_HZ = 440
RING = "R the ring"
ACTIVITY = "ai.ciris.soundcheck/ai.ciris.soundcheck.SoundCheck"


@dataclass(frozen=True)
class Line:
    at: float  # this computer's clock
    text: str


@dataclass
class Heard:
    first: Optional[float] = None  # seconds after the app's "begins"
    seconds: float = 0.0
    dropped: float = 0.0  # seconds of silence of more than 2 ms inside it: stuttering


@dataclass
class Recording:
    pieces: List[Tuple[float, bytes]] = field(default_factory=list)

    def heard(self, start: float, end: float, hz: int) -> Heard:
        """When `hz` was first there between start and end, and for how long in all."""
        found, buffer = Heard(), array.array("h")
        for at, data in self.pieces:
            if not start - 0.2 <= at <= end + 0.4:
                continue
            buffer.frombytes(data[: len(data) // 2 * 2])
            while len(buffer) >= PIECE:
                piece, buffer = buffer[:PIECE], buffer[PIECE:]
                if loudness(piece) > 100 and share(piece, hz) > 0.3:  # the ring is two tones, each half of it
                    found.seconds += PIECE / RATE
                    found.dropped += silence(piece)
                    if found.first is None:
                        found.first = at - start
        return found


def loudness(samples: Sequence[int]) -> float:
    return math.sqrt(sum(v * v for v in samples) / len(samples)) if samples else 0.0


def share(samples: Sequence[int], hz: float) -> float:
    """Which part of the energy is at `hz` (Goertzel), 0 to 1."""
    w = 2 * math.pi * hz / RATE
    c, a, b, energy = 2 * math.cos(w), 0.0, 0.0, 0.0
    for v in samples:
        a, b = v + c * a - b, a
        energy += v * v
    return (a * a + b * b - c * a * b) / (energy * len(samples) / 2) if energy else 0.0


def silence(samples: Sequence[int]) -> float:
    """Seconds of it that lie in runs of more than 2 ms without a sound."""
    total = run = 0
    for v in [*samples, 32767]:
        if abs(v) < 8:
            run += 1
            continue
        total += run if run > RATE // 500 else 0
        run = 0
    return total / RATE


def judge(lines: Sequence[Line], recording: Recording) -> Tuple[List[str], List[str], List[str]]:
    """The report's lines, what is wrong, and what is only remarked."""
    report, wrong, remarks = [], [], []
    for i, line in enumerate(lines):
        report.append(f"{line.at - lines[0].at:6.1f} s  {line.text}")
        begins = re.match(r"(.+?): (\d+) Hz begins", line.text)
        if begins:
            name, hz = begins[1], int(begins[2])
            end = next((n.at for n in lines[i + 1 :] if n.text.startswith(f"{name}: ends")), None)
            if end is None:
                wrong.append(f"{name}: did not end")
                continue
            got, asked = recording.heard(line.at, end, hz), end - line.at
            if name == RING:
                asked = 2.0 * (asked // 6) + min(2.0, asked % 6)  # two seconds of sound, four of quiet
            when = "never" if got.first is None else f"after {1000 * got.first:.0f} ms"
            stutter = got.dropped / got.seconds if got.seconds else 0.0
            report.append(
                f"          loudspeaker: {hz} Hz heard {when}, {got.seconds:.1f} of {asked:.1f} s, {stutter:.0%} dropped out"
            )
            if got.seconds < 0.4 * asked:
                wrong.append(f"{name}: the loudspeaker gave {got.seconds:.1f} of {asked:.1f} s")
            elif stutter > 0.2 and name != RING:
                remarks.append(f"{name}: the loudspeaker stutters, {stutter:.0%} of it is silence")
        mic = re.search(r"(.+?) \| frames (\d+) of (\d+) \| .*longest gap (\d+) ms .*440 Hz share ([\d.,]+)", line.text)
        if mic:
            name, frames, asked_frames, gap = mic[1], int(mic[2]), int(mic[3]), int(mic[4])
            if frames < 0.4 * asked_frames:
                wrong.append(f"{name}: the microphone gave {frames} of {asked_frames} frames")
            elif float(mic[5].replace(",", ".")) < 0.5:
                wrong.append(f"{name}: the microphone did not hear the 440 Hz in the room")
            elif frames < 0.9 * asked_frames or gap > 300:
                remarks.append(
                    f"{name}: {frames} of {asked_frames} frames from the microphone, {gap} ms the longest gap"
                )
        codec = re.search(r"W the codec, .*?: ([\d., ]+)$", line.text)
        if codec:
            first = float(codec[1].split(", ")[0].replace(",", "."))
            if first > 20:
                remarks.append(f"the cold codec takes {first:.0f} ms for 20 ms of sound: a first call would stutter")
        picture = re.search(
            r"^(.+?) \| .*?, (\d+) kbit/s allowed \| \w+ \| used (\d+) kbit/s \| .*back (\d+) of (\d+) \|", line.text
        )
        if picture:
            name, allowed, used, back, sent = picture[1], *(int(n) for n in picture.groups()[1:])
            if back < 0.9 * sent:
                wrong.append(f"{name}: {back} of {sent} pictures came back")
            if used < 0.5 * allowed:
                wrong.append(f"{name}: a smeared picture, {used} of the {allowed} kbit/s allowed are used")
            elif used > 1.5 * allowed:
                remarks.append(f"{name}: {used} kbit/s, where {allowed} are allowed")
        elif re.search(r"\| NO (EN|DE)CODER", line.text):
            wrong.append(line.text)
        ringing = re.search(r"microphones in use while it rings: (\d+)", line.text)
        if ringing and ringing[1] != "0":
            wrong.append("the microphone is open while it rings")
        if line.text.startswith("FAILED"):
            wrong.append(line.text)
    if not any(line.text == "DONE" for line in lines):
        wrong.append("the app did not come to its end")
    return report, wrong, remarks


class Phone:
    def __init__(self, serial: Optional[str]) -> None:
        self._adb = ["adb", *(["-s", serial] if serial else [])]

    def adb(self, *args: str, timeout: int = 120) -> str:
        out = subprocess.run([*self._adb, *args], capture_output=True, text=True, timeout=timeout)
        return (out.stdout + out.stderr).replace("\r", "")

    def clock_offset(self) -> float:
        """This computer's clock minus the phone's, in seconds."""
        tries = []
        for _ in range(7):
            before = time.time()
            there = float(self.adb("shell", "date +%s.%N").strip())
            after = time.time()
            tries.append((after - before, (before + after) / 2 - there))
        return min(tries)[1]  # the quickest answer says it best

    def lines(self, offset: float) -> List[Line]:
        log = self.adb("logcat", "-d", "-v", "epoch", "-s", "SOUNDCHECK:I")
        found = re.finditer(r"^\s*(\d+\.\d+).*?SOUNDCHECK\s*: (.*)$", log, re.M)
        return [Line(float(m[1]) + offset, m[2].strip()) for m in found]


def play_into_the_microphone(stop: threading.Event) -> None:
    room = subprocess.Popen(
        ["pacat", "--device=phone_mic", f"--rate={RATE}", "--channels=1", "--format=s16le", "--latency-msec=60"],
        stdin=subprocess.PIPE,
    )
    assert room.stdin
    second = array.array("h", (int(9000 * math.sin(2 * math.pi * MIC_HZ * i / RATE)) for i in range(RATE))).tobytes()
    while not stop.is_set():
        room.stdin.write(second)  # 440 whole waves, so the seconds join without a click
    room.kill()


def record_the_loudspeaker(stop: threading.Event, recording: Recording) -> None:
    tape = subprocess.Popen(
        [
            "parec",
            "--device=phone_out.monitor",
            f"--rate={RATE}",
            "--channels=1",
            "--format=s16le",
            "--latency-msec=20",
        ],
        stdout=subprocess.PIPE,
    )
    assert tape.stdout
    while not stop.is_set():
        recording.pieces.append((time.time(), tape.stdout.read(1920)))
    tape.kill()


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apk", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--serial")
    p.add_argument("--seconds", type=int, default=240, help="how long the app may take")
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    phone, stop, recording = Phone(a.serial), threading.Event(), Recording()
    for work, args in ((play_into_the_microphone, (stop,)), (record_the_loudspeaker, (stop, recording))):
        threading.Thread(target=work, args=args, daemon=True).start()
    installed = phone.adb("install", "-r", "-g", str(a.apk))
    if "Success" not in installed:
        print(f"::error::the sound check could not be installed: {installed.strip()[-300:]}")
        return 1
    phone.adb("logcat", "-c")
    offset = phone.clock_offset()
    phone.adb("shell", "am", "start", "-W", "-n", ACTIVITY)
    lines: List[Line] = []
    until = time.time() + a.seconds
    while time.time() < until and not any(l.text == "DONE" or l.text.startswith("FAILED") for l in lines):
        time.sleep(1)
        lines = phone.lines(offset)
    time.sleep(1)
    stop.set()
    report, wrong, remarks = judge(lines, recording)
    streams = subprocess.run(["pactl", "list", "short", "clients"], capture_output=True, text=True).stdout
    verdict = [*(f"remark: {r}" for r in remarks), *(wrong or ["all of it had sound, and a picture"])]
    (a.out / "report.txt").write_text("\n".join([*report, "", *verdict]) + "\n", encoding="utf-8")
    (a.out / "logcat.txt").write_text(phone.adb("logcat", "-d", "-v", "time"), encoding="utf-8", errors="replace")
    (a.out / "loudspeaker.s16le").write_bytes(b"".join(data for _, data in recording.pieces))
    (a.out / "sound-clients.txt").write_text(streams, encoding="utf-8")
    print("\n".join(report))
    for r in remarks:
        print(f"::notice::{r}")
    for w in wrong:
        print(f"::error::{w}")
    print("NO GOOD" if wrong else "all of it had sound, and a picture")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
