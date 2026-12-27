"""The key check must fail on a changed key: a comparison that cannot say no proves nothing."""

from pathlib import Path

import httpx
import pytest

from tools.release import check_node_key_survives
from tools.release.check_node_key_survives import compare, cut_off, panics, sign_in_with_google

FIRST = {"node_key_id": "n1", "key_id": "n1", "key_material_key_id": "a1"}


def test_the_same_keys_pass() -> None:
    assert compare(FIRST, dict(FIRST)) == []


def test_a_changed_or_missing_key_fails() -> None:
    assert compare(FIRST, {**FIRST, "node_key_id": "n2"}) == ["node_key_id changed: n1 -> n2"]
    assert compare(FIRST, {**FIRST, "key_material_key_id": "a2"}) == ["key_material_key_id changed: a1 -> a2"]
    assert len(compare(FIRST, {})) == 3


def test_nothing_to_compare_is_a_failure() -> None:
    assert compare({}, {}) != []


def test_panics_are_counted_over_the_start_log_and_the_homes_logs(tmp_path: Path) -> None:
    logs = tmp_path / "home" / "logs"
    logs.mkdir(parents=True)
    start = tmp_path / "start3.log"
    start.write_text("up\n", encoding="utf-8")
    assert panics(logs, start) == 0 and panics(tmp_path / "not there") == 0
    (logs / "ciris-server.log.2026-12-25").write_text(
        "thread '<unnamed>' (1) panicked at shutdown.rs:51\nthread 'a' panicked at b\n", encoding="utf-8"
    )
    start.write_text("thread '<unnamed>' (1) panicked at shutdown.rs:51\n", encoding="utf-8")
    assert panics(logs) == 2 and panics(logs, start) == 3


def test_a_node_that_was_cut_off_is_seen_once(tmp_path: Path) -> None:
    """The next start is judged by its own mark, not by the one the start before it left."""
    assert cut_off(tmp_path) == []
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "serving.json").write_text("{}", encoding="utf-8")
    assert len(cut_off(tmp_path)) == 1 and cut_off(tmp_path) == []


@pytest.mark.parametrize(
    "status, to, wrong",
    [
        (307, "https://accounts.google.com/o/oauth2/v2/auth?client_id=x", False),
        (307, "https://elsewhere.example/?https://accounts.google.com/", True),
        (404, "", True),
        (200, "", True),
    ],
)
def test_a_node_built_without_the_sign_in_is_seen(
    monkeypatch: pytest.MonkeyPatch, status: int, to: str, wrong: bool
) -> None:
    answer = httpx.Response(status, headers={"location": to} if to else {})
    monkeypatch.setattr(check_node_key_survives.httpx, "get", lambda *_, **__: answer)
    assert bool(sign_in_with_google()) is wrong
