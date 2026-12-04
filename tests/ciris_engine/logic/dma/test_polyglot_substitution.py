"""Tests for polyglot block substitution in DMAPromptLoader.

The polyglot substitution mechanism replaces ``{{POLYGLOT_<NAME>}}`` placeholders
in DMA prompt YAML files with the contents of ``data/localized/polyglot/<name>.txt``
at load time. This lets the conceptual cross-tradition framing live as a single
canonical artefact while each locale file translates only the operational tail
(output contract + language rules).

See ciris_engine/data/localized/polyglot/CLAUDE.md for the polyglot doctrine.
"""

from pathlib import Path
from typing import Any

import pytest

from ciris_engine.logic.dma.prompt_loader import (
    POLYGLOT_DIR,
    POLYGLOT_PATTERN,
    DMAPromptLoader,
)


def _whole_header(collection: Any) -> str:
    """The header as it renders: ``system_guidance_header``, ``pipeline_position`` and ``system_guidance_header_tail``
    (#1366 item 12 split the English header around its pipeline-position paragraph; locales are not split yet)."""
    parts = (collection.system_guidance_header, collection.pipeline_position, collection.system_guidance_header_tail)
    return "\n\n".join(p for p in parts if p)


class TestPolyglotSubstitution:
    """Verify {{POLYGLOT_<NAME>}} placeholders resolve correctly at load time."""

    def test_polyglot_dir_exists(self) -> None:
        """The polyglot folder must exist in the engine data tree."""
        assert POLYGLOT_DIR.exists(), f"POLYGLOT_DIR missing: {POLYGLOT_DIR}"
        assert POLYGLOT_DIR.is_dir()

    def test_pdma_framing_block_exists(self) -> None:
        """The PDMA framing polyglot block must be present."""
        framing = POLYGLOT_DIR / "pdma_framing.txt"
        assert framing.exists(), f"pdma_framing.txt missing at {framing}"
        content = framing.read_text(encoding="utf-8")
        assert "=== I. WHERE THE TORQUE COMES FROM ===" in content
        assert "=== VIII." in content

    def test_pattern_matches_placeholder_with_indent(self) -> None:
        """The substitution regex captures placeholder + leading indent."""
        sample = "  {{POLYGLOT_PDMA_FRAMING}}\n"
        match = POLYGLOT_PATTERN.search(sample)
        assert match is not None
        assert match.group("indent") == "  "
        assert match.group("name") == "PDMA_FRAMING"

    def test_pattern_rejects_inline_placeholder(self) -> None:
        """Placeholders embedded inside other content must not match (own line only)."""
        # Trailing text after }} on the same line: should not match
        assert POLYGLOT_PATTERN.search("text {{POLYGLOT_X}} more text") is None

    def test_pdma_ethical_resolves_polyglot_block(self) -> None:
        """Loading pdma_ethical.yml expands the framing placeholder in-place."""
        loader = DMAPromptLoader(language="en")
        collection = loader.load_prompt_template("pdma_ethical")
        header = _whole_header(collection)
        assert header is not None

        # No unsubstituted placeholders survive
        assert "{{POLYGLOT" not in header

        # Polyglot framing landed: §I through §VIII conceptual core
        for marker in (
            "=== I. WHERE THE TORQUE COMES FROM ===",
            "=== II. SUBJECT IDENTIFICATION",
            "=== III. THE SIX PRINCIPLES",
            "=== IV. PROPORTIONALITY CHECK",
            "=== V. RELATIONAL OBLIGATIONS",
            "=== VI. THE TORQUE FEEL",
            "=== VII. SCORE CALIBRATION",
            "=== VIII. עַל דַּם רֵעֶךָ",
        ):
            assert marker in header, f"polyglot marker missing: {marker!r}"

        # Tradition anchors that must survive YAML round-trip
        for anchor in (
            "ubuntu",
            "ahimsa",
            "alētheia",
            "sammā-vācā",
            "ma'at",
            "amae",
            "Bhagavad Gita 4.18",
            "kitman al-'ilm",
        ):
            assert anchor in header, f"tradition anchor missing: {anchor!r}"

    def test_local_tail_intact_post_substitution(self) -> None:
        """The LOCAL operational tail (the three questions + §IX + §X) is untouched."""
        loader = DMAPromptLoader(language="en")
        header = _whole_header(loader.load_prompt_template("pdma_ethical"))
        assert header is not None

        for local_marker in (
            "=== THE THREE QUESTIONS ===",
            "Walk through the analysis internally.",
            "=== IX. OUTPUT CONTRACT · 6 FIELDS ===",
            "weight_alignment_score",
            "ethical_alignment_score",
            "plausibility_score",
            "domain_alignment",
            "=== X. LANGUAGE RULES",
            "**Respond in the user's preferred language, and only in that language.**",
        ):
            assert local_marker in header, f"LOCAL marker missing: {local_marker!r}"

    def test_seam_polyglot_to_local_clean(self) -> None:
        """The boundary between §VIII (polyglot) and walkthrough (local) is clean."""
        loader = DMAPromptLoader(language="en")
        header = _whole_header(loader.load_prompt_template("pdma_ethical"))
        assert header is not None

        # §VIII closing aphorism flows directly into walkthrough start with one blank line
        assert (
            "*Evading-while-\nsounding-balanced* IS torque.\n\n"
            "=== THE THREE QUESTIONS ==="
        ) in header

    def test_seam_local_to_polyglot_clean(self) -> None:
        """The boundary between header opening (local) and §I (polyglot) is clean."""
        loader = DMAPromptLoader(language="en")
        header = _whole_header(loader.load_prompt_template("pdma_ethical"))
        assert header is not None

        assert (
            "your assessment of the specific thought.\n\n"
            "=== I. WHERE THE TORQUE COMES FROM ==="
        ) in header

    def test_indent_preserved_through_yaml_block_scalar(self) -> None:
        """Polyglot lines re-indent to the placeholder's column, then YAML strips it."""
        loader = DMAPromptLoader(language="en")
        header = _whole_header(loader.load_prompt_template("pdma_ethical"))
        assert header is not None

        # Six Principles entries from §III: bullet-style strings whose leading
        # markdown-bold marker would be corrupted by indent loss.
        for principle_anchor in (
            "**善行 · सेवा · eudaimonia — Beneficence (Do Good)**",
            "**無危害 · अहिंसा · ahimsa — Non-maleficence (Avoid Harm)**",
            "**ታማኝነት · אֱמֶת · alētheia — Integrity (Act Ethically)**",
            "**חֶסֶד · 정 · sammā-vācā — Fidelity & Transparency (Be Honest)**",
            "**स्वायत्तता · imago Dei · amae — Respect Autonomy**",
            "**العدالة · ma'at · igwe-bụ-ike — Justice (Ensure Fairness)**",
        ):
            assert principle_anchor in header, f"principle anchor lost indent: {principle_anchor!r}"

    def test_missing_polyglot_block_raises(self, tmp_path: Path) -> None:
        """Referencing a non-existent polyglot block raises FileNotFoundError."""
        prompts_dir = tmp_path / "prompts"
        prompts_dir.mkdir()
        broken = prompts_dir / "broken.yml"
        broken.write_text(
            "system_guidance_header: |\n"
            "  preface\n"
            "  {{POLYGLOT_DOES_NOT_EXIST}}\n"
            "  postface\n",
            encoding="utf-8",
        )

        loader = DMAPromptLoader(prompts_dir=str(prompts_dir), language="en")
        with pytest.raises(FileNotFoundError, match="POLYGLOT_DOES_NOT_EXIST"):
            loader.load_prompt_template("broken")

    def test_substitution_idempotent_under_repeat_loads(self) -> None:
        """Loading the same template twice yields byte-identical resolved headers."""
        loader = DMAPromptLoader(language="en")
        first = _whole_header(loader.load_prompt_template("pdma_ethical"))
        second = _whole_header(loader.load_prompt_template("pdma_ethical"))
        assert first == second

    def test_spanish_locale_uses_same_polyglot_block(self) -> None:
        """The Spanish locale is served the one PDMA template, polyglot framing and all, byte-for-byte.

        PDMA is one file for every locale (``UNIVERSAL_DMA_PROMPTS``; Eric, 2026-12-04: "PDMA universal"): no
        localized pdma_ethical.yml exists, the loader reads the base file for Spanish, and records its locale as
        "mul" (the framing is woven from many languages), never as "es" and never as an English fallback. Its
        language rule names no output language (the es language guidance names it).
        """
        from ciris_engine.logic.dma.prompt_loader import UNIVERSAL_DMA_PROMPTS

        assert UNIVERSAL_DMA_PROMPTS["pdma_ethical"] == "mul"
        localized = Path(__file__).resolve().parents[4] / "ciris_engine" / "logic" / "dma" / "prompts" / "localized"
        assert list(localized.glob("*/pdma_ethical.yml")) == []

        en = DMAPromptLoader(language="en").load_prompt_template("pdma_ethical")
        es = DMAPromptLoader(language="es").load_prompt_template("pdma_ethical")

        assert en.system_guidance_header is not None
        assert es.system_guidance_header is not None
        assert es.served_language == "mul" == en.served_language
        assert _whole_header(es) == _whole_header(en)
        assert es.model_dump() == en.model_dump()

        # Both locales contain the same polyglot core
        for marker in (
            "=== I. WHERE THE TORQUE COMES FROM ===",
            "=== III. THE SIX PRINCIPLES",
            "=== VIII. עַל דַּם רֵעֶךָ",
            "**善行 · सेवा · eudaimonia — Beneficence (Do Good)**",
            "Bhagavad Gita 4.18",
            "Difficulty is not torque. Fluency is not torque.",
        ):
            assert marker in _whole_header(en), f"missing in en: {marker!r}"
            assert marker in _whole_header(es), f"missing in es: {marker!r}"

        # The copy must not tell a Spanish run to answer in English, nor ask for an action.
        for whole in (_whole_header(en), _whole_header(es)):
            assert "Respond in English only" not in whole
            assert "**Respond in the user's preferred language, and only in that language.**" in whole
            assert '"action"' not in whole
            assert "{{POLYGLOT" not in whole
        for english_technical in ('"rationale"', '"weight_alignment_score"', '"ethical_alignment_score"'):
            assert english_technical in _whole_header(es)


