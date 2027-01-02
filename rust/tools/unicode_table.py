#!/usr/bin/env python3
"""Writes texts/src/unicode.rs: what this Python's Unicode says of each character, as far as the brain asks.

Rust's own tables are of a newer Unicode than Python 3.12's (15.0). What is a letter, and what may be seen, has to be the same in both brains:
a prompt shows `repr()` of a text, and a sender's name is cut down by the category of its characters. The table is of Unicode 15.0, Python 3.12.
"""

import sys
import unicodedata
from itertools import groupby
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "texts" / "src" / "unicode.rs"
EVERY = [n for n in range(sys.maxunicode + 1) if not 0xD800 <= n <= 0xDFFF]


def kind(n: int) -> str:
    """The first letter of the category; `Z` is a space alone, `S` is punctuation too, `C` is everything nobody sees."""
    category = unicodedata.category(chr(n))
    return {"P": "S"}.get(category[0], category[0]) if category not in ("Zl", "Zp") else "C"


def table() -> str:
    runs = [(next(run)[1], of) for of, run in groupby(((kind(n), n) for n in EVERY), key=lambda pair: pair[0])]
    folded = [(n, chr(n).casefold()) for n in EVERY if chr(n).casefold() != chr(n).lower()]
    kinds = "".join(f"(0x{at:x},b'{of}')," for at, of in runs)
    folds = "".join("('\\u{%x}',\"%s\")," % (n, "".join("\\u{%x}" % ord(c) for c in text)) for n, text in folded)
    return (
        f"//! Unicode {unicodedata.unidata_version}, written by `tools/unicode_table.py`.\n\n"
        "/// Where each run of characters of one kind begins.\n"
        f"#[rustfmt::skip]\npub(crate) static KINDS: &[(u32, u8)] = &[{kinds}];\n\n"
        "/// Where `casefold` is not `lower`.\n"
        f"#[rustfmt::skip]\npub(crate) static FOLDED: &[(char, &str)] = &[{folds}];\n"
    )


if __name__ == "__main__":
    if unicodedata.unidata_version != "15.0.0":
        sys.exit(
            f"this Python has Unicode {unicodedata.unidata_version}, the table is of 15.0.0: run it with Python 3.12"
        )
    new = table()
    if "--check" in sys.argv:
        sys.exit(0 if OUT.read_text(encoding="utf-8") == new else f"{OUT} is not what this Python says")
    OUT.write_text(new, encoding="utf-8")
