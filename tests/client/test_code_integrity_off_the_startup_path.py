"""Code-integrity hashing no longer delays the phone's startup (3.0.10).

mobile_main hashed the agent's 1,086 files (~3.5 s on a phone) and only then started the runtime. It now hashes on a
thread while the runtime starts, and attestation -- the hash file's only reader -- waits for THIS boot's file rather
than reading the one the last boot left behind.
"""

import json
import threading
import time
from unittest.mock import patch

import pytest

from ciris_engine.logic.services.infrastructure.authentication.attestation import hashes


@pytest.fixture(autouse=True)
def _no_pending_hashes():
    hashes._startup_hashes_written = None
    yield
    hashes._startup_hashes_written = None


def _write(home, total_hash):
    (home / hashes.HASHES_FILENAME).write_text(
        json.dumps({"agent_version": "3.0.10", "total_hash": total_hash, "module_hashes": {"ciris_engine/a.py": "00"}})
    )


def test_attestation_waits_for_this_boots_hashes_not_the_last_boots(tmp_path):
    _write(tmp_path, "stale")
    written = hashes.expect_startup_hashes()

    def finish_hashing():
        time.sleep(0.3)
        _write(tmp_path, "fresh")
        written.set()

    threading.Thread(target=finish_hashing).start()
    started = time.monotonic()
    wrapper, _ = hashes.load_python_hashes(str(tmp_path))
    assert time.monotonic() - started >= 0.25
    assert wrapper is not None
    assert wrapper.total_hash == "fresh"


def test_without_background_hashing_the_file_is_read_at_once(tmp_path):
    _write(tmp_path, "only")
    started = time.monotonic()
    wrapper, _ = hashes.load_python_hashes(str(tmp_path))
    assert time.monotonic() - started < 0.2
    assert wrapper is not None


def test_a_hashing_thread_that_never_finishes_does_not_hang_attestation(tmp_path):
    _write(tmp_path, "stale")
    hashes.expect_startup_hashes()
    with patch.object(hashes, "STARTUP_HASHES_WAIT_SECS", 0.2):
        started = time.monotonic()
        hashes.load_python_hashes(str(tmp_path))
    assert time.monotonic() - started < 2


def test_the_mobile_entry_point_hashes_in_the_background_and_always_signals():
    import android.app.src.main.python.mobile_main as mobile_main

    release = threading.Event()

    def slow_hash(save_to_file):
        release.wait(5)
        raise RuntimeError("disk went away")

    with patch.object(mobile_main, "verify_code_integrity", side_effect=slow_hash):
        started = time.monotonic()
        thread = mobile_main._start_background_integrity()
        assert time.monotonic() - started < 0.5, "the caller must not wait for hashing"
        written = hashes._startup_hashes_written
        assert written is not None and not written.is_set()
        release.set()
        thread.join(5)
    assert written.is_set(), "a failed hash must still release attestation"
