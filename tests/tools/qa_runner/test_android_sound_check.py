"""tools/qa_runner/android_sound/sound_check.py: what it calls good, and that silence is not."""

import array
import importlib.util
import math
import sys
from pathlib import Path
from typing import List

import pytest

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "android_sound_check", ROOT / "tools" / "qa_runner" / "android_sound" / "sound_check.py"
)
assert _spec and _spec.loader
check = importlib.util.module_from_spec(_spec)
sys.modules["android_sound_check"] = check
_spec.loader.exec_module(check)


def _tone(hz: float, seconds: float, loud: int = 6000) -> array.array:  # type: ignore[type-arg]
    return array.array(
        "h", (int(loud * math.sin(2 * math.pi * hz * i / check.RATE)) for i in range(int(check.RATE * seconds)))
    )


def _recording(*parts: "tuple[float, float, float]") -> "check.Recording":
    """(from second, to second, Hz; 0 is silence), in pieces of 20 ms as parec gives them."""
    pieces = []
    for start, end, hz in parts:
        sound = _tone(hz or 100, end - start, 6000 if hz else 0)
        for i in range(0, len(sound), 960):
            pieces.append((100 + start + i / check.RATE, sound[i : i + 960].tobytes()))
    return check.Recording(pieces)


def _lines(*texts: "tuple[float, str]") -> List["check.Line"]:
    return [check.Line(100 + at, text) for at, text in texts]


CALL = _lines(
    (0.0, "C a call: 660 Hz begins"),
    (4.9, "C a call | frames 240 of 245 | first after 90 ms | longest gap 42 ms | rms 4100 | 440 Hz share 0.97"),
    (5.0, "C a call: ends, echo canceller false"),
    (5.1, "DONE"),
)


def test_a_tone_is_known_by_its_height() -> None:
    assert check.share(_tone(660, 0.05), 660) > 0.95
    assert check.share(_tone(660, 0.05), 880) < 0.05
    assert check.share(_tone(660, 0.05, 0), 660) == 0


def test_a_call_with_sound_both_ways_is_good() -> None:
    report, wrong, remarks = check.judge(CALL, _recording((0.0, 0.1, 0), (0.1, 5.0, 660)))
    assert (wrong, remarks) == ([], [])
    assert any("660 Hz heard after 1" in line for line in report)


@pytest.mark.parametrize("sound", [_recording((0.0, 5.0, 0)), _recording((0.0, 5.0, 880)), check.Recording()])
def test_a_silent_or_wrong_loudspeaker_is_not(sound: "check.Recording") -> None:
    assert check.judge(CALL, sound)[1] == ["C a call: the loudspeaker gave 0.0 of 5.0 s"]


@pytest.mark.parametrize(
    "line, why",
    [
        ("frames 0 of 245 | first after -1 ms | longest gap 0 ms | rms 0 | 440 Hz share 0.00", "gave 0 of 245 frames"),
        ("frames 240 of 245 | first after 9 ms | longest gap 42 ms | rms 0 | 440 Hz share 0.00", "did not hear"),
    ],
)
def test_a_dead_or_deaf_microphone_is_not(line: str, why: str) -> None:
    lines = [CALL[0], check.Line(104.9, "C a call | " + line), *CALL[2:]]
    wrong = check.judge(lines, _recording((0.0, 5.0, 660)))[1]
    assert len(wrong) == 1 and why in wrong[0]


def test_a_slow_machine_is_remarked_and_no_error() -> None:
    """The third round on GitHub: a cold codec in the first call, and every second frame late."""
    slow = "C a call | frames 138 of 300 | first after 477 ms | longest gap 366 ms | rms 12700 | 440 Hz share 0.61"
    tone = [(i * 0.03, i * 0.03 + 0.02, 660.0) for i in range(166)]
    nothing = [(i * 0.03 + 0.02, i * 0.03 + 0.03, 0.0) for i in range(166)]
    _, wrong, remarks = check.judge([CALL[0], check.Line(104.9, slow), *CALL[2:]], _recording(*sorted(tone + nothing)))
    assert wrong == []
    assert len(remarks) == 2 and "366 ms" in "".join(remarks) and "stutters" in "".join(remarks)


def test_the_ring_is_heard_in_its_own_time_and_without_the_microphone() -> None:
    ring = _lines(
        (0.0, "R the ring: 480 Hz begins"),
        (1.0, "R microphones in use while it rings: 0"),
        (8.0, "R the ring: ends"),
        (8.1, "DONE"),
    )
    good = _recording((0.0, 2.0, 480), (2.0, 6.0, 0), (6.0, 8.0, 480))
    assert check.judge(ring, good)[1] == []
    assert check.judge(ring, _recording((0.0, 8.0, 0)))[1] == ["R the ring: the loudspeaker gave 0.0 of 4.0 s"]
    listening = [ring[0], check.Line(101.0, "R microphones in use while it rings: 1"), *ring[2:]]
    assert check.judge(listening, good)[1] == ["the microphone is open while it rings"]


@pytest.mark.parametrize("ms, remarked", [("31.5, 4.2, 2.0, 1.9, 1.9", True), ("6.1, 2.0, 1.9, 1.9, 1.9", False)])
def test_a_codec_too_slow_when_cold_is_remarked(ms: str, remarked: bool) -> None:
    line = check.Line(99.0, f"W the codec, ms for each 20 ms of sound, second by second: {ms}")
    _, wrong, remarks = check.judge([line, *CALL], _recording((0.0, 5.0, 660)))
    assert wrong == [] and any("cold codec" in r for r in remarks) is remarked


def test_an_app_that_ends_early_is_not_good() -> None:
    assert "the app did not come to its end" in check.judge(CALL[:2], check.Recording())[1]
    assert "the app did not come to its end" in check.judge([], check.Recording())[1]


def _picture(used: int, back: int = 120) -> "tuple[float, str]":
    return (
        6.0,
        f"P a camera held upright | 480x640 at 15 a second, 400 kbit/s allowed | av1 | used {used} kbit/s | first picture "
        f"21000 bytes | back {back} of 120 | likeness 31.2 dB | 24.0 ms to encode one",
    )


@pytest.mark.parametrize(
    "line, wrong, remarks",
    [
        (_picture(388), [], []),
        (_picture(39), ["P a camera held upright: a smeared picture, 39 of the 400 kbit/s allowed are used"], []),
        (_picture(388, back=60), ["P a camera held upright: 60 of 120 pictures came back"], []),
        (_picture(700), [], ["P a camera held upright: 700 kbit/s, where 400 are allowed"]),
        ((6.0, "P a camera held upright | NO ENCODER"), ["P a camera held upright | NO ENCODER"], []),
    ],
)
def test_a_starved_picture_is_an_error(line: "tuple[float, str]", wrong: List[str], remarks: List[str]) -> None:
    lines = [*CALL[:-1], *_lines(line, (7.0, "DONE"))]
    assert check.judge(lines, _recording((0.0, 0.1, 0), (0.1, 5.0, 660)))[1:] == (wrong, remarks)
