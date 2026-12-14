"""The stall watchdog records what the interpreter was doing when the loop stopped.

Each test stalls a real loop and reads the real file: a watchdog that armed
without error but wrote nothing would be the silent pass this file exists to
prevent.
"""

import asyncio
import os
import re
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


def test_stop_disarms_the_timer(tmp_path: Path) -> None:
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
# A bundle from a phone on 3.0.9 held two dumps headed only "Timeout (0:00:02)!"
# and no line about either in latest.log or incidents_latest.log. The stall
# there ended just after the timer fired (a 2.005 s database open against a 2 s
# threshold), which is the case `_block_until_the_dump_is_written` reproduces:
# the old report waited for the loop to be a whole threshold late for a sleep
# of a quarter of it, so a stall of 0.75 to 1.0 of the threshold wrote stacks
# and said nothing.

_HEADER = re.compile(
    r"^=== (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z) pid (\d+) ciris-agent (\S+): the event loop turned\..*===$"
)
_REPORT = re.compile(r"^\^ (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z) pid (\d+) ciris-agent (\S+): Event loop stalled")


def _block_until_the_dump_is_written(path: Path, dumps: int = 1, limit_s: float = 10.0) -> str:
    """Hold the loop until the timer has fired, then return at once. The file as it stood then."""
    deadline = time.monotonic() + limit_s
    while time.monotonic() < deadline:
        text = path.read_text()
        if text.count("Timeout (") >= dumps and "most recent call first" in text:
            time.sleep(0.02)  # let the C thread finish the last frame
            return path.read_text()
        time.sleep(0.005)
    raise AssertionError("the timer never fired")


def _utc(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


def _dumps_with_the_line_above(text: str) -> list[tuple[str, str]]:
    """(line directly above, dump heading) for each dump in the file."""
    lines = text.splitlines()
    return [(lines[i - 1] if i else "", line) for i, line in enumerate(lines) if line.startswith("Timeout (")]


def test_a_dump_is_dated_before_the_stall_and_reported_after_it(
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

    # While the loop was still held, the dump already had its dated line: a
    # process that never turns its loop again leaves a dump that can be placed.
    ((above, heading),) = _dumps_with_the_line_above(during[0])
    match = _HEADER.match(above)
    assert match, f"the line above {heading!r} is not a dated line: {above!r}"
    stamp, pid, version = match.groups()
    assert int(pid) == os.getpid() and version == CIRIS_VERSION
    assert began - timedelta(seconds=1) <= _utc(stamp) <= ended

    # Once the loop turned: one WARNING, and a dated line directly below the stacks.
    assert dog.stalls_seen == 1
    warnings = [r for r in caplog.records if r.levelname == "WARNING" and "Event loop stalled" in r.message]
    assert len(warnings) == 1 and "Stacks at the 0.4 s mark" in warnings[0].message
    text = path.read_text()
    reports = [m for m in map(_REPORT.match, text.splitlines()) if m]
    assert len(reports) == 1 and int(reports[0].group(2)) == os.getpid() and reports[0].group(3) == CIRIS_VERSION
    assert _utc(stamp) <= _utc(reports[0].group(1)) <= ended
    # One dated line per dump: the lines of timers that did not fire are gone.
    assert sum(1 for line in text.splitlines() if line.startswith("=== ")) == 1
    assert "_block_until_the_dump_is_written" in text


def test_each_of_two_dumps_has_its_own_dated_line(tmp_path: Path) -> None:
    path = tmp_path / "stall_stacks.log"

    async def scenario() -> StallWatchdog:
        dog = StallWatchdog(path, threshold_s=0.4)
        assert dog.start()
        await asyncio.sleep(0.15)
        _block_until_the_dump_is_written(path, dumps=1)
        await asyncio.sleep(0.5)
        _block_until_the_dump_is_written(path, dumps=2)
        await asyncio.sleep(0.3)
        dog.stop()
        return dog

    dog = asyncio.run(scenario())
    pairs = _dumps_with_the_line_above(path.read_text())
    assert dog.stalls_seen == 2 and len(pairs) == 2
    stamps = [_HEADER.match(above) for above, _ in pairs]
    assert all(stamps), pairs
    assert _utc(stamps[0].group(1)) < _utc(stamps[1].group(1))  # type: ignore[union-attr]


def test_a_turning_loop_keeps_one_dated_line_not_one_per_beat(tmp_path: Path) -> None:
    path = tmp_path / "stall_stacks.log"
    seen: list[str] = []

    async def scenario() -> None:
        dog = StallWatchdog(path, threshold_s=0.4)
        assert dog.start()
        for _ in range(15):
            await asyncio.sleep(0.1)
            seen.append(path.read_text())
        dog.stop()

    asyncio.run(scenario())
    # Many timers were armed; the file never held more than the current one's line.
    assert len({text for text in seen}) > 3
    assert all(text.count("\n") == 1 and _HEADER.match(text.strip()) for text in seen)
    assert path.read_text() == ""


def test_what_an_earlier_process_wrote_is_kept(tmp_path: Path) -> None:
    path = tmp_path / "stall_stacks.log"
    earlier = "=== an earlier run ===\nTimeout (0:00:02)!\nThread 0x01 (most recent call first):\n\n"
    path.write_text(earlier)

    async def scenario() -> None:
        dog = StallWatchdog(path, threshold_s=0.4)
        assert dog.start()
        await asyncio.sleep(0.3)
        assert path.read_text().startswith(earlier)
        dog.stop()

    asyncio.run(scenario())
    assert path.read_text() == earlier


@pytest.mark.skipif(sys.platform == "win32", reason="no flock: the file is always append-only there")
def test_a_second_writer_only_appends_and_still_reports(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Two agents started from one directory share logs/: the one without the lock must never cut the file."""
    import fcntl

    path = tmp_path / "stall_stacks.log"
    path.write_text("")
    other = open(path, "ab", buffering=0)  # the other agent: it holds the lock, and writes as it goes
    fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    async def scenario() -> StallWatchdog:
        dog = StallWatchdog(path, threshold_s=0.4)
        assert dog.start()
        await asyncio.sleep(0.15)
        other.write(b"=== the other agent's line ===\n")
        await asyncio.sleep(0.25)
        assert dog.stalls_seen == 0  # the file grew, and it was not this process's timer
        _block_until_the_dump_is_written(path)
        await asyncio.sleep(0.3)
        dog.stop()
        return dog

    try:
        with caplog.at_level("WARNING", logger=stall_watchdog.__name__):
            dog = asyncio.run(scenario())
    finally:
        other.close()
    text = path.read_text()
    assert dog.stalls_seen == 1
    assert "=== the other agent's line ===\n" in text
    assert not any(_HEADER.match(line) for line in text.splitlines())
    assert any(_REPORT.match(line) for line in text.splitlines())
    assert any("Event loop stalled" in r.message for r in caplog.records)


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
    while "Timeout (" not in stacks.read_text():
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
    assert "Event loop stalled" in main_log and "Stacks at the 0.4 s mark" in main_log
    assert "Event loop stalled" in incidents
    (above, _), *_ = _dumps_with_the_line_above((logs / "stall_stacks.log").read_text())
    assert _HEADER.match(above)
