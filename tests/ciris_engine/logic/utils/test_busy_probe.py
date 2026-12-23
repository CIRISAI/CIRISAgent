"""The probe names what a slow process was doing, and stays quiet when there is nothing to say."""

import logging
import threading
import time
from pathlib import Path

import pytest

from ciris_engine.logic.utils import busy_probe as bp


def _sample(at=0.0, cpu=0.0, wall=None, threads=None, read=0, written=0, files=()):
    return bp.Sample(at=at, wall=at if wall is None else wall, cpu_s=cpu, threads=threads or {}, read_bytes=read,
                     written_bytes=written, files=files)


def _thread(name, cpu=0.0, waited=0.0, on_disk=False):
    return bp.ThreadUse(name=name, cpu_s=cpu, waited_s=waited, on_disk=on_disk)


def test_a_computing_pool_is_named_and_added_up():
    before = _sample(threads={1: _thread("ciris-node-1", 5), 2: _thread("ciris-node-2", 5), 3: _thread("ui", 1)})
    after = _sample(at=10, cpu=30, threads={1: _thread("ciris-node-1", 15), 2: _thread("ciris-node-2", 17),
                                            3: _thread("ui", 1), 4: _thread("new", 8)})
    w = bp.compare(before, after, 40)
    assert w.busy and "3.00 of" in w.line and "ciris-node x2 2.20, new 0.80" in w.line and "ui" not in w.line


def test_waiting_for_a_core_and_the_disk_are_told_apart():
    starved = bp.compare(_sample(threads={1: _thread("a")}), _sample(at=10, threads={1: _thread("a", 1, 9)}), 10)
    disk = bp.compare(_sample(), _sample(at=10, read=52_000_000, threads={1: _thread("a", on_disk=True)}), 10)
    assert starved.busy and "waited for a core 9.0 s" in starved.line
    assert disk.busy and "disk read 52 MB" in disk.line and "1 threads on it" in disk.line


def test_a_lock_leaves_a_quiet_line():
    w = bp.compare(_sample(), _sample(at=10, cpu=0.1, threads={1: _thread("a", 0.1)}, files=(("wal", 64_000_000),)), 60)
    assert not w.busy and "0.01 of" in w.line and "wal 64 MB" in w.line


def test_every_window_at_first_then_few():
    probe = bp.BusyProbe()
    quiet = bp.compare(_sample(), _sample(at=10), 0)
    busy = bp.compare(_sample(), _sample(at=10, cpu=20), 0)
    start = probe._started
    assert probe.due(quiet, start + 100)
    probe._last_said = start + 400
    assert not probe.due(quiet, start + 500) and probe.due(quiet, start + 701)
    assert not probe.due(busy, start + 450) and probe.due(busy, start + 461)


@pytest.mark.parametrize("gone", [{"at": 1000.0}, {"at": 10.0, "wall": 1000.0}], ids=["frozen", "phone asleep"])
def test_coming_back_from_the_background_is_watched_closely(gone, caplog):
    probe = bp.BusyProbe()
    probe._started = 0.0
    probe._closely_until = 0.0
    with caplog.at_level(logging.INFO):
        probe.observe(_sample(), _sample(**gone))
    assert "suspended for about 990 s" in caplog.text
    assert probe._closely_until == gone["at"] + bp.EVERY_WINDOW_FOR_S


@pytest.mark.skipif(not Path("/proc/self/task").is_dir(), reason="needs /proc")
def test_a_real_busy_thread_is_named(tmp_path):
    db = tmp_path / "x.db"
    db.write_bytes(b"0" * 2_000_000)
    stop = threading.Event()

    def spin():
        while not stop.is_set():
            sum(range(1000))

    before = bp.take_sample(db)
    worker = threading.Thread(target=spin, name="the-culprit", daemon=True)
    worker.start()
    time.sleep(1.0)
    after = bp.take_sample(db)
    stop.set()
    w = bp.compare(before, after, 1)
    assert "the-culprit" in w.line and "database 2.0 MB" in w.line and "memory" in w.line
    assert str(tmp_path) not in w.line


def test_without_proc_the_total_remains(tmp_path):
    w = bp.compare(bp.take_sample(None, tmp_path / "none"), bp.take_sample(None, tmp_path / "none"), 5)
    assert "cores" in w.line and "disk" not in w.line


def test_it_logs_from_its_own_thread_and_stops(caplog):
    with caplog.at_level(logging.INFO, logger=bp.logger.name):
        probe = bp.BusyProbe(window_s=0.1)
        probe.start()
        time.sleep(0.6)
        probe.stop()
        probe._thread.join(2)
    assert "[BUSY]" in caplog.text and not probe._thread.is_alive()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_second_install_replaces_the_first():
    first = bp.install()
    second = bp.install()
    try:
        first._thread.join(2)
        assert not first._thread.is_alive() and second._thread.is_alive()
    finally:
        second.stop()
