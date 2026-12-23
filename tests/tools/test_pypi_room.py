"""The room check has to say no to the release of 2026-12-23: 250 MiB free, 294 needed."""

from tools.release.pypi_room import GIB, MIB, Held, refused

NEW = {"a-any.whl": 16 * MIB, "a-mac.whl": 97 * MIB, "a-linux.whl": 92 * MIB, "a-win.whl": 90 * MIB}


def _held(free_mib: int) -> Held:
    return Held({"old.whl": 10 * GIB - free_mib * MIB}, 294 * MIB)


def test_a_release_that_fits_passes() -> None:
    assert refused("ciris-agent", NEW, _held(295), 10, 100) == []


def test_a_release_that_does_not_fit_fails_and_says_what_to_do() -> None:
    wrong = refused("ciris-agent", NEW, _held(250), 10, 100)
    assert len(wrong) == 1
    assert "needs 295 MiB on PyPI and 250 MiB are free" in wrong[0] and "/manage/project/ciris-agent/releases/" in wrong[0]


def test_files_that_are_up_already_need_no_room() -> None:
    there = Held({"old.whl": 10 * GIB - 100 * MIB, "a-any.whl": 0, "a-mac.whl": 0, "a-linux.whl": 0}, 0)
    assert refused("ciris-agent", NEW, there, 10, 100) == [], "the rest of a half-done release must be able to go up"


def test_one_file_over_the_limit_fails() -> None:
    assert refused("ciris-agent", {"a-mac.whl": 101 * MIB}, _held(5000), 10, 100) == [
        "a-mac.whl is 101.0 MiB; PyPI takes 100 MiB per file"
    ]


def test_an_organisations_limits_can_be_set() -> None:
    assert refused("ciris-agent", {"a-mac.whl": 101 * MIB}, _held(0), 20, 200) == []
