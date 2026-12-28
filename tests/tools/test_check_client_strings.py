"""The gate that keeps pinned-client strings from rendering raw in the app."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "check_client_strings", Path(__file__).resolve().parents[2] / "tools" / "dev" / "check_client_strings.py"
)
assert _spec and _spec.loader
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)


def test_a_client_key_missing_from_the_bundle_is_reported() -> None:
    client = {"mobile": {"owned_agents_claim": "Claim a node"}, "nav": {"surface": {"owned_agents": "Agents you own"}}}
    bundle = {"mobile": {"other": "x"}}
    assert gate.missing_keys(client, bundle) == ["mobile.owned_agents_claim", "nav.surface.owned_agents"]


def test_agent_owned_sections_are_not_the_clients_to_add() -> None:
    client = {"prompts": {"language_guidance": "old flat string"}, "_meta": {"language": "en"}}
    assert gate.missing_keys(client, {"prompts": {"language_guidance": {"01_preamble": "x"}}}) == []


def test_merge_adds_only_what_is_missing_and_replaces_nothing() -> None:
    client = {"mobile": {"keep": "client text", "new": "added"}, "nav": {"surface": {"a": "1", "b": "2"}}}
    bundle = {"mobile": {"keep": "agent text"}, "prompts": {"x": "y"}}
    assert gate.merge_missing(client, bundle) == 3
    assert bundle["mobile"] == {"keep": "agent text", "new": "added"}
    assert bundle["nav"] == {"surface": {"a": "1", "b": "2"}}
    assert gate.missing_keys(client, bundle) == []


def test_merge_leaves_agent_owned_sections_alone() -> None:
    bundle = {"prompts": {"language_guidance": {"01_preamble": "x"}}}
    assert gate.merge_missing({"prompts": {"language_guidance": "old", "new_one": "z"}}, bundle) == 0
    assert bundle == {"prompts": {"language_guidance": {"01_preamble": "x"}}}


def test_what_the_client_reworded_is_taken_and_a_translation_of_ours_is_kept() -> None:
    before = {"mobile": {"reworded": "alt", "ours": "vom Client", "english_changed": "leer lassen"}}
    client = {"mobile": {"reworded": "neu", "ours": "vom Client", "english_changed": "Name des Modells"}}
    bundle = {"mobile": {"reworded": "alt", "ours": "von uns", "english_changed": "leer lassen, bitte"}}
    assert gate.take_reworded(client, before, bundle, set()) == 2
    assert bundle["mobile"] == {"reworded": "neu", "ours": "von uns", "english_changed": "Name des Modells"}


def test_a_key_whose_english_differs_is_taken_in_every_locale() -> None:
    """The client had reworded it before the release that is replaced, so no change since then shows it."""
    same = {"mobile": {"setup_agent_model_hint": "Name des Modells"}}
    bundle = {"mobile": {"setup_agent_model_hint": "leer lassen für den Standard"}}
    assert gate.take_reworded(same, same, bundle, set()) == 0
    assert gate.take_reworded(same, same, bundle, {"mobile.setup_agent_model_hint"}) == 1
    assert bundle == same


def test_the_agents_own_texts_are_never_taken_from_the_client() -> None:
    client = {"conscience": {"a": "client"}, "prompts": {"b": "client"}, "agent": {"completed_without_reply": "client"}}
    bundle = {"conscience": {"a": "ours"}, "prompts": {"b": "ours"}, "agent": {"completed_without_reply": "ours"}}
    assert gate.worded_differently(client, bundle) == {}
    assert gate.take_reworded(client, {}, bundle, {"conscience.a", "prompts.b"}) == 0


def _integrity():
    spec = importlib.util.spec_from_file_location(
        "check_localization_integrity",
        Path(__file__).resolve().parents[2] / "tools" / "dev" / "check_localization_integrity.py",
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


def test_a_translated_placeholder_is_still_corrupt() -> None:
    check = _integrity().check_placeholders
    found = check("am", {"k": "የ {የተጠቃሚ} ስም"}, {"k": "the {user} name"}, set())
    assert [f.check for f in found if f.check == "placeholder-corrupt"] == ["placeholder-corrupt"]


def test_literal_sample_text_identical_to_english_is_not_corrupt() -> None:
    check = _integrity().check_placeholders
    en = {"k": '{"transport_destination": {…}, "signature": …}'}
    found = check("am", {"k": '{"transport_destination": {…}, "signature": …} ምሳሌ'}, en, set())
    assert [f for f in found if f.check == "placeholder-corrupt"] == []


def test_the_integrity_gate_loads_after_the_lane_copy_of_the_sync_module(monkeypatch) -> None:
    """``localization/check_localization_sync.py`` (the lane copy) shares the bare module name with
    ``tools/dev/check_localization_sync.py``. A worker that imported the lane copy first made the
    integrity gate's bare import resolve to it (no ``PRIMARY_BUNDLE``): CI shard 6 at 39dc561a0."""
    import sys

    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "check_localization_sync", root / "localization" / "check_localization_sync.py"
    )
    assert spec and spec.loader
    lane = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lane)
    assert not hasattr(lane, "PRIMARY_BUNDLE"), "premise: the lane copy is a different module"
    monkeypatch.setitem(sys.modules, "check_localization_sync", lane)
    assert _integrity().PRIMARY_BUNDLE


def test_a_phones_copy_that_is_not_the_bundles_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """In any language, and a copy that isn't there at all: the phones read these files, not the bundle."""
    bundle, android, ios = (tmp_path / name for name in ("bundle", "android", "ios"))
    for folder in (bundle, android, ios):
        folder.mkdir()
        for language in ("en", "sw", "zh"):
            (folder / f"{language}.json").write_text('{"mobile": {"a": "1", "b": "2"}}\n', encoding="utf-8")
    monkeypatch.setattr(gate, "ROOT", tmp_path)
    monkeypatch.setattr(gate, "BUNDLE", bundle)
    monkeypatch.setattr(gate, "MIRRORS", [android, ios])
    names = ["en.json", "sw.json", "zh.json"]
    assert gate.copies_that_differ(names) == []
    (android / "sw.json").write_text('{"mobile": {"a": "1"}}\n', encoding="utf-8")
    (ios / "zh.json").unlink()
    assert gate.copies_that_differ(names) == ["android/sw.json", "ios/zh.json"]


def test_todays_copies_are_the_bundles() -> None:
    names = [path.name for path in (gate.ROOT / "apps/ios/iosApp/localization").glob("*.json")]
    assert len(names) >= 29
    assert gate.copies_that_differ(names) == []
