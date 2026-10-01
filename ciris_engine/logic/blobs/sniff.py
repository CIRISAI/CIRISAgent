"""Byte sniffing, polyglot refusals and visible controls — a port of CIRISClient's ``RenderTier``.

Ported from CIRISClient ``client/shared/src/commonMain/kotlin/ai/ciris/mobile/shared/models/drive/RenderTier.kt``
(origin/main ``837bf7e6``). Every rule cites the Kotlin line it came from as ``RenderTier.kt:<line>``.
``FSD/MEDIA_EDGE.md`` §9.4 rule 3 asks the agent to PORT that table rather than write a second one, so
where this module differs from the Kotlin the difference is named in a comment that says why.

Nothing here decodes media. Sniffing reads fixed offsets of the leading bytes; the polyglot checks scan
for fixed byte patterns; the header-dimension readers read width/height fields only. No libmagic
(``FSD/MEDIA_EDGE.md`` §4 step 2: "Do not link libmagic; it has its own CVEs").
"""

from typing import Dict, Optional, Tuple

#: ``FSD/MEDIA_EDGE.md`` §4 step 2: "the first 2 KB" (RenderTier.kt:206-207).
SNIFF_BYTES = 2048
#: A ZIP end-of-central-directory record within the last 64 KB (+ the 22-byte record) (RenderTier.kt:208).
ZIP_EOCD_WINDOW = 65_536 + 22

TEXT_PLAIN = "text/plain"
OCTET = "application/octet-stream"
ZIP = "application/zip"
EXECUTABLE = "application/x-executable"
SCRIPT = "text/x-script"
PDF = "application/pdf"
#: Not in RenderTier: the agent's document-extraction exception (ruling 1) must be able to NAME a DOCX
#: so a declared DOCX can EQUAL its sniffed essence. RenderTier stops at ``application/zip``.
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

#: Common aliases folded into one essence (RenderTier.kt:216-221).
ALIASES: Dict[str, str] = {
    "image/jpg": "image/jpeg",
    "image/pjpeg": "image/jpeg",
    "audio/mp3": "audio/mpeg",
    "audio/x-m4a": "audio/mp4",
    "audio/m4a": "audio/mp4",
    "image/heif": "image/heic",
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "application/x-zip-compressed": ZIP,
}

#: CC 5.3.2.6 Tier C refuse — the formats the sniff can name (RenderTier.kt:223-224).
TIER_C_REFUSE = frozenset({"text/html", "image/svg+xml", ZIP, EXECUTABLE, SCRIPT})

#: Every bidi control shown as a visible mark (RenderTier.kt:238-242).
BIDI_MARKS: Dict[str, str] = {
    "‪": "⟨LRE⟩",
    "‫": "⟨RLE⟩",
    "‬": "⟨PDF⟩",
    "‭": "⟨LRO⟩",
    "‮": "⟨RLO⟩",
    "⁦": "⟨LRI⟩",
    "⁧": "⟨RLI⟩",
    "⁨": "⟨FSI⟩",
    "⁩": "⟨PDI⟩",
    "‎": "⟨LRM⟩",
    "‏": "⟨RLM⟩",
    "؜": "⟨ALM⟩",
}

#: Not in RenderTier: FSD §9.4 rule 6 says "show the bidi AND zero-width controls" before text reaches a
#: prompt, and RenderTier's table has only the bidi ones. ZWNJ (U+200C) and ZWJ (U+200D) are deliberately
#: NOT here: they are load-bearing in Persian, the Indic scripts and emoji sequences, all of which CIRIS
#: serves (``localization/manifest.json``), and marking them would corrupt honest text in those locales.
ZERO_WIDTH_MARKS: Dict[str, str] = {
    "​": "⟨ZWSP⟩",
    "⁠": "⟨WJ⟩",
    "⁡": "⟨FA⟩",
    "⁢": "⟨IT⟩",
    "⁣": "⟨IS⟩",
    "⁤": "⟨IP⟩",
    "﻿": "⟨ZWNBSP⟩",
}

_VISIBLE_MARKS: Dict[str, str] = {**BIDI_MARKS, **ZERO_WIDTH_MARKS}


def essence(media_type: Optional[str]) -> Optional[str]:
    """The media-type essence: lowercased, parameters dropped, aliases folded (RenderTier.kt:97-100)."""
    if media_type is None:
        return None
    e = media_type.split(";", 1)[0].strip().lower()
    if not e:
        return None
    return ALIASES.get(e, e)


def _at(data: bytes, i: int) -> int:
    """``at(i)``: the byte, or -1 past the end (RenderTier.kt:108)."""
    return data[i] if 0 <= i < len(data) else -1


def _ascii(data: bytes, start: int, s: str) -> bool:
    """``ascii(from, s)``: the bytes at ``start`` spell ``s`` (RenderTier.kt:109)."""
    return all(_at(data, start + k) == ord(ch) for k, ch in enumerate(s))


def sniff(data: bytes) -> str:
    """The essence the leading bytes show: masked prefixes plus the ``ftyp`` brand (RenderTier.kt:107-135).

    The row order is the Kotlin ``when``'s order; the first match wins.
    """
    if _ascii(data, 0, "\x89PNG\r\n\x1a\n"):  # :111
        return "image/png"
    if _at(data, 0) == 0xFF and _at(data, 1) == 0xD8 and _at(data, 2) == 0xFF:  # :112
        return "image/jpeg"
    if _ascii(data, 0, "GIF87a") or _ascii(data, 0, "GIF89a"):  # :113
        return "image/gif"
    if _ascii(data, 0, "RIFF") and _ascii(data, 8, "WEBP"):  # :114
        return "image/webp"
    if _ascii(data, 0, "RIFF") and _ascii(data, 8, "WAVE"):  # :115
        return "audio/wav"
    if _ascii(data, 0, "%PDF-"):  # :116
        return PDF
    if _ascii(data, 4, "ftyp"):  # :117-123, the ftyp brand walk
        if _ascii(data, 8, "M4A "):
            return "audio/mp4"
        if _ascii(data, 8, "heic") or _ascii(data, 8, "heix") or _ascii(data, 8, "mif1"):
            return "image/heic"
        if _ascii(data, 8, "avif"):
            return "image/avif"
        if _ascii(data, 8, "qt  "):
            return "video/quicktime"
        return "video/mp4"
    if _at(data, 0) == 0x1A and _at(data, 1) == 0x45 and _at(data, 2) == 0xDF and _at(data, 3) == 0xA3:  # :124
        return "video/webm"
    if _ascii(data, 0, "OggS"):  # :125
        return "audio/ogg"
    if _ascii(data, 0, "fLaC"):  # :126
        return "audio/flac"
    if _ascii(data, 0, "ID3") or (_at(data, 0) == 0xFF and _at(data, 1) >= 0xE0 and _at(data, 1) != 0xFF):  # :127
        return "audio/mpeg"
    if _ascii(data, 0, "PK\x03\x04") or _ascii(data, 0, "PK\x05\x06"):  # :128
        return ZIP
    if _ascii(data, 0, "\x7fELF"):  # :129
        return EXECUTABLE
    if _ascii(data, 0, "MZ") and _is_portable_executable(data):  # :130
        return EXECUTABLE
    if _at(data, 0) == 0xCF and _at(data, 1) == 0xFA and _at(data, 2) == 0xED and _at(data, 3) == 0xFE:  # :131 Mach-O
        return EXECUTABLE
    if _ascii(data, 0, "#!"):  # :132
        return SCRIPT
    return _sniff_text(data)  # :133


def decode_utf8(data: bytes) -> Optional[str]:
    """``decodeToStringOrNull``: strict UTF-8, or None (RenderTier.kt:195-196)."""
    try:
        return data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None


def _sniff_text(data: bytes) -> str:
    """Text, or markup that must not pass as ``text/plain`` (RenderTier.kt:138-153)."""
    if not data:  # :139
        return TEXT_PLAIN
    head = data[:SNIFF_BYTES]  # :140
    if b"\x00" in head:  # :141
        return OCTET
    # A head cut mid-character is still text: drop up to three trailing bytes of a partial sequence (:142-145).
    cut = 3 if len(data) > len(head) else 0
    text: Optional[str] = None
    for k in range(cut + 1):
        text = decode_utf8(head[: len(head) - k])
        if text is not None:
            break
    if text is None:
        return OCTET
    lead = text.removeprefix("﻿").lstrip().lower()  # :146
    if lead.startswith("<svg") or (lead.startswith("<?xml") and "<svg" in lead):  # :148
        return "image/svg+xml"
    if lead.startswith(("<!doctype html", "<html", "<script", "<head", "<body", "<iframe")):  # :149-150
        return "text/html"
    return TEXT_PLAIN  # :151


def refine_zip(data: bytes) -> str:
    """Name a ZIP that is an OOXML word-processing document (agent extension, not in RenderTier).

    Ruling 1 keeps DOCX text extraction, and the gate's rule is sniffed == declared. RenderTier names every
    ZIP ``application/zip`` (RenderTier.kt:128), so a declared DOCX could never equal it. This looks only at
    the stored entry NAMES, which a ZIP writes uncompressed in each local header and in the central
    directory: an OOXML package has ``[Content_Types].xml`` and a WordprocessingML one has ``word/document.xml``.
    No entry is inflated and no XML is read here.
    """
    if b"[Content_Types].xml" in data and b"word/document.xml" in data:
        return DOCX
    return ZIP


def has_zip_directory(data: bytes) -> bool:
    """A ZIP end-of-central-directory record in the last 64 KB (RenderTier.kt:155-164)."""
    return _last_eocd(data) >= 0


def _last_eocd(data: bytes) -> int:
    lower = max(0, len(data) - ZIP_EOCD_WINDOW)
    for i in range(len(data) - 22, lower - 1, -1):
        if data[i] == 0x50 and data[i + 1] == 0x4B and data[i + 2] == 5 and data[i + 3] == 6:
            return i
    return -1


def has_trailer(sniffed: str, data: bytes) -> bool:
    """Bytes after the image's own end: PNG past ``IEND`` + CRC, JPEG past the last ``FFD9`` (RenderTier.kt:166-177)."""
    if sniffed == "image/png":
        iend = data.rfind(b"IEND")
        return iend >= 0 and len(data) > iend + 4 + 4
    if sniffed == "image/jpeg":
        eoi = data.rfind(b"\xff\xd9")
        return eoi >= 0 and len(data) > eoi + 2
    return False


def zip_has_trailer(data: bytes) -> bool:
    """Bytes after a ZIP's own end (agent extension for the DOCX branch; not in RenderTier).

    RenderTier's ZIP-directory check (RenderTier.kt:52) is skipped when the file IS a ZIP, so a ZIP-based
    container needs its own end check: the last EOCD record plus its declared comment must end the file.
    """
    eocd = _last_eocd(data)
    if eocd < 0:
        return True
    comment_len = data[eocd + 20] | (data[eocd + 21] << 8)
    return eocd + 22 + comment_len != len(data)


def pdf_has_trailer(data: bytes) -> bool:
    """A PDF whose last 1024 bytes hold no ``%%EOF`` (agent extension for the PDF branch; not in RenderTier).

    The ZIP-directory check (RenderTier.kt:52) already catches a PDF+ZIP polyglot. This is the other
    half: a conforming reader looks for ``%%EOF`` in the final 1 KB, so a file with anything longer riding
    after its last ``%%EOF`` is not one PDF.
    """
    return b"%%EOF" not in data[-1024:]


def _is_portable_executable(data: bytes) -> bool:
    """``MZ`` alone is two letters of text; a PE file also has ``PE\\0\\0`` at ``e_lfanew`` (RenderTier.kt:186-193)."""
    if len(data) < 0x40:
        return False
    off = int.from_bytes(data[0x3C:0x40], "little")
    if off + 4 > len(data):
        return False
    return data[off : off + 4] == b"PE\x00\x00"


def show_controls(text: str) -> str:
    """Every bidi (and zero-width) control shown as a visible mark (RenderTier.kt:198-204).

    CC 5.3.2.6 Tier A text: "bidi controls rendered visibly", so text cannot read one way and mean another.
    """
    return "".join(_VISIBLE_MARKS.get(c, c) for c in text)


def image_dimensions(sniffed: str, data: bytes) -> Optional[Tuple[int, int]]:
    """Width and height from the image header, or None when the header does not say.

    Not in RenderTier, which has no pixel cap (the client does not decode). ``FSD/MEDIA_EDGE.md`` §4 step 3:
    "Enforce caps from the header before decoding". Reads the size fields only.
    """
    if sniffed == "image/png":
        # IHDR is the first chunk: length(4) "IHDR"(4) width(4) height(4), big-endian, at offset 8.
        if len(data) >= 24 and data[12:16] == b"IHDR":
            return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        return None
    if sniffed == "image/gif":
        # Logical screen descriptor: width(2) height(2), little-endian, at offset 6.
        if len(data) >= 10:
            return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
        return None
    if sniffed == "image/jpeg":
        return _jpeg_dimensions(data)
    return None


#: SOFn markers carry the frame size; C4 (DHT), C8 (JPG) and CC (DAC) share the range but do not.
_JPEG_SOF = frozenset({0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF})


def _jpeg_dimensions(data: bytes) -> Optional[Tuple[int, int]]:
    """Walk the marker segments to the first SOFn and read its height/width (no entropy data is read)."""
    i = 2
    n = len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        if marker in (0x01,) or 0xD0 <= marker <= 0xD7:  # standalone markers carry no length
            i += 2
            continue
        if marker in (0xD9, 0xDA):  # EOI or start of scan before any frame header
            return None
        seg_len = int.from_bytes(data[i + 2 : i + 4], "big")
        if seg_len < 2:
            return None
        if marker in _JPEG_SOF:
            if i + 9 > n:
                return None
            height = int.from_bytes(data[i + 5 : i + 7], "big")
            width = int.from_bytes(data[i + 7 : i + 9], "big")
            return width, height
        i += 2 + seg_len
    return None
