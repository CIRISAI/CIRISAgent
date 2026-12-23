"""Made-up rows must never reach a phone that is on a network: its node would offer them to everybody's."""

import subprocess
from pathlib import Path
from typing import List

import pytest

from tools.qa_runner import android_upgrade_check as check


class FakePhone(check.Phone):
    """A phone whose network answers are given in order; it notes what was asked of it."""

    def __init__(self, networks: List[str], out: Path) -> None:
        super().__init__("emulator-5554", out)
        self.networks = networks
        self.asked: List[str] = []

    def adb(self, *args: str, timeout: float = 180) -> "subprocess.CompletedProcess[bytes]":
        self.asked.append(" ".join(args))
        said = b""
        if "dumpsys connectivity" in self.asked[-1]:
            now = self.networks.pop(0) if len(self.networks) > 1 else self.networks[0]
            said = f"NetworkFactories:\n\nActive default network: {now}\n".encode() if now else b"nothing of use"
        return subprocess.CompletedProcess(args, 0, said, b"")


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check.time, "sleep", lambda s: None)


def test_a_phone_that_goes_off_the_network_is_accepted(tmp_path: Path) -> None:
    phone = FakePhone(["100", "none"], tmp_path)
    phone.off_the_network()
    assert any("airplane-mode enable" in a for a in phone.asked)


@pytest.mark.parametrize("networks", [["100"], ["none"], [""], ["100", ""]])
def test_a_phone_that_cannot_be_shown_to_be_off_is_refused(networks: List[str], tmp_path: Path) -> None:
    """It stays on; it said `none` before anything was done; it does not say; it stops saying."""
    with pytest.raises(SystemExit, match="could not be shown to be off the network"):
        FakePhone(networks, tmp_path).off_the_network()


def test_no_rows_go_into_a_phone_on_a_network(tmp_path: Path) -> None:
    phone = FakePhone(["100"], tmp_path)
    with pytest.raises(SystemExit, match="on a network"):
        phone.add_strangers(tmp_path / "rows.db", tmp_path)
    assert not any("push" in a or "cat" in a for a in phone.asked)


def test_an_app_that_is_gone_is_not_a_quiet_one(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="not running"):
        FakePhone(["none"], tmp_path).used()


class OpeningPhone(FakePhone):
    """A phone whose agent begins to open its store at the fourth look; `quick`: and has it open at once."""

    def __init__(self, out: Path, quick: bool) -> None:
        super().__init__(["none"], out)
        self.quick, self.looks = quick, 0

    def start(self) -> None:
        self.asked.append("start")

    def adb(self, *args: str, timeout: float = 180) -> "subprocess.CompletedProcess[bytes]":
        if "grep -h DB_INIT" not in " ".join(args):
            return super().adb(*args, timeout=timeout)
        self.looks += 1
        said = "phase=bootstrap begin\nphase=bootstrap complete\n"  # the old app's own start
        if self.looks > 3:
            said += "phase=bootstrap begin\n" + ("phase=bootstrap complete\n" if self.quick else "")
        return subprocess.CompletedProcess(args, 0, said.encode(), b"")


@pytest.mark.parametrize("quick, middle", [(False, True), (True, False)])
def test_the_app_is_ended_in_the_middle_and_says_so_when_it_was_too_late(quick: bool, middle: bool, tmp_path: Path) -> None:
    phone = OpeningPhone(tmp_path, quick)
    was, said = phone.end_while_opening()
    assert was is middle and any("force-stop" in a for a in phone.asked)
    assert ("shows nothing" in said) is not middle
