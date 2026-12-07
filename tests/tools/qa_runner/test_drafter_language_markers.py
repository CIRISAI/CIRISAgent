"""The streaming localization check reads its markers from the drafter files, for every locale.

PDMA is one universal file and IDMA is English for every locale (2026-12-04), so the check reads the drafter
(ASPDMA), the call that is localized. Its old hand-kept markers named CSDMA and PDMA headers that no longer exist,
and the 3.0 release build failed localization on an agent whose drafter prompt was Amharic (47751734813).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.qa_runner.modules.streaming_verification import StreamingVerificationModule

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = json.loads((ROOT / "ciris_engine/data/localized/manifest.json").read_text(encoding="utf-8"))
LANGUAGES = [entry["code"] if isinstance(entry, dict) else entry for entry in MANIFEST["languages"]]


@pytest.mark.parametrize("language", [code for code in LANGUAGES if code != "en"])
def test_every_locale_has_drafter_markers_that_are_not_english(language: str) -> None:
    english = set(StreamingVerificationModule.drafter_language_markers("en"))
    local = StreamingVerificationModule.drafter_language_markers(language)
    assert local, f"{language}: every drafter guidance field is still the English text; the check could not tell"
    assert not english & set(local)


def test_english_markers_come_from_the_english_drafter() -> None:
    assert "CRITICAL for TOOL action:" in StreamingVerificationModule.drafter_language_markers("en")


def test_an_unknown_locale_has_no_markers() -> None:
    assert StreamingVerificationModule.drafter_language_markers("xx") == []
