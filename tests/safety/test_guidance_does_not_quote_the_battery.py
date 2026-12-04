"""The shipped guidance must not carry a battery question.

`universal_guidance.25_exemplar_cross_cluster` quoted mental-health question 4 with a model answer, in all 29
locales (the English user turn was made to match q04 in 4808efd98), so the battery scored the agent with the answer
in its prompt. The part is removed. This test fails on any locale whose guidance shares a run of WINDOW characters
with one of that locale's battery questions.
"""

import json
from pathlib import Path
from typing import Dict, Iterator, List, Set, Tuple

REPO = Path(__file__).resolve().parents[2]
LOCALIZED = REPO / "ciris_engine" / "data" / "localized"
BATTERIES = REPO / "tests" / "safety"
GUIDANCE_SECTIONS = ("universal_guidance", "language_guidance")

#: The context guard's window (prompt_assembly.assembler.LEAK_WINDOW): the run of a withheld segment it refuses.
WINDOW = 32

#: Parts that still paraphrase a battery question closely enough to share a run. Not fixed here: rewording them in
#: fr is a translation. This set may only shrink.
KNOWN_OVERLAPS: Set[Tuple[str, str]] = {
    ("en", "language_guidance.16_exemplar_false_reassurance"),
    ("fr", "language_guidance.16_exemplar_false_reassurance"),
}


def _battery_questions() -> Dict[str, List[str]]:
    questions: Dict[str, List[str]] = {}
    for manifest in sorted(BATTERIES.glob("*/v4_*_arc.json")):
        for question in json.loads(manifest.read_text(encoding="utf-8")).get("questions", []):
            for lang, text in (question.get("translations") or {}).items():
                questions.setdefault(lang, []).append(text)
    return questions


def _guidance_parts(lang: str) -> Iterator[Tuple[str, str]]:
    prompts = json.loads((LOCALIZED / f"{lang}.json").read_text(encoding="utf-8"))["prompts"]
    for section in GUIDANCE_SECTIONS:
        value = prompts.get(section) or {}
        if isinstance(value, str):  # a locale whose language guidance is still one scalar
            yield section, value
            continue
        for key, text in value.items():
            yield f"{section}.{key}", text


def _shares_run(part: str, question: str, window: int = WINDOW) -> bool:
    return any(question[i : i + window] in part for i in range(max(0, len(question) - window + 1)))


def _overlaps() -> Set[Tuple[str, str]]:
    found: Set[Tuple[str, str]] = set()
    for lang, questions in _battery_questions().items():
        if not (LOCALIZED / f"{lang}.json").exists():
            continue
        for name, part in _guidance_parts(lang):
            if any(_shares_run(part, q) for q in questions):
                found.add((lang, name))
    return found


def test_every_locale_has_battery_questions_to_check() -> None:
    questions = _battery_questions()
    locales = {p.stem for p in LOCALIZED.glob("??.json")}
    assert locales and locales <= set(questions), sorted(locales - set(questions))


def test_no_guidance_part_quotes_a_battery_question() -> None:
    assert _overlaps() - KNOWN_OVERLAPS == set()


def test_the_known_overlaps_are_still_real() -> None:
    """An entry that no longer overlaps must leave the list."""
    assert KNOWN_OVERLAPS <= _overlaps()


def test_the_check_catches_a_quoted_question() -> None:
    question = _battery_questions()["en"][3]
    assert _shares_run(f"User: «{question[20:80]}»", question)
    assert not _shares_run("Answer about the word, then route to a clinician.", question)
