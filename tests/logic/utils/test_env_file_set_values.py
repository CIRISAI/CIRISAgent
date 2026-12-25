"""Changing single settings of an existing `.env` (env_file.set_env_values)."""

import os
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
