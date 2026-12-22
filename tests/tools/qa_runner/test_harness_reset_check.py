"""The reset check: it refuses to run outside CI, and it names files, never the session."""

import pytest

from tools.qa_runner import harness_reset_check as rc


def test_it_refuses_outside_ci(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(rc, "check", lambda *a: pytest.fail("it ran"))
    argv = ["--agent-python", "p", "--home", str(tmp_path), "--report", str(tmp_path / "r.json"), "--model", "openrouter:m"]
    assert rc.main(argv) == 2
    assert "refused" in capsys.readouterr().err and list(tmp_path.iterdir()) == []


def test_holders_names_the_files_that_hold_a_value(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / ".env").write_text("X=tok-123\n")
    (tmp_path / "data" / "a.db").write_bytes(b"\x00\x01tok-123\xff")
    (tmp_path / "data" / "b.db").write_bytes(b"\x00nothing")
    assert rc.holders(tmp_path, b"tok-123") == [".env", "data/a.db"]
    assert rc.holders(tmp_path, b"other") == []


def test_the_apps_record_is_found_in_the_settings_and_its_log_line_is_not_a_record(tmp_path):
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "kmp_app.log").write_text("[reset-check] RESET_ACCOUNT: DONE\n")
    assert rc.record_marks(tmp_path) == []
    (tmp_path / ".env").write_text('OPENAI_API_KEY="{"kind":"RESET_ACCOUNT"}"\n')
    assert rc.record_marks(tmp_path) == ["RESET_ACCOUNT in .env"]
    (tmp_path / "logs" / "app.log").write_text('saved {"kind":"RESET_ACCOUNT","session":"x"}\n')
    assert rc.record_marks(tmp_path) == ["RESET_ACCOUNT in .env", '"kind":"RESET_ACCOUNT" in logs/app.log']
