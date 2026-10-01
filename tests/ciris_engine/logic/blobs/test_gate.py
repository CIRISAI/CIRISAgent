"""The blob gate against CIRISClient FSD/MEDIA_EDGE.md §9.6 (items 1-9, 14) and the two owner rulings.

Each refusal that matters has a NEGATIVE twin (``TestNegativeChecks``): the same input with that one check
disabled is admitted, which proves the refusal comes from that check and not from somewhere else.
"""

import re
import subprocess
import sys
from pathlib import Path
from typing import Optional
from unittest.mock import patch

import pytest

from ciris_engine.logic.blobs import BlobPurpose, BlobTier, MediaPolicy, PolicySource, ReasonId, TierACap, admit_blob
from ciris_engine.logic.blobs import gate as gate_module
from ciris_engine.logic.blobs import sniff
from ciris_engine.logic.blobs.policy import RECOMMENDED_POLICY
from tests.fixtures import blob_bytes as bb

DOCX = sniff.DOCX


def chat(data: bytes, declared: Optional[str], purpose: BlobPurpose = BlobPurpose.MODEL_VISION, **kw):
    """A chat attachment: no node digest, said explicitly."""
    return admit_blob(
        data,
        purpose=purpose,
        declared_media_type=declared,
        declared_size=kw.pop("declared_size", None),
        expected_sha256=None,
        require_digest=False,
        policy=kw.pop("policy", RECOMMENDED_POLICY),
    )


def node(data: bytes, declared: Optional[str], purpose: BlobPurpose = BlobPurpose.TOOL_INPUT, **kw):
    """A drive blob: size and plaintext content_digest from the node."""
    return admit_blob(
        data,
        purpose=purpose,
        declared_media_type=declared,
        declared_size=kw.pop("declared_size", len(data)),
        # Not kw.pop(key, default): the default would be hashed eagerly, even in the never-hashes test.
        expected_sha256=kw.pop("expected_sha256") if "expected_sha256" in kw else bb.sha256_hex(data),
        policy=kw.pop("policy", RECOMMENDED_POLICY),
    )


# --- §9.6 item 1: digest mismatch is discarded ------------------------------------------------------------


class TestDigest:
    def test_digest_mismatch_is_refused(self):
        data = bb.png()
        v = node(data, "image/png", BlobPurpose.MODEL_VISION, expected_sha256=bb.sha256_hex(b"other bytes"))
        assert not v.admitted
        assert v.reason_id == ReasonId.DIGEST_MISMATCH.value
        assert v.text is None and not v.digest_verified

    def test_digest_match_is_verified(self):
        v = node(bb.png(), "image/png", BlobPurpose.MODEL_VISION)
        assert v.admitted and v.digest_verified

    def test_prefixed_digest_accepted(self):
        data = bb.png()
        v = node(data, "image/png", BlobPurpose.MODEL_VISION, expected_sha256="sha256:" + bb.sha256_hex(data).upper())
        assert v.admitted and v.digest_verified

    def test_at_rest_hash_is_not_the_plaintext_digest(self):
        # at_rest_sha256 is over the SEALED bytes; verifying plaintext against it must fail (§9.1).
        data = bb.png()
        sealed = b"\x00sealed\x00" + data
        v = node(data, "image/png", BlobPurpose.MODEL_VISION, expected_sha256=bb.sha256_hex(sealed))
        assert v.reason_id == ReasonId.DIGEST_MISMATCH.value

    def test_given_digest_checked_even_when_not_required(self):
        data = bb.png()
        v = admit_blob(
            data,
            purpose=BlobPurpose.MODEL_VISION,
            declared_media_type="image/png",
            declared_size=None,
            expected_sha256=bb.sha256_hex(b"x"),
            require_digest=False,
        )
        assert v.reason_id == ReasonId.DIGEST_MISMATCH.value

    def test_digest_mismatch_never_reaches_the_parser(self):
        from ciris_engine.logic.adapters.document_parser import DocumentParser

        parser = DocumentParser()
        data = bb.pdf()
        with patch.object(parser, "_extract_pdf_text") as pdf_parse:
            result = parser.extract_text(
                data,
                declared_media_type="application/pdf",
                declared_size=len(data),
                expected_sha256=bb.sha256_hex(b"tampered"),
                require_digest=True,
            )
        pdf_parse.assert_not_called()
        assert result.text is None and result.verdict.reason_id == ReasonId.DIGEST_MISMATCH.value


# --- §9.6 item 2: no content_digest => not consumed, and said so ------------------------------------------


class TestUnverifiable:
    @pytest.mark.parametrize("purpose", [p for p in BlobPurpose if p is not BlobPurpose.DESCRIBE_ONLY])
    def test_missing_digest_is_not_consumed(self, purpose):
        data = b"plain words"
        v = admit_blob(
            data,
            purpose=purpose,
            declared_media_type="text/plain",
            declared_size=len(data),
            expected_sha256=None,
        )
        assert not v.admitted
        assert v.reason_id == ReasonId.UNVERIFIABLE.value
        assert "could not be verified" in v.detail

    def test_require_digest_defaults_to_true(self):
        v = admit_blob(
            b"x",
            purpose=BlobPurpose.MODEL_TEXT,
            declared_media_type="text/plain",
            declared_size=1,
            expected_sha256=None,
        )
        assert v.reason_id == ReasonId.UNVERIFIABLE.value

    def test_malformed_digest_is_unverifiable(self):
        v = node(b"x", "text/plain", expected_sha256="md5:abc")
        assert v.reason_id == ReasonId.UNVERIFIABLE.value

    def test_node_blob_without_size_is_unverifiable(self):
        data = b"x"
        v = admit_blob(
            data,
            purpose=BlobPurpose.MODEL_TEXT,
            declared_media_type="text/plain",
            declared_size=None,
            expected_sha256=bb.sha256_hex(data),
        )
        assert v.reason_id == ReasonId.UNVERIFIABLE.value


# --- §9.6 item 3: size mismatch refused before hashing ----------------------------------------------------


class TestSizeBeforeHash:
    def test_size_mismatch_refused(self):
        data = bb.png()
        v = node(data, "image/png", declared_size=len(data) + 1)
        assert v.reason_id == ReasonId.SIZE_MISMATCH.value

    def test_size_mismatch_never_hashes(self):
        data = bb.png()
        with patch.object(gate_module.hashlib, "sha256", side_effect=AssertionError("hashed")) as sha:
            v = node(data, "image/png", declared_size=len(data) - 1, expected_sha256="0" * 64)
        sha.assert_not_called()
        assert v.reason_id == ReasonId.SIZE_MISMATCH.value

    def test_size_checked_before_digest(self):
        # Both wrong: the size refusal wins (order: size -> digest).
        v = node(bb.png(), "image/png", declared_size=1, expected_sha256="0" * 64)
        assert v.reason_id == ReasonId.SIZE_MISMATCH.value


# --- §9.6 item 4: sniffed != declared is a refusal, not a relabel -----------------------------------------


class TestTypeMatch:
    def test_jpeg_declared_png_is_refused(self):
        v = chat(bb.jpeg(), "image/png")
        assert not v.admitted
        assert v.reason_id == ReasonId.TYPE_MISMATCH.value
        assert v.declared_media_type == "image/png" and v.sniffed_media_type == "image/jpeg"

    def test_undeclared_type_never_admitted(self):
        v = chat(bb.png(), None)
        assert v.reason_id == ReasonId.TYPE_MISMATCH.value

    def test_octet_stream_claim_never_equals(self):
        assert chat(bb.png(), "application/octet-stream").reason_id == ReasonId.TYPE_MISMATCH.value

    def test_aliases_and_parameters_fold(self):
        assert chat(bb.jpeg(), "Image/JPG").admitted
        assert chat(b"hi", "text/plain; charset=utf-8", BlobPurpose.MODEL_TEXT).admitted

    def test_html_labelled_text_is_refused(self):
        v = chat(bb.html(), "text/plain", BlobPurpose.MODEL_TEXT)
        assert v.reason_id == ReasonId.TYPE_MISMATCH.value and v.sniffed_media_type == "text/html"


# --- §9.6 item 5: polyglots ------------------------------------------------------------------------------


class TestPolyglot:
    def test_png_with_bytes_after_iend(self):
        v = chat(bb.png(trailing=b"hidden payload"), "image/png")
        assert v.reason_id == ReasonId.POLYGLOT.value

    def test_jpeg_with_zip_eocd_in_last_64k(self):
        v = chat(bb.jpeg()[:-2] + bb.zip_eocd_trailer() + b"\xff\xd9", "image/jpeg")
        assert v.reason_id == ReasonId.POLYGLOT.value

    def test_jpeg_with_bytes_after_ffd9(self):
        assert chat(bb.jpeg(trailing=b"tail"), "image/jpeg").reason_id == ReasonId.POLYGLOT.value

    def test_zip_eocd_outside_window_is_not_seen(self):
        # RenderTier.kt:155-164 looks only at the last 64 KB (+22).
        assert not sniff.has_zip_directory(bb.zip_eocd_trailer() + b"\x00" * (70_000))

    def test_pdf_with_appended_zip(self):
        v = node(bb.pdf() + bb.plain_zip(), "application/pdf", BlobPurpose.DOCUMENT_TEXT_EXTRACTION)
        assert v.reason_id == ReasonId.POLYGLOT.value

    def test_docx_with_trailing_bytes(self):
        v = node(bb.docx() + b"trailing", DOCX, BlobPurpose.DOCUMENT_TEXT_EXTRACTION)
        assert v.reason_id == ReasonId.POLYGLOT.value

    def test_pdf_with_long_tail_after_eof(self):
        v = node(bb.pdf() + b"A" * 2000, "application/pdf", BlobPurpose.DOCUMENT_TEXT_EXTRACTION)
        assert v.reason_id == ReasonId.POLYGLOT.value


# --- §9.6 item 6: PDF, DOCX, HTML, ZIP described from the row, never parsed --------------------------------

TIER_C_SAMPLES = [
    ("application/pdf", bb.pdf),
    (DOCX, bb.docx),
    ("text/html", bb.html),
    ("application/zip", bb.plain_zip),
]


class TestTierCNeverParsed:
    @pytest.mark.parametrize("declared,make", TIER_C_SAMPLES)
    @pytest.mark.parametrize("purpose", [BlobPurpose.MODEL_VISION, BlobPurpose.MODEL_TEXT, BlobPurpose.TOOL_INPUT])
    def test_tier_c_refused_for_every_consuming_purpose(self, declared, make, purpose):
        v = node(make(), declared, purpose)
        assert not v.admitted
        assert v.reason_id == ReasonId.TIER_C.value
        assert v.tier in (BlobTier.C_DOWNLOAD, BlobTier.C_REFUSE)
        assert v.text is None

    @pytest.mark.parametrize("declared,make", TIER_C_SAMPLES)
    def test_describe_only_never_reads_bytes(self, declared, make):
        with patch.object(gate_module._s, "sniff", side_effect=AssertionError("sniffed")):
            v = node(make(), declared, BlobPurpose.DESCRIBE_ONLY)
        assert not v.admitted and v.reason_id == ReasonId.DESCRIBE_ONLY.value and v.sniffed_media_type is None

    def test_tier_c_path_imports_no_parser(self):
        code = (
            "import sys\n"
            "from ciris_engine.logic.blobs import admit_blob, BlobPurpose\n"
            "from tests.fixtures import blob_bytes as bb\n"
            "for p in (BlobPurpose.TOOL_INPUT, BlobPurpose.MODEL_TEXT, BlobPurpose.DESCRIBE_ONLY):\n"
            "    for t, d in (('application/pdf', bb.pdf()), ('" + DOCX + "', bb.docx())):\n"
            "        v = admit_blob(d, purpose=p, declared_media_type=t, declared_size=len(d),"
            " expected_sha256=bb.sha256_hex(d))\n"
            "        assert not v.admitted, v\n"
            "bad = [m for m in ('pypdf', 'docx2txt', 'ciris_engine.logic.adapters.document_parser') if m in sys.modules]\n"
            "print('LOADED', bad)\n"
        )
        repo = Path(__file__).resolve().parents[4]
        out = subprocess.run([sys.executable, "-c", code], cwd=repo, capture_output=True, text=True, timeout=120)
        assert out.returncode == 0, out.stderr[-2000:]
        assert "LOADED []" in out.stdout


# --- §9.6 item 7: raw HEIC and WebM are Tier C -------------------------------------------------------------


class TestRawTierB:
    @pytest.mark.parametrize("declared,make", [("image/heic", bb.heic), ("video/webm", bb.webm)])
    @pytest.mark.parametrize("purpose", [BlobPurpose.MODEL_VISION, BlobPurpose.TOOL_INPUT])
    def test_raw_tier_b_is_tier_c(self, declared, make, purpose):
        v = node(make(), declared, purpose)
        assert not v.admitted
        assert v.tier is BlobTier.C_DOWNLOAD
        assert v.reason_id == ReasonId.TIER_C.value

    def test_heif_alias_is_heic(self):
        assert node(bb.heic(), "image/heif").sniffed_media_type == "image/heic"


# --- §9.6 item 8: text ------------------------------------------------------------------------------------


class TestText:
    def test_invalid_utf8_refused(self):
        v = node(b"caf\xe9 au lait", "text/plain", BlobPurpose.MODEL_TEXT)
        assert v.reason_id == ReasonId.INVALID_UTF8.value and v.text is None

    def test_invalid_utf8_after_sniff_window_refused(self):
        data = b"a" * 4096 + b"\xff\xfe"
        v = node(data, "text/plain", BlobPurpose.MODEL_TEXT)
        assert v.reason_id == ReasonId.INVALID_UTF8.value

    def test_rlo_made_visible(self):
        data = "invoice_‮gnp.exe".encode()
        v = node(data, "text/plain", BlobPurpose.MODEL_TEXT)
        assert v.admitted
        assert "‮" not in v.text and "⟨RLO⟩" in v.text

    def test_zero_width_space_made_visible_zwnj_kept(self):
        v = node("a​b‌c".encode(), "text/plain", BlobPurpose.MODEL_TEXT)
        assert v.text == "a⟨ZWSP⟩b‌c"

    def test_bom_dropped(self):
        assert node("﻿hello".encode(), "text/plain", BlobPurpose.MODEL_TEXT).text == "hello"

    def test_tool_input_text_also_visible(self):
        v = node("x⁦y".encode(), "text/plain", BlobPurpose.TOOL_INPUT)
        assert v.admitted and v.text == "x⟨LRI⟩y"


# --- §9.6 item 9: over-cap refused before decode -----------------------------------------------------------


class TestCaps:
    def test_text_over_one_mib(self):
        data = b"a" * (1_048_576 + 1)
        assert node(data, "text/plain", BlobPurpose.MODEL_TEXT).reason_id == ReasonId.OVER_CAP.value

    def test_png_over_pixel_cap_from_header(self):
        v = node(bb.png(width=10_000, height=10_000), "image/png", BlobPurpose.MODEL_VISION)
        assert v.reason_id == ReasonId.OVER_CAP.value and "pixels" in v.detail

    def test_jpeg_over_pixel_cap_from_sof(self):
        assert node(bb.jpeg(8000, 8000), "image/jpeg", BlobPurpose.MODEL_VISION).reason_id == ReasonId.OVER_CAP.value

    def test_gif_over_pixel_cap(self):
        assert node(bb.gif(1000, 1000), "image/gif", BlobPurpose.MODEL_VISION).reason_id == ReasonId.OVER_CAP.value

    def test_byte_cap_from_policy(self):
        tight = RECOMMENDED_POLICY.narrowed_by(
            MediaPolicy(tier_a={"image/png": TierACap(max_bytes=10)}, source=PolicySource.NODE)
        )
        v = node(bb.png(), "image/png", BlobPurpose.MODEL_VISION, policy=tight)
        assert v.reason_id == ReasonId.OVER_CAP.value and v.policy_source is PolicySource.NODE

    def test_jpeg_without_frame_header_is_malformed(self):
        data = b"\xff\xd8\xff\xe0\x00\x04ab\xff\xd9"
        assert node(data, "image/jpeg", BlobPurpose.MODEL_VISION).reason_id == ReasonId.MALFORMED_HEADER.value

    def test_extraction_cap(self):
        data = bb.pdf().replace(b"%PDF-1.4\n", b"%PDF-1.4\n%" + b"x" * 1_048_576 + b"\n", 1)
        v = node(data, "application/pdf", BlobPurpose.DOCUMENT_TEXT_EXTRACTION)
        assert v.reason_id == ReasonId.OVER_CAP.value


# --- §9.6 item 14: no unregistered dimension emitted -------------------------------------------------------


class TestNoUnregisteredDimensions:
    DIMENSION = re.compile(r"\b(custody|image|audio|video):[A-Za-z0-9{*_]")

    def test_package_source_emits_no_unregistered_dimension(self):
        pkg = Path(gate_module.__file__).parent
        for path in pkg.glob("*.py"):
            assert not self.DIMENSION.search(path.read_text(encoding="utf-8")), path

    @pytest.mark.parametrize("make,declared", [(bb.png, "image/png"), (bb.mp3, "audio/mpeg"), (bb.mp4, "video/mp4")])
    def test_verdicts_carry_no_dimension(self, make, declared):
        for purpose in BlobPurpose:
            dumped = node(make(), declared, purpose).model_dump_json()
            assert not self.DIMENSION.search(dumped), dumped


# --- RULING 1: the PDF/DOCX extraction exception ----------------------------------------------------------


class TestRulingDocumentExtraction:
    def test_pdf_admitted_only_after_sniff(self):
        v = node(bb.pdf(), "application/pdf", BlobPurpose.DOCUMENT_TEXT_EXTRACTION)
        assert v.admitted and v.reason_id == ReasonId.ADMITTED_DOCUMENT_EXCEPTION.value
        assert v.sniffed_media_type == "application/pdf" and v.tier is BlobTier.C_DOWNLOAD

    def test_docx_admitted_as_ooxml_container(self):
        v = node(bb.docx(), DOCX, BlobPurpose.DOCUMENT_TEXT_EXTRACTION)
        assert v.admitted and v.sniffed_media_type == DOCX and v.tier is BlobTier.C_REFUSE

    def test_fake_pdf_that_is_a_zip_refused(self):
        v = node(bb.plain_zip(), "application/pdf", BlobPurpose.DOCUMENT_TEXT_EXTRACTION)
        assert v.reason_id == ReasonId.TYPE_MISMATCH.value and v.sniffed_media_type == "application/zip"

    def test_plain_zip_labelled_docx_refused(self):
        v = node(bb.plain_zip(), DOCX, BlobPurpose.DOCUMENT_TEXT_EXTRACTION)
        assert v.reason_id == ReasonId.TYPE_MISMATCH.value

    def test_docx_labelled_pdf_refused(self):
        assert node(bb.docx(), "application/pdf", BlobPurpose.DOCUMENT_TEXT_EXTRACTION).reason_id == (
            ReasonId.TYPE_MISMATCH.value
        )

    @pytest.mark.parametrize("declared,make", [("text/html", bb.html), ("application/zip", bb.plain_zip)])
    def test_other_tier_c_not_extracted(self, declared, make):
        v = node(make(), declared, BlobPurpose.DOCUMENT_TEXT_EXTRACTION)
        assert v.reason_id == ReasonId.TIER_C.value

    def test_parser_chosen_by_sniff_not_extension(self):
        from ciris_engine.logic.adapters.document_parser import DocumentParser

        parser = DocumentParser()
        data = bb.docx("from the sniff")
        with patch.object(parser, "_extract_pdf_text") as pdf_parse:
            result = parser.extract_text(
                data,
                declared_media_type=DOCX,
                declared_size=len(data),
                expected_sha256=bb.sha256_hex(data),
                require_digest=True,
                filename="looks_like.pdf",
            )
        pdf_parse.assert_not_called()
        assert result.verdict.admitted and "from the sniff" in (result.text or "")

    def test_pdf_extracts_real_text(self):
        from ciris_engine.logic.adapters.document_parser import DocumentParser

        data = bb.pdf("gate says yes")
        result = DocumentParser().extract_text(
            data,
            declared_media_type="application/pdf",
            declared_size=len(data),
            expected_sha256=bb.sha256_hex(data),
            require_digest=True,
        )
        assert "gate says yes" in (result.text or "")


# --- RULING 2: Tier A images to vision models ---------------------------------------------------------------


class TestRulingVision:
    @pytest.mark.parametrize(
        "make,declared",
        [(bb.png, "image/png"), (bb.jpeg, "image/jpeg"), (bb.gif, "image/gif"), (bb.webp, "image/webp")],
    )
    def test_tier_a_image_admitted(self, make, declared):
        v = chat(make(), declared)
        assert v.admitted and v.tier is BlobTier.A_INLINE and v.reason_id == ReasonId.ADMITTED.value

    def test_same_png_with_trailing_zip_refused(self):
        assert chat(bb.png(), "image/png").admitted
        v = chat(bb.png(trailing=bb.plain_zip()), "image/png")
        assert v.reason_id == ReasonId.POLYGLOT.value

    @pytest.mark.parametrize(
        "make,declared", [(bb.mp3, "audio/mpeg"), (bb.mp4, "video/mp4"), (lambda: b"t", "text/plain")]
    )
    def test_non_images_never_go_to_a_vision_model(self, make, declared):
        v = node(make(), declared, BlobPurpose.MODEL_VISION)
        assert v.reason_id == ReasonId.PURPOSE_MISMATCH.value

    def test_svg_never_goes_to_a_model(self):
        v = chat(b"<svg xmlns='http://www.w3.org/2000/svg'/>", "image/svg+xml")
        assert v.tier is BlobTier.C_REFUSE and not v.admitted

    def test_video_mp4_tool_input_profile_unverified(self):
        assert node(bb.mp4(), "video/mp4").reason_id == ReasonId.PROFILE_UNVERIFIED.value

    def test_narrowed_out_format_not_admitted(self):
        no_gif = RECOMMENDED_POLICY.narrowed_by(
            MediaPolicy(tier_a={"image/png": TierACap(max_bytes=10**9)}, source=PolicySource.NODE)
        )
        v = chat(bb.gif(), "image/gif", policy=no_gif)
        assert v.tier is BlobTier.C_DOWNLOAD and not v.admitted


# --- Negative checks: disable one check, and the same input is admitted ------------------------------------


class TestNegativeChecks:
    def test_trailer_check_is_load_bearing(self):
        data = bb.png(trailing=b"hidden payload")
        assert not chat(data, "image/png").admitted
        with patch.object(gate_module._s, "has_trailer", return_value=False):
            assert chat(data, "image/png").admitted

    def test_zip_directory_check_is_load_bearing(self):
        data = bb.jpeg()[:-2] + bb.zip_eocd_trailer() + b"\xff\xd9"
        assert not chat(data, "image/jpeg").admitted
        with patch.object(gate_module._s, "has_zip_directory", return_value=False):
            assert chat(data, "image/jpeg").admitted

    def test_sniff_is_load_bearing(self):
        # Make the sniff echo the label, i.e. "trust the declared type": the JPEG-as-PNG then passes.
        with (
            patch.object(gate_module._s, "sniff", return_value="image/png"),
            patch.object(gate_module._s, "image_dimensions", return_value=(2, 2)),
        ):
            assert chat(bb.jpeg(), "image/png").admitted
        assert not chat(bb.jpeg(), "image/png").admitted

    def test_docx_trailer_check_is_load_bearing(self):
        data = bb.docx() + b"trailing"
        assert not node(data, DOCX, BlobPurpose.DOCUMENT_TEXT_EXTRACTION).admitted
        with patch.object(gate_module._s, "zip_has_trailer", return_value=False):
            assert node(data, DOCX, BlobPurpose.DOCUMENT_TEXT_EXTRACTION).admitted

    def test_control_marks_are_load_bearing(self):
        data = "a‮b".encode()
        with patch.object(gate_module._s, "show_controls", side_effect=lambda t: t):
            assert "‮" in (node(data, "text/plain", BlobPurpose.MODEL_TEXT).text or "")
        assert "‮" not in (node(data, "text/plain", BlobPurpose.MODEL_TEXT).text or "")

    def test_pixel_cap_is_load_bearing(self):
        data = bb.png(width=10_000, height=10_000)
        with patch.object(gate_module._s, "image_dimensions", return_value=(1, 1)):
            assert node(data, "image/png", BlobPurpose.MODEL_VISION).admitted

    def test_digest_is_load_bearing(self):
        data = bb.png()
        assert not node(data, "image/png", expected_sha256="0" * 64).admitted
        assert node(data, "image/png", expected_sha256=bb.sha256_hex(data)).admitted
