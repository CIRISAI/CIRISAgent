"""What people are told about forgetting is what the agent does.

Somebody whose temporary consent has run out, or who has withdrawn theirs, is forgotten (``consent/forgetting.py``). The
kind of consent changes neither what the assistant notes until then, nor whether it keeps who somebody is. Whoever builds
one of these changes the sentence and this test together.
"""

import json
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ciris_engine.logic.adapters.api.routes.consent import STREAM_METADATA
from ciris_engine.logic.adapters.api.routes.dsar import _build_response_message
from ciris_engine.schemas.consent.core import ConsentDecayStatus, ConsentStream

ROOT = Path(__file__).resolve().parents[3]
BUNDLES = [
    ROOT / "ciris_engine" / "data" / "localized",
    ROOT / "apps" / "android" / "src" / "main" / "assets" / "localization",
    ROOT / "apps" / "ios" / "iosApp" / "localization",
    ROOT / "apps" / "ios" / "Resources" / "app" / "localization",
]
LANGUAGES = sorted(json.loads((BUNDLES[0] / "manifest.json").read_text(encoding="utf-8"))["languages"])


@pytest.mark.parametrize("stream", list(ConsentStream))
def test_the_consent_page_claims_only_what_is_built(stream: ConsentStream) -> None:
    """The app turns the flags into sentences: "When it expires, the AI assistant forgets you", "The AI assistant doesn't
    learn from your conversations", "The AI assistant doesn't keep who you are"."""
    says = STREAM_METADATA[stream]
    assert says["auto_forget"] is (stream is ConsentStream.TEMPORARY)
    assert says["learning_enabled"] is True
    assert says.get("identity_removed", False) is False


def test_a_deletion_request_is_not_answered_with_a_date() -> None:
    now = datetime(2026, 12, 27, tzinfo=timezone.utc)
    decay = ConsentDecayStatus(
        user_id="42",
        decay_started=now,
        identity_severed=True,
        patterns_anonymized=False,
        decay_complete_at=now + timedelta(days=90),
        safety_patterns_retained=0,
    )
    said = _build_response_message("delete", False, "someone@example.org", None, None, decay)
    assert "deletes what it has noted about you" in said
    assert "chat messages are no longer shown or used" in said
    assert "2027" not in said and "90 days" not in said


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_questions_before_a_change_say_what_happens(language: str) -> None:
    """In every language and every copy: before Temporary, that one is forgotten (after 14 days, in the language's own
    digits, or "when it expires"); before Anonymous, that nothing is deleted by it."""
    for bundle in BUNDLES:
        texts = json.loads((bundle / f"{language}.json").read_text(encoding="utf-8"))["mobile"]
        question = texts["consent_switch_anonymous"]
        asked = texts["consent_switch_stream"].replace("{stream}", texts["consent_stream_anonymous"])
        told = question.removeprefix(asked).strip()
        assert question.startswith(asked) and "{" not in question
        assert len(told) > 10 and told in texts["consent_leave_partnered"]
        question = texts["consent_switch_temporary"]
        numbers = "".join(str(unicodedata.digit(c)) if c.isdigit() else " " for c in question).split()
        assert numbers == ["14"] or texts["consent_forgets"] in question
