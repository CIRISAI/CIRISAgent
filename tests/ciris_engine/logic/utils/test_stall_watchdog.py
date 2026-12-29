"""The stall watchdog records what the interpreter was doing when the loop stopped.

Each test stalls a real loop and reads the real file: a watchdog that armed
without error but wrote nothing would be the silent pass this file exists to
prevent.
"""

import asyncio
import ctypes
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ciris_engine.constants import CIRIS_VERSION
from ciris_engine.logic.utils import stall_watchdog
from ciris_engine.logic.utils.stall_watchdog import StallWatchdog, describe_stall, install, threshold_from_env


def _block_the_loop_here(seconds: float) -> None:
    time.sleep(seconds)


def test_a_blocked_loop_leaves_its_stack_on_disk(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "stall_stacks.log"

    async def scenario() -> StallWatchdog:
        dog = StallWatchdog(path, threshold_s=0.4)
        assert dog.start()
        await asyncio.sleep(0.15)
        _block_the_loop_here(1.2)
        await asyncio.sleep(0.3)
        dog.stop()
        return dog

    with caplog.at_level("WARNING", logger=stall_watchdog.__name__):
        dog = asyncio.run(scenario())

    text = path.read_text()
    assert dog.stalls_seen == 1
    # The frame that blocked the loop is named, which is the whole point.
    assert "_block_the_loop_here" in text
    assert "Event loop stalled" in text
    assert "only the loop thread was blocked" in text
    assert any("Event loop stalled" in r.message for r in caplog.records)


def test_a_loop_that_keeps_turning_writes_nothing(tmp_path: Path) -> None:
    path = tmp_path / "stall_stacks.log"

    async def scenario() -> StallWatchdog:
        dog = StallWatchdog(path, threshold_s=0.4)
        assert dog.start()
        for _ in range(12):
            await asyncio.sleep(0.1)
        dog.stop()
        return dog

    dog = asyncio.run(scenario())
    assert dog.stalls_seen == 0
    assert path.read_text() == ""


def test_stop_ends_the_watch(tmp_path: Path) -> None:
    path = tmp_path / "stall_stacks.log"

    async def scenario() -> None:
        dog = StallWatchdog(path, threshold_s=0.3)
        assert dog.start()
        dog.stop()
        _block_the_loop_here(0.8)

    asyncio.run(scenario())
    assert path.read_text() == ""


def test_describe_stall_separates_the_three_cases() -> None:
    gil = describe_stall(stalled=19.0, thread_late=18.5, cpu_used=0.2)
    assert "GIL was held" in gil and "blocked or waiting" in gil
    loop_only = describe_stall(stalled=19.0, thread_late=0.1, cpu_used=0.2)
    assert "only the loop thread was blocked" in loop_only
    busy = describe_stall(stalled=10.0, thread_late=0.1, cpu_used=9.0)
    assert "(computing)" in busy


def test_threshold_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CIRIS_STALL_DUMP_S", raising=False)
    monkeypatch.delenv("ANDROID_ROOT", raising=False)
    monkeypatch.delenv("ANDROID_DATA", raising=False)
    assert threshold_from_env() == stall_watchdog.DEFAULT_THRESHOLD_S
    monkeypatch.setenv("CIRIS_STALL_DUMP_S", "2")
    assert threshold_from_env() == 2.0
    monkeypatch.setenv("CIRIS_STALL_DUMP_S", "not-a-number")
    assert threshold_from_env() == stall_watchdog.DEFAULT_THRESHOLD_S
    monkeypatch.setenv("CIRIS_STALL_DUMP_S", "0")
    assert threshold_from_env() == 0.0


def test_install_is_off_at_zero_and_replaces_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        monkeypatch.setenv("CIRIS_STALL_DUMP_S", "0")
        assert install(tmp_path) is None
        monkeypatch.setenv("CIRIS_STALL_DUMP_S", "30")
        first = install(tmp_path)
        second = install(tmp_path)
        assert first is not None and second is not None and first is not second
        second.stop()

    asyncio.run(scenario())
    assert (tmp_path / "stall_stacks.log").exists()


def test_an_unwritable_path_does_not_stop_startup(tmp_path: Path) -> None:
    blocker = tmp_path / "a-file"
    blocker.write_text("x")

    async def scenario() -> bool:
        return StallWatchdog(blocker / "logs" / "stall_stacks.log", threshold_s=1).start()

    assert asyncio.run(scenario()) is False


# ── every dump is dated, and every dump is reported ─────────────────────────
#
# A bundle from a phone on 3.0.9 held two dumps without a date and no line about
# either in latest.log or incidents_latest.log.

_HEADER = re.compile(
    r"^=== (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z) pid (\d+) ciris-agent (\S+): the event loop has not turned for .*===$"
)
_REPORT = re.compile(r"^\^ (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z) pid (\d+) ciris-agent (\S+): Event loop stalled")


def _block_until_the_dump_is_written(path: Path, dumps: int = 1, limit_s: float = 10.0) -> str:
    """Hold the loop until the stacks are on disk, then return at once. The file as it stood then."""
    deadline = time.monotonic() + limit_s
    while time.monotonic() < deadline:
        text = path.read_text()
        if len(_headers(text)) >= dumps:
            return text
        time.sleep(0.005)
    raise AssertionError("no stacks were written")


def _utc(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


def _headers(text: str) -> "list[re.Match[str]]":
    return [match for match in map(_HEADER.match, text.splitlines()) if match]


def test_a_dump_is_dated_during_the_stall_and_reported_after_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "stall_stacks.log"
    during: list[str] = []
    began = datetime.now(timezone.utc)

    async def scenario() -> StallWatchdog:
        dog = StallWatchdog(path, threshold_s=0.4)
        assert dog.start()
        await asyncio.sleep(0.25)
        during.append(_block_until_the_dump_is_written(path))
        await asyncio.sleep(0.3)
        dog.stop()
        return dog

    with caplog.at_level("WARNING", logger=stall_watchdog.__name__):
        dog = asyncio.run(scenario())
    ended = datetime.now(timezone.utc)

    # While the loop was still held, the dump was there with its date: a process
    # that never turns its loop again leaves one that can be placed.
    (header,) = _headers(during[0])
    stamp, pid, version = header.groups()
    assert int(pid) == os.getpid() and version == CIRIS_VERSION
    assert began <= _utc(stamp) + timedelta(milliseconds=1) and _utc(stamp) <= ended
    # The loop's thread comes first, at the call that holds it.
    first = during[0].split("Thread 0x", 2)[1]
    assert "[the event loop]" in first and "_block_until_the_dump_is_written" in first

    # Once the loop turned: one WARNING, and a dated line directly below the stacks.
    assert dog.stalls_seen == 1
    warnings = [r for r in caplog.records if r.levelname == "WARNING" and "Event loop stalled" in r.message]
    assert len(warnings) == 1 and f"Stacks: {path}" in warnings[0].message
    text = path.read_text()
    reports = [m for m in map(_REPORT.match, text.splitlines()) if m]
    assert len(reports) == 1 and int(reports[0].group(2)) == os.getpid() and reports[0].group(3) == CIRIS_VERSION
    assert _utc(stamp) <= _utc(reports[0].group(1)) <= ended


def test_each_of_two_stalls_has_its_own_dump(tmp_path: Path) -> None:
    path = tmp_path / "stall_stacks.log"

    async def scenario() -> StallWatchdog:
        dog = StallWatchdog(path, threshold_s=0.4)
        assert dog.start()
        await asyncio.sleep(0.15)
        _block_until_the_dump_is_written(path, dumps=1)
        time.sleep(0.5)  # it goes on, and is written down once
        await asyncio.sleep(0.5)
        _block_until_the_dump_is_written(path, dumps=2)
        await asyncio.sleep(0.3)
        dog.stop()
        return dog

    dog = asyncio.run(scenario())
    one, two = _headers(path.read_text())
    assert dog.stalls_seen == 2 and _utc(one.group(1)) < _utc(two.group(1))


def test_what_an_earlier_process_wrote_is_kept(tmp_path: Path) -> None:
    path = tmp_path / "stall_stacks.log"
    earlier = "=== an earlier run ===\nTimeout (0:00:02)!\nThread 0x01 (most recent call first):\n\n"
    path.write_text(earlier)

    async def scenario() -> None:
        dog = StallWatchdog(path, threshold_s=0.4)
        assert dog.start()
        await asyncio.sleep(0.3)
        dog.stop()

    asyncio.run(scenario())
    assert path.read_text() == earlier


def test_the_file_begins_anew_when_it_is_large(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "stall_stacks.log"
    path.write_text("an earlier run\n" * 100)
    monkeypatch.setattr(stall_watchdog, "_MAX_FILE_BYTES", 1000)

    async def scenario() -> None:
        dog = StallWatchdog(path, threshold_s=0.4)
        assert dog.start()
        await asyncio.sleep(0.15)
        _block_until_the_dump_is_written(path)
        await asyncio.sleep(0.3)
        dog.stop()

    asyncio.run(scenario())
    text = path.read_text()
    assert "an earlier run" not in text and text.startswith("=== ")
    assert any(_REPORT.match(line) for line in text.splitlines()), "what belongs to these stacks stays with them"


# ── it does no harm ─────────────────────────────────────────────────────────

_FROZEN = """
import asyncio, sys, threading, time
from pathlib import Path
from ciris_engine.logic.utils.stall_watchdog import StallWatchdog

def deeper(n: int) -> int:
    return n if n == 0 else deeper(n - 1) + 1

def busy() -> None:
    while True:
        [deeper(i) for i in range(30)]

async def main() -> None:
    dog = StallWatchdog(Path(sys.argv[1]), threshold_s=0.2)
    assert dog.start()
    for _ in range(8):
        threading.Thread(target=busy, daemon=True).start()
    print("runs", flush=True)
    while dog.stalls_seen < int(sys.argv[2]):
        await asyncio.sleep(0.01)
    print("survived", flush=True)

asyncio.run(main())
"""


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGSTOP there")
def test_a_process_that_was_frozen_goes_on(tmp_path: Path) -> None:
    """A phone freezes an app in the background and lets it go on. Up to 3.1.4 the stacks were read then while all
    threads began to run again, and the process could die of it (2 of 8 times with 12 s of standing still)."""
    freezes = 12
    child = subprocess.Popen(
        [sys.executable, "-c", _FROZEN, str(tmp_path / "stall_stacks.log"), str(freezes)],
        cwd=str(Path(stall_watchdog.__file__).resolve().parents[3]),
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None and child.stdout.readline() == "runs\n"
        for _ in range(3 * freezes):
            if child.poll() is not None:
                break
            time.sleep(0.15)
            child.send_signal(signal.SIGSTOP)
            time.sleep(0.35)
            child.send_signal(signal.SIGCONT)
        assert child.stdout.readline() == "survived\n"
        assert child.wait(20) == 0
    finally:
        child.kill()


@pytest.mark.skipif(sys.platform == "win32", reason="the call is the C library's sleep")
def test_a_call_that_holds_the_gil_is_named(tmp_path: Path) -> None:
    """The thread that takes the stacks gets the GIL when that call returns, and finds the caller still at it."""
    path = tmp_path / "stall_stacks.log"

    def a_library_that_never_lets_go() -> None:
        ctypes.PyDLL(None).usleep(1_200_000)

    async def scenario() -> StallWatchdog:
        dog = StallWatchdog(path, threshold_s=0.4)
        assert dog.start()
        await asyncio.sleep(0.15)
        a_library_that_never_lets_go()
        await asyncio.sleep(0.3)
        dog.stop()
        return dog

    dog = asyncio.run(scenario())
    text = path.read_text()
    assert dog.stalls_seen == 1 and "the GIL was held" in text
    if _headers(text):  # else the loop was quicker, and the log says that there are no stacks
        assert "a_library_that_never_lets_go" in text.split("Thread 0x", 2)[1]


def test_announce_says_armed_once_there_is_a_log(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "stall_stacks.log"

    async def scenario() -> None:
        dog = StallWatchdog(path, threshold_s=0.4)
        assert dog.start()  # logged to nobody: logging is configured later
        await asyncio.sleep(0.15)
        _block_until_the_dump_is_written(path)
        await asyncio.sleep(0.3)
        caplog.clear()
        with caplog.at_level("INFO", logger=stall_watchdog.__name__):
            dog.announce()
        dog.stop()

    asyncio.run(scenario())
    armed = [r for r in caplog.records if "Stall watchdog armed since" in r.message]
    assert len(armed) == 1 and armed[0].levelname == "INFO"
    assert f"pid {os.getpid()} ciris-agent {CIRIS_VERSION}" in armed[0].message
    before = [r for r in caplog.records if "before logging was configured" in r.message]
    assert len(before) == 1 and before[0].levelname == "WARNING" and before[0].message.startswith("1 event-loop")


def test_announce_says_why_a_watchdog_is_not_armed(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    blocker = tmp_path / "a-file"
    blocker.write_text("x")

    async def scenario() -> None:
        assert install(blocker / "logs") is None

    asyncio.run(scenario())
    caplog.clear()
    with caplog.at_level("INFO", logger=stall_watchdog.__name__):
        stall_watchdog.announce()
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    assert "Stall watchdog not armed" in caplog.records[0].message


_PRODUCTION_ORDER = """
import asyncio, logging, sys, time
from pathlib import Path
from ciris_engine.logic.services.lifecycle.time.service import TimeService
from ciris_engine.logic.utils.logging_config import setup_basic_logging
from ciris_engine.logic.utils.stall_watchdog import install

logs = Path(sys.argv[1])

async def main() -> None:
    # The order CIRISRuntime.initialize uses: the watchdog first, logging after.
    assert install(logs) is not None
    await asyncio.sleep(0.05)
    setup_basic_logging(level=logging.INFO, log_to_file=True, log_dir=str(logs), console_output=False,
                        enable_incident_capture=True, time_service=TimeService())
    await asyncio.sleep(0.15)
    stacks = logs / "stall_stacks.log"
    while "most recent call first" not in stacks.read_text():
        time.sleep(0.005)
    await asyncio.sleep(0.3)
    logging.shutdown()

asyncio.run(main())
"""


def test_the_armed_line_and_the_stall_reach_the_main_log_and_the_incidents_log(tmp_path: Path) -> None:
    """The real handlers, in a process of their own: setup_basic_logging replaces the root logger's."""
    logs = tmp_path / "logs"
    env = {k: v for k, v in os.environ.items() if k not in ("CIRIS_LOG_DIR", "LOG_LEVEL", "PYTEST_CURRENT_TEST")}
    env["CIRIS_STALL_DUMP_S"] = "0.4"
    done = subprocess.run(
        [sys.executable, "-c", _PRODUCTION_ORDER, str(logs)],
        env=env,
        cwd=str(Path(stall_watchdog.__file__).resolve().parents[3]),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    main_log = (logs / "latest.log").read_text()
    incidents = (logs / "incidents_latest.log").read_text()
    assert "Stall watchdog armed since" in main_log
    assert "Event loop stalled" in main_log and "Stacks: " in main_log
    assert "Event loop stalled" in incidents
    assert _headers((logs / "stall_stacks.log").read_text())
