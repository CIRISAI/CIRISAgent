"""The QA runner's literal UI tags may only fall (CSD/5: a tag is derived from a card, never written by hand)."""

import json

from tools.qa_runner.csd5 import literal_tags


def test_no_client_driving_module_gains_a_literal_tag() -> None:
    baseline = json.loads(literal_tags.BASELINE.read_text())
    assert literal_tags.check(baseline, literal_tags.count()) == []


def test_the_ratchet_goes_red_on_a_planted_tag() -> None:
    baseline = json.loads(literal_tags.BASELINE.read_text())
    now = dict(literal_tags.count())
    some = next(iter(now))
    now[some] += 1
    now["tools/qa_runner/modules/web_ui/new_flow.py"] = 1
    grew = literal_tags.check(baseline, now)
    assert len(grew) == 2
    assert any(g.startswith(some + ":") for g in grew)
    assert any(g.startswith("tools/qa_runner/modules/web_ui/new_flow.py:") for g in grew)


def test_the_pattern_finds_tags_and_not_prose() -> None:
    found = literal_tags.TAG.findall('click("btn_interact_send") wait(\'state_interact.ok\') log("button pressed")')
    assert found == ["btn_interact_send", "state_interact.ok"]
