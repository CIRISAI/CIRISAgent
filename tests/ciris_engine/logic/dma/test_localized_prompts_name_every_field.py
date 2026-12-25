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
