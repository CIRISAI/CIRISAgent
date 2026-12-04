"""Put each locale's shipped Meta-Goal M-1 sentence into its task-complete review prompt.

The review (tkaspdma) quotes M-1 from the ethics text the agent works under. A translation run renders the quoted
sentence afresh; this replaces that rendering with the line the locale's constitution_ethics_1.3_<lang>.txt ships,
so the reviewer reads the same words the agent does. Run it after the i18n lane has translated ``tkaspdma.yml``:

    python3 tools/dev/splice_m1_quote.py          # rewrite
    python3 tools/dev/splice_m1_quote.py --check  # exit 1 if a translated copy does not quote its shipped line
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Optional

import yaml

REPO = Path(__file__).resolve().parents[2]
ETHICS = REPO / "ciris_engine/data/localized"
PROMPTS = REPO / "ciris_engine/logic/dma/prompts"

#: An opening quotation mark and its closing mark, as the locales write them.
_QUOTES = {'"': '"', "\u201c": "\u201d", "\u201e": "\u201c", "\u00ab": "\u00bb", "\u300c": "\u300d", "\u300e": "\u300f"}


def shipped_m1(lang: str) -> Optional[str]:
    """The line under the first M-1 heading of the locale's ethics text, or None when the file has none."""
    path = ETHICS / f"constitution_ethics_1.3_{lang}.txt"
    if not path.exists():
        return None
    lines = path.read_text(encoding="utf-8").split("\n")
    for number, line in enumerate(lines[:-1]):
        if line.startswith("**") and "M-1" in line:
            return lines[number + 1].strip() or None
    return None


def field_span(text: str) -> Optional[re.Match[str]]:
    """The ``m1_statement`` entry of a prompt file, whatever scalar style it is written in."""
    return re.search(r"^m1_statement:.*\n(?:(?:[ \t]+.*)?\n)*", text, re.M)


def quoted_span(body: str) -> Optional[tuple[int, int]]:
    """Where the quoted sentence sits in the field's body: from the first opening mark to the last closing mark."""
    starts = [(body.find(o), o) for o in _QUOTES if body.find(o) >= 0]
    if not starts:
        return None
    start, opener = min(starts)
    end = body.rfind(_QUOTES[opener])
    if end <= start:
        end = max(body.rfind(c) for c in _QUOTES.values())
    return (start + len(opener), end) if end > start else None


def main() -> int:
    check = "--check" in sys.argv[1:]
    english = shipped_m1("en")
    bad = []
    for path in sorted(PROMPTS.glob("localized/*/tkaspdma.yml")):
        lang = path.parent.name
        text = path.read_text(encoding="utf-8")
        field = field_span(text)
        line = shipped_m1(lang)
        if field is None or line is None or english is None:
            bad.append(f"{lang}: no m1_statement or no shipped line")
            continue
        body = str(yaml.safe_load(field.group(0))["m1_statement"])
        if body.startswith("The agent works under an ethics text.") and english in body:
            continue  # still the English seed: the lane has not run for this locale
        if line in body:
            continue
        span = quoted_span(body)
        if span is None or check:
            bad.append(f"{lang}: does not quote its shipped line")
            continue
        new_body = body[: span[0]] + line + body[span[1] :]
        entry = "m1_statement: " + json.dumps(new_body, ensure_ascii=False) + "\n\n"
        path.write_text(text[: field.start()] + entry + text[field.end() :], encoding="utf-8")
        print(f"{lang}: spliced")
    for item in bad:
        print(item, file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
