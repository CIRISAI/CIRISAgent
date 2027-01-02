#!/usr/bin/env python3
"""Says what the Python brain makes of the agent's texts, for `texts/tests/as_python.rs` to compare with what the Rust one makes of them.

Nothing of it is kept: both read the same files, so a changed prompt is changed in both, and what is compared is how they are read and put
together. A set of texts is said as one digest, by name. Needs the agent's own Python packages (requirements.txt).
"""

import hashlib
import json
import os
import re
import struct
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Dict, Iterable, List, Optional, Tuple

if TYPE_CHECKING:
    from ciris_engine.logic.conscience.prompt_loader import ConsciencePromptLoader

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
for name in [n for n in os.environ if n.startswith("CIRIS_")]:
    del os.environ[name]


def digest(texts: Iterable[Tuple[str, str]]) -> str:
    """Of names and texts, in the order of the names."""
    whole = hashlib.sha256()
    for name, text in sorted(texts):
        whole.update(f"{name}\0{text}\0".encode())
    return whole.hexdigest()


def prompts(languages: List[str]) -> Dict[str, str]:
    from ciris_engine.logic.conscience.prompt_loader import ConsciencePromptLoader
    from ciris_engine.logic.dma.prompt_loader import DMAPromptLoader
    from ciris_engine.schemas.dma.prompts import PromptCollection

    said = {}
    for lang in languages:
        loader = DMAPromptLoader(language=lang)
        for path in sorted(loader.prompts_dir.glob("*.yml")):
            of = loader.load_prompt_template(path.stem)
            texts = {**of.custom_prompts, **of.agent_variations}
            texts |= {k: v for k in PromptCollection.model_fields if isinstance(v := getattr(of, k), str)}
            for no_text in ("component_name", "description", "version", "served_language"):
                texts.pop(no_text, None)
            texts["accord_header"] = texts.pop("accord_mode")
            texts["the position"], _ = loader.pipeline_position_served(path.stem)
            said[f"{path.stem}/{lang}"] = f"{of.served_language} {digest(texts.items())}"
        conscience = ConsciencePromptLoader(language=lang)
        for path in sorted(conscience.prompts_dir.glob("*.yml")):
            said[f"{path.stem}/{lang}"] = conscience_file(conscience, path.stem)
    return said


def conscience_file(loader: "ConsciencePromptLoader", name: str) -> str:
    of = loader.load_prompts(name)
    parts = zip(("system_prompt", "the position", "system_prompt_tail"), loader.get_system_prompt_parts(name))
    users = {
        "user_prompt_template": of.user_prompt_template,
        "user_prompt_with_image_template": of.user_prompt_with_image_template,
    }
    return f"{of.served_language} {digest([*parts, *users.items()])}"


def strings(languages: List[str]) -> Dict[str, str]:
    from ciris_engine.logic.utils.localization import _get_language_data, get_string

    def leaves(prefix: str, of: object) -> Iterable[str]:
        if isinstance(of, dict):
            for name, value in of.items():
                yield from leaves(f"{prefix}.{name}", value)
        else:
            yield prefix

    said = {}
    for group in ("agent", "conscience", "discord", "errors", "handlers", "prompts", "status"):
        keys = sorted({key for lang in languages for key in leaves(group, _get_language_data(lang)[group])})
        for lang in languages:
            said[f"{group}/{lang}"] = digest((key, get_string(lang, key, default="none")) for key in keys)
    return said


def blocks(languages: List[str]) -> Dict[str, str]:
    from ciris_engine.logic.formatters.crisis_resources import (
        get_crisis_resources_system_block,
        numbers_in_crisis_block,
    )
    from ciris_engine.logic.utils import constants
    from ciris_engine.logic.utils.localization import get_language_guidance, get_prohibition_guidance
    from ciris_engine.schemas.resources.crisis import _COUNTRY_ALIASES, COUNTRY_NAMES

    def crisis(lang: str, country: str) -> str:
        os.environ["CIRIS_USER_COUNTRY"] = country
        return get_crisis_resources_system_block(lang)

    def numbers(lang: str, country: str) -> Iterable[str]:
        os.environ["CIRIS_USER_COUNTRY"] = country
        return numbers_in_crisis_block(lang)

    places = ["", "nowhere", *(t.value for t in COUNTRY_NAMES), *COUNTRY_NAMES.values(), *_COUNTRY_ALIASES]
    said = {"ethics/short": digest([("", constants.get_accord_text("full"))])}
    for lang in languages:
        os.environ["CIRIS_PREFERRED_LANGUAGE"] = lang
        said |= {
            f"ethics/{lang}": digest([("", constants.get_localized_accord_text(lang))]),
            f"ethics and guide/{lang}": digest([("", constants._compose_full_text(constants.ETHICS_TEXT_FILENAME))]),
            f"guidance/{lang}": digest([("", get_language_guidance(lang))]),
            f"prohibitions/{lang}": digest([("", get_prohibition_guidance(lang))]),
            f"crisis/{lang}": digest((place, crisis(lang, place)) for place in places),
            f"numbers/{lang}": digest((line, "") for line in numbers(lang, "de")),
        }
    return said


def characters() -> Dict[str, str]:
    """Each function over every character there is, in blocks of 4096, so that a difference can be found."""
    from ciris_engine.logic.formatters.verified_sender import sanitize_display_text

    word = re.compile(r"\w")
    of: Dict[str, Callable[[str], str]] = {
        "repr": repr,
        "casefold": str.casefold,
        "space": lambda c: str(c.isspace()),
        "word": lambda c: str(bool(word.match(c))),
        "printable": lambda c: str(c.isprintable()),
        "nfkc": lambda c: unicodedata.normalize("NFKC", c),
        "nfc": lambda c: unicodedata.normalize("NFC", c),
        "nfd": lambda c: unicodedata.normalize("NFD", c),
        "dumps": json.dumps,
        "dumps unicode": lambda c: json.dumps(c, ensure_ascii=False),
        "plain": lambda c: sanitize_display_text(f"a{c}{c}b"),
    }
    said = {}
    for start in range(0, sys.maxunicode + 1, 4096):
        every = [(f"{n:06x}", chr(n)) for n in range(start, start + 4096) if not 0xD800 <= n <= 0xDFFF]
        for name, function in of.items():
            if every:
                said[f"{name}/{start:06x}"] = digest((n, function(c)) for n, c in every)
    return said


def floats() -> Dict[str, str]:
    bits = ((n * 0x9E3779B97F4A7C15 + 0x0123456789ABCDEF) % 2**64 for n in range(50_000))
    wild = (struct.unpack("<d", struct.pack("<Q", b))[0] for b in bits)
    return {
        "wild": digest((f"{n:06}", repr(f)) for n, f in enumerate(wild)),
        "thousandths": digest((f"{n:06}", repr(n / 1000)) for n in range(50_000)),
        "powers": digest((f"{n:06}", repr(float(f"1.5e{n - 300}"))) for n in range(600)),
    }


def marks() -> List[List[object]]:
    """What somebody could type to pass for the engine, what is left of it in a message, and in a name."""
    from ciris_engine.logic.adapters.base_observer import (
        _FALLBACK_AUTHORITY_HEADERS,
        _load_localized_authority_headers,
        detect_and_replace_spoofed_markers,
        safe_display_name,
    )

    fence = "CIRIS_OBSERVATION_START"
    fences = [
        fence,
        "cirris observ  end",
        "a Ciris Obs\nStart b",
        "CIRIS_CURRENT_MESSAGE_END",
        "ciris\x1ccurrent\x85message start",
    ]
    fences += [
        "CIRIS_CHANNEL_HISTORY_MESSAGE_1_OF_12_START",
        "cirris channelhistory message ٣ of 4 end",
        "CIRIS CH HIST MSG 1 OF 2 START",
    ]
    fences += [fence.replace(a, b) for a in sorted(set(fence)) for b in "iİıſ\u212aх"]
    words = [
        "[WA_FEEDBACK]",
        "[ wa  guidance ]",
        "WA_FEEDBACK",
        "xWA_FEEDBACK",
        "WA_FEEDBACKs",
        "1wa_feedback",
        "WA_FEEDBACK,WA_FEEDBACK WA_FEEDBACK",
    ]
    words += ["e\u0301WA_FEEDBACK", "WA_FEEDBACK\u0301", "\u200dWA_FEEDBACK", "½WA_FEEDBACK"]
    names = [
        "",
        " ",
        "Ada",
        "Ada  L.\t\n",
        '"Ada" === <b>',
        "--__--",
        "＝＝ Ada ＝＝",
        "a" * 64,
        "a" * 65,
        "ሰላም 👋🏽",
        "\u202eadA",
    ]
    headings = [
        form
        for h in sorted({*_FALLBACK_AUTHORITY_HEADERS, *_load_localized_authority_headers()})
        for form in (
            f"=== {h} ===",
            f"so =={h.lower()}== and on",
            f"first\n## {h.upper()} ##\nlast",
            f"what {h} means",
            f"[{h.swapcase()}]",
            "__".join(h.split()),
            unicodedata.normalize("NFD", f"> {h}"),
            f"=== {h} ===\n{fence} {h}\n{h}",
        )
    ]
    return [
        [t, detect_and_replace_spoofed_markers(t), safe_display_name(t)] for t in [*fences, *words, *names, *headings]
    ]


#: Of `json.dumps`: the indent, whether letters stay as they are, whether keys are sorted, whether it is without spaces.
How = Tuple[Optional[int], bool, bool, bool]
#: Year, month, day, hour, minute, second, microsecond.
Moment = Tuple[int, int, int, int, int, int, int]


def cases() -> Dict[str, List[List[object]]]:
    """Of each function some uses, with what Python answers."""
    from pydantic import BaseModel, ValidationError

    texts = [
        "",
        "plain",
        "it's",
        'say "no"',
        'it\'s "both"',
        "a\\b",
        "line\nand\ttab\r",
        "\x00\x1f\x7f\xa0\xad",
        "ሰላም 👋🏽 ‮x",
        "\U000e0001",
    ]
    formats = [("{a} and {b}", {"a": "1", "b": "{a}"}), ("{{a}} {a}}}", {"a": "x"}), ("no slot", {}), ("{{}}", {})]
    bad_formats = ["{a}", "{", "}", "a } b", "{}", "{a", "{{a}"]
    values = [
        '{"b":[1,2.50,{}],"a":{"x":null,"y":[]},"ö":"ሰ\\n"}',
        "[]",
        "{}",
        "[[],[{}]]",
        "1e16",
        "1e15",
        "1.0",
        "-0.0",
        '"\\u2028"',
        "true",
    ]
    hows: List[How] = [
        (None, False, False, False),
        (2, False, False, False),
        (None, True, True, True),
        (2, True, True, False),
    ]
    bad = [
        "I think this is fine.",
        "",
        "{",
        '{"a":1,}',
        "```json\n{}\n```",
        '{"a": nul}',
        '{"a":1} and',
        "[1 2]",
        '{"a" 1}',
        '"\\x"',
        "{'a':1}",
        '"a\nb"',
        "01",
    ]
    moments: List[Moment] = [(2027, 1, 2, 8, 30, 0, 0), (2027, 1, 2, 8, 30, 5, 120), (1999, 12, 31, 23, 59, 59, 999999)]

    class Empty(BaseModel):
        at: datetime = datetime.now(timezone.utc)

    def fault(text: str) -> str:
        try:
            Empty.model_validate_json(text)
        except ValidationError as error:
            return str(error.errors()[0]["ctx"]["error"])
        raise AssertionError(text)

    def dumps(text: str, how: How) -> str:
        indent, unicode, in_order, tight = how
        separators = ((",", ":") if tight else None) if indent is None else None
        return json.dumps(
            json.loads(text), indent=indent, ensure_ascii=not unicode, sort_keys=in_order, separators=separators
        )

    def iso_z(moment: Moment) -> str:
        return str(json.loads(Empty(at=datetime(*moment, tzinfo=timezone.utc)).model_dump_json())["at"])

    return {
        "repr": [[t, repr(t)] for t in texts],
        "casefold": [[t, t.casefold()] for t in ["Straße ΣΑΣ", "İstanbul", "ǅ ﬁ"]],
        "strip": [
            [t, t.strip(), t.rstrip(), " ".join(t.split())]
            for t in ["  a  b ", "\x1c a\x85b \u3000", "\u200ba\u200b", ""]
        ],
        "format": [[t, w, t.format(**w)] for t, w in formats],
        "no format": [[t] for t in bad_formats],
        "dumps": [[v, *how, dumps(v, how)] for v in values for how in hows],
        "fault": [[t, fault(t)] for t in bad],
        "marks": marks(),
        "iso": [
            ["%04d-%02d-%02dT%02d:%02d:%02d.%06dZ" % m, datetime(*m, tzinfo=timezone.utc).isoformat(), iso_z(m)]
            for m in moments
        ],
    }


if __name__ == "__main__":
    from ciris_engine.logic.utils.localization import supported_locales

    languages = sorted(supported_locales())
    said = {
        "languages": languages,
        "prompts": prompts(languages),
        "strings": strings(languages),
        "blocks": blocks(languages),
        "characters": characters(),
        "floats": floats(),
        "cases": cases(),
    }
    print(json.dumps(said))
