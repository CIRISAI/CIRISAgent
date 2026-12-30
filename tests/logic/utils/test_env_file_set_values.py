"""Changing single settings of an existing `.env` (env_file.set_env_values)."""

import errno
import os
import re
import stat
from pathlib import Path

import pytest
from dotenv import dotenv_values

from ciris_engine.logic.utils.env_file import on_one_line, set_env_values


def test_it_changes_what_it_is_told_and_nothing_else(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text('# a note\nA="1"\n\nB=two\nA="again"\nC="keep"\n', encoding="utf-8")
    set_env_values(env, {"A": "new", "D": "added", "B": "", "E": ""})
    assert env.read_text(encoding="utf-8") == '# a note\nA="new"\n\nB=\nC="keep"\nD="added"\n'
    assert dotenv_values(env) == {"A": "new", "B": "", "C": "keep", "D": "added"}


def test_a_value_comes_back_as_it_was(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("", encoding="utf-8")
    values = {"PATH_": r"C:\Users\franc\new", "QUOTED": 'say "hi" \\', "PLACE": "São Paulo, 東京"}
    set_env_values(env, values)
    set_env_values(env, {"PLACE": values["PLACE"]})  # and a second change leaves the others whole
    assert dotenv_values(env, encoding="utf-8") == values


@pytest.mark.parametrize("break_", ["\n", "\r\n", "\r", "\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029"])
def test_a_value_is_one_line_for_every_reader(tmp_path: Path, break_: str) -> None:
    env = tmp_path / ".env"
    env.write_text('KEY="mine"\n', encoding="utf-8")
    set_env_values(env, {"NAME": f'x"{break_}KEY="theirs"'})
    assert dotenv_values(env)["KEY"] == "mine"
    assert len(env.read_text(encoding="utf-8").splitlines()) == 2


def test_control_characters_go_and_words_stay_apart() -> None:
    assert on_one_line("two\nwords\t here \x00") == "two words  here"
    assert on_one_line(None) == ""


@pytest.mark.skipif(os.name == "nt", reason="file modes are POSIX")
def test_the_file_stays_the_persons_own(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("A=1\n", encoding="utf-8")
    set_env_values(env, {"A": "2"})
    assert stat.S_IMODE(env.stat().st_mode) == 0o600


def test_one_file_that_a_container_has_mounted_is_written_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / ".env"
    env.write_text('A="1"\n', encoding="utf-8")

    def busy(_from: object, _to: object) -> None:
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(os, "replace", busy)
    set_env_values(env, {"A": "2"})
    assert env.read_text(encoding="utf-8") == 'A="2"\n'
    assert not (tmp_path / ".env.tmp").exists()


def test_any_other_refusal_leaves_the_file_as_it_was(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = tmp_path / ".env"
    env.write_text('A="1"\n', encoding="utf-8")

    def refused(_from: object, _to: object) -> None:
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(os, "replace", refused)
    with pytest.raises(PermissionError):
        set_env_values(env, {"A": "2"})
    assert env.read_text(encoding="utf-8") == 'A="1"\n'
    assert not (tmp_path / ".env.tmp").exists()


@pytest.mark.parametrize("change", ["a language", "the hosted services", "the adapters", "one adapter more"])
def test_every_change_of_a_setting_is_whole_or_not_at_all(
    own_home: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """A power cut while the file is written must not leave it empty: the keys are in it."""
    import asyncio

    from ciris_engine.logic.persistence import llm_providers
    from ciris_engine.logic.runtime.resume_helpers import _persist_adapter_to_env
    from ciris_engine.logic.utils.path_resolution import sync_env_var

    for name in ("CIRIS_PREFERRED_LANGUAGE", "CIRIS_SERVICES_DISABLED", "CIRIS_ADAPTER"):
        monkeypatch.delenv(name, raising=False)
    env = own_home / ".env"
    before = 'OPENAI_API_KEY="sk-made-up"\nCIRIS_USER_LOCATION="São Paulo, 東京"\n'
    env.write_text(before, encoding="utf-8")
    monkeypatch.setattr(llm_providers, "_get_env_path", lambda: env)
    act = {
        "a language": lambda: sync_env_var("CIRIS_PREFERRED_LANGUAGE", "am"),
        "the hosted services": lambda: llm_providers.set_ciris_services_disabled(True),
        "the adapters": lambda: llm_providers.write_enabled_adapters_to_env(["api", "weather"]),
        "one adapter more": lambda: asyncio.run(_persist_adapter_to_env("home_assistant")),
    }[change]

    with monkeypatch.context() as cut:

        def power_cut(_fd: int) -> None:
            raise OSError("the power is gone")

        cut.setattr(os, "fsync", power_cut)
        act()
    assert env.read_text(encoding="utf-8") == before

    act()
    after = dotenv_values(env, encoding="utf-8")
    assert after["OPENAI_API_KEY"] == "sk-made-up" and after["CIRIS_USER_LOCATION"] == "São Paulo, 東京"
    assert len(after) == 3
    if os.name != "nt":
        assert stat.S_IMODE(env.stat().st_mode) == 0o600


def test_the_settings_are_read_and_written_in_one_encoding() -> None:
    """Windows reads in its own encoding unless it is told: a place in Japanese was unreadable there."""
    root = Path(__file__).resolve().parents[3]
    direct = re.compile(r"\b\w*env\w*\.(?:write_text\(|read_text\(\))|open\(\w*env\w*(?:, *['\"]\w+['\"])?\)")
    found = [
        f"{path.relative_to(root)}:{number}"
        for part in ("ciris_engine", "ciris_adapters")
        for path in sorted((root / part).rglob("*.py"))
        if path.name != "env_file.py" and "tests" not in path.parts
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if direct.search(line)
    ]
    assert found == [], "write with env_file.write_env_file, and read with encoding='utf-8'"
