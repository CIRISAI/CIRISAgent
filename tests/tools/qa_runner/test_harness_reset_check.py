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


def test_a_button_below_the_fold_is_scrolled_to(tmp_path, monkeypatch):
    class Screen:
        below = 3

        def tree(self):
            return [type("E", (), {"test_tag": "btn"})()]

        def click(self, tag):
            if self.below:
                raise rc.ScreenError("off screen")

        def scroll_to(self, tag):
            self.below -= 1

    monkeypatch.setattr(rc.time, "sleep", lambda s: None)
    window = rc.Window(tmp_path)
    window.drv = Screen()
    assert window.press("btn") and window.drv.below == 0


def test_only_the_key_line_is_emptied(tmp_path):
    (tmp_path / ".env").write_text('A="1"\nOPENAI_API_KEY="sk-x"\nOPENAI_MODEL="m"\n')
    assert rc.empty_the_key(tmp_path)
    assert (tmp_path / ".env").read_text() == 'A="1"\nOPENAI_API_KEY=""\nOPENAI_MODEL="m"\n'
    (tmp_path / ".env").write_text("A=1\n")
    assert not rc.empty_the_key(tmp_path)


def test_the_clock_keeps_the_first_sight_of_each_thing(monkeypatch):
    now, up, log = [100.0], [True], ["First run check result: false\n"]
    monkeypatch.setattr(rc.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(rc, "_open", lambda port: up[0])
    monkeypatch.setattr(rc, "window_log", lambda home: log[0])
    clock = rc.Clock(None)
    for at, port, line in ((101, True, ""), (102, False, ""), (103, False, ""), (109, True, "First run check result: true\n")):
        now[0], up[0] = float(at), port
        log[0] += line
        clock.look()
    assert clock.seen == {
        "node port closed": 2.0,
        "node port open again": 9.0,
        "app read 'true' as its first-run answer": 9.0,
    }


class ClaimWindow:
    """The wizard's last step after a claim that did not land: a failed line, and Try again when `offers`."""

    def __init__(self, offers=True):
        self.offers, self.pressed, self.stills = offers, [], []

    def shows(self, tag):
        return self.offers and tag == rc.CLAIM_AGAIN

    def text(self, tag):
        return {rc.CLAIM_ROW: "failed", rc.APPLY_NOTE: "No answer came back, so this may not have happened."}.get(tag, "")

    def press(self, tag, seconds=30.0):
        self.pressed.append(tag)
        return True

    def still(self, name):
        self.stills.append(name)

    def where(self):
        return "screen 'Setup'"


def try_again(monkeypatch, window, owner_after=2, set_up=True):
    """Run the step with a node that names its owner on the `owner_after`-th ask, and an agent that is `set_up`."""
    asked = [0]

    def owner():
        asked[0] += 1
        return "urn:ietf:params:oauth:ckt:sha-256:owner" if asked[0] >= owner_after else ""

    monkeypatch.setattr(rc, "_owner", owner)
    monkeypatch.setattr(rc, "_set_up", lambda: set_up and bool(window.pressed))
    monkeypatch.setattr(rc.time, "sleep", lambda s: None)
    clock = [0.0]

    def tick():
        clock[0] += 1.0
        return clock[0]

    monkeypatch.setattr(rc.time, "monotonic", tick)
    report = rc.probe.Report()
    return rc._try_again(report, window), {t.name: (t.status, t.why) for t in report.tests}


def test_try_again_is_pressed_once_the_node_has_its_owner_back(monkeypatch):
    window = ClaimWindow()
    went_on, said = try_again(monkeypatch, window, owner_after=3)
    assert went_on and window.pressed == [rc.CLAIM_AGAIN]
    assert said["claim_offers_try_again"][0] == "passed" and "No answer came back" in said["claim_offers_try_again"][1]
    assert said["try_again_sets_up"][0] == "passed" and "owned again" in said["try_again_sets_up"][1]
    assert window.stills == ["claim-did-not-land", "after-try-again"]


def test_a_setup_that_stopped_somewhere_else_is_not_retried(monkeypatch):
    window = ClaimWindow(offers=False)
    went_on, said = try_again(monkeypatch, window)
    assert not went_on and window.pressed == []
    assert said["claim_offers_try_again"][0] == "failed" and "screen 'Setup'" in said["claim_offers_try_again"][1]
    assert "try_again_sets_up" not in said


def test_try_again_that_does_not_set_up_fails_and_stops_the_check(monkeypatch):
    window = ClaimWindow()
    went_on, said = try_again(monkeypatch, window, set_up=False)
    assert not went_on and window.pressed == [rc.CLAIM_AGAIN]
    assert said["try_again_sets_up"][0] == "failed" and "not set up 180 s after that" in said["try_again_sets_up"][1]


def test_an_unclaimed_node_names_no_owner(monkeypatch):
    monkeypatch.setattr(rc.probe, "_call", lambda *a: (200, '{"owner": null, "nodes": []}'))
    assert rc._owner() == ""
    monkeypatch.setattr(rc.probe, "_call", lambda *a: (200, '{"owner": "urn:ietf:params:oauth:ckt:sha-256:x", "nodes": []}'))
    assert rc._owner() == "urn:ietf:params:oauth:ckt:sha-256:x"
    monkeypatch.setattr(rc.probe, "_call", lambda *a: (0, "no answer: refused"))
    assert rc._owner() == ""


def test_the_saved_key_counts_as_read_only_when_the_agent_says_so(monkeypatch):
    monkeypatch.setattr(rc.probe, "_call", lambda *a: (200, '{"data": {"llm_api_key_set": false, "llm_model": "m"}}'))
    assert rc._key_is_read("t") is False
    monkeypatch.setattr(rc.probe, "_call", lambda *a: (200, '{"data": {"llm_api_key_set": true}}'))
    assert rc._key_is_read("t") is True
    monkeypatch.setattr(rc.probe, "_call", lambda *a: (0, "no answer: refused"))
    assert rc._key_is_read("t") is False

