"""A translated prompt asks for the same answer as the English one (CIRISAgent#1428).

The English deferral prompt gained ``proposed_amendment`` and ``m1_justification``; the 28 translations had been made
before that. So in 28 languages a Wise Authority could be asked to approve a change of the agent's identity without the
exact text of it or the reason, because nothing had asked the model for them.
"""

import re
from pathlib import Path

import pytest
import yaml

PROMPTS = Path(__file__).resolve().parents[4] / "ciris_engine" / "logic" / "dma" / "prompts"
FIELD = re.compile(r'^\s*-\s*"([a-z0-9_]+)"\s*[:：]', re.M)


def fields(path: Path) -> set:
    return set(FIELD.findall(yaml.safe_load(path.read_text(encoding="utf-8")).get("response_format") or ""))


CASES = [
    (english.name, english, path)
    for english in sorted(PROMPTS.glob("*.yml"))
    for path in sorted(PROMPTS.glob(f"localized/*/{english.name}"))
]


def test_the_deferral_prompt_is_among_them() -> None:
    names = fields(PROMPTS / "dsaspdma.yml")
    assert {"proposed_amendment", "m1_justification", "defer_until"} <= names
    assert sum(name == "dsaspdma.yml" for name, _, _ in CASES) == 28


@pytest.mark.parametrize("name, english, path", CASES, ids=[f"{p.parent.name}-{n}" for n, _, p in CASES])
def test_every_field_of_the_english_answer_is_asked_for(name: str, english: Path, path: Path) -> None:
    assert fields(english) - fields(path) == set()


def _texts(folder: str) -> dict:
    """Every text of the prompts in one folder, by file and field."""
    return {
        (path.name, field): text
        for base in (PROMPTS, PROMPTS.parents[1] / "conscience" / "prompts")
        for path in sorted((base / folder).glob("*.yml"))
        for field, text in (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).items()
        if isinstance(text, str)
    }


def test_no_language_holds_the_text_of_another() -> None:
    """Fourteen texts of the Persian prompts were the Arabic ones, among them what is read before every action (#952)."""
    english = _texts(".")
    seen: dict = {}
    for language in sorted(p.name for p in (PROMPTS / "localized").iterdir() if p.is_dir()):
        for key, text in _texts(f"localized/{language}").items():
            if len(text) > 40 and text != english.get(key):
                seen.setdefault((key, text), []).append(language)
    assert not {key: languages for (key, _), languages in seen.items() if len(languages) > 1}


def test_persian_is_written_with_persian_letters() -> None:
    # yeh, kaf, teh marbuta, alef maksura: Persian has letters of its own for them, or none
    arabic = re.compile("[\u064a\u0643\u0629\u0649]")
    assert not {key for key, text in _texts("localized/fa").items() if arabic.search(text)}
