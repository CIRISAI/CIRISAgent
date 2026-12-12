"""The reader of CIRISClient's CSD/5 tag export (schema 2). The fixture is cut from a real export (client
feat/v62-csd5-uplift working tree, 2026-12-05): two tags each of CSD-010, CSD-082 and CSD-091, and one token root."""

import json
from pathlib import Path

import pytest

from tools.qa_runner.csd5.export import Csd5Export, Csd5ExportError, TagNotDrawn

FIXTURE = Path(__file__).with_name("csd5_export_fixture.json")


@pytest.fixture
def export() -> Csd5Export:
    return Csd5Export.load(FIXTURE)


def test_a_drawn_tag_resolves_to_itself(export: Csd5Export) -> None:
    assert export.tag("CSD-010", "btn_interact_attach") == "btn_interact_attach"


def test_a_tag_the_build_draws_under_its_old_name_resolves_to_the_old_name(export: Csd5Export) -> None:
    assert export.entry("CSD-082", "btn_setup_with_ai_back_ai").drawn is False
    assert export.tag("CSD-082", "btn_setup_with_ai_back_ai") == "btn_back"


def test_a_tag_the_build_does_not_draw_fails_the_step(export: Csd5Export) -> None:
    with pytest.raises(TagNotDrawn, match="btn_setup_with_ai_finish"):
        export.tag("CSD-082", "btn_setup_with_ai_finish")
    with pytest.raises(TagNotDrawn):
        export.seen("CSD-082", "btn_setup_with_ai_finish", ["btn_setup_with_ai_finish"])


def test_a_keyed_tag_is_filled_and_matched_by_pattern(export: Csd5Export) -> None:
    name = "btn_chat_attachment_open.<message>"
    assert export.tag("CSD-091", name, key="m1") == "btn_chat_attachment_open.m1"
    with pytest.raises(Csd5ExportError, match="needs a key"):
        export.tag("CSD-091", name)
    seen = export.seen("CSD-091", name, ["btn_chat_attachment_open.m1", "btn_chat_attachment_open", "btn_chat_back"])
    assert seen == ["btn_chat_attachment_open.m1"], "fullmatch on the pattern, never equality or a prefix"
    with pytest.raises(Csd5ExportError, match="takes no key"):
        export.tag("CSD-091", "btn_chat_back", key="m1")


def test_a_text_state_root_is_presence_only_and_a_token_root_compares(export: Csd5Export) -> None:
    assert export.state_holds("CSD-010", "state_interact_history", "populated", present=True, value="Vos messages")
    assert not export.state_holds("CSD-010", "state_interact_history", "populated", present=False, value=None)
    root = export.state_root("CSD-070", "state_commons_standing")
    assert root.compare_value
    good, other = root.states[0], root.states[-1]
    assert export.state_holds("CSD-070", "state_commons_standing", good, present=True, value=good)
    if other != good:
        assert not export.state_holds("CSD-070", "state_commons_standing", good, present=True, value=other)
    with pytest.raises(Csd5ExportError, match="not one of its states"):
        export.state_holds("CSD-010", "state_interact_history", "no_such_state", present=True, value=None)


def test_unknown_cards_and_tags_say_why(export: Csd5Export) -> None:
    not_gated = export.document.not_gated[0]
    with pytest.raises(Csd5ExportError, match="not gated"):
        export.card(not_gated)
    with pytest.raises(Csd5ExportError, match="not in the export"):
        export.card("CSD-999")
    with pytest.raises(Csd5ExportError, match="derives no tag"):
        export.tag("CSD-010", "btn_no_such_tag")


def test_an_export_for_another_client_or_schema_is_refused(tmp_path: Path) -> None:
    doc = json.loads(FIXTURE.read_text())
    with pytest.raises(Csd5ExportError, match="client under test is 9.9.9"):
        Csd5Export.load(FIXTURE, client_version="9.9.9")
    assert Csd5Export.load(FIXTURE, client_version=doc["client_version"]).client_version == doc["client_version"]
    old = tmp_path / "v1.json"
    old.write_text(json.dumps({**doc, "schema": 1}))
    with pytest.raises(Csd5ExportError, match="schema 1"):
        Csd5Export.load(old)
    with pytest.raises(Csd5ExportError, match="not a readable"):
        Csd5Export.load(tmp_path / "absent.json")


# ---- the setup wizard's privacy step reads its card from the export named by CIRIS_CSD5_EXPORT


class _Runner:
    def __init__(self) -> None:
        self.logged: list[str] = []

    def _log(self, line: str) -> None:
        self.logged.append(line)


def _privacy_card(monkeypatch, value):  # type: ignore[no-untyped-def]
    from tools.qa_runner.modules.web_ui.__main__ import DesktopAppTestRunner

    if value is None:
        monkeypatch.delenv("CIRIS_CSD5_EXPORT", raising=False)
    else:
        monkeypatch.setenv("CIRIS_CSD5_EXPORT", str(value))
    runner = _Runner()
    return DesktopAppTestRunner._privacy_card(runner), runner  # type: ignore[arg-type]


def test_no_export_means_no_privacy_step(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    assert _privacy_card(monkeypatch, None)[0] is None


def test_an_export_without_the_privacy_card_says_so(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    found, runner = _privacy_card(monkeypatch, Path(__file__).parent / "csd5_export_fixture.json")
    assert found is None and any("CSD-148" in line for line in runner.logged)


def test_an_export_with_the_privacy_card_is_returned(monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    raw = json.loads((Path(__file__).parent / "csd5_export_fixture.json").read_text())
    raw["cards"]["CSD-148"] = {"tags": {}, "state_roots": {"state_x": {"states": ["loading", "populated"], "value": "token"}}}
    path = tmp_path / "export.json"
    path.write_text(json.dumps(raw))
    found, _ = _privacy_card(monkeypatch, path)
    assert found is not None and found.state_holds("CSD-148", "state_x", "populated", True, "populated")
    assert not found.state_holds("CSD-148", "state_x", "populated", True, "loading")


def test_a_named_export_that_cannot_be_read_is_an_error(monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Negative control: a silent None here would skip the privacy step on a 0.6 client."""
    with pytest.raises(Csd5ExportError):
        _privacy_card(monkeypatch, tmp_path / "missing.json")
