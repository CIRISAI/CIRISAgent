"""Corpus-backed crisis resources (CIRISAgent#971).

Three jobs:

1. GOLDEN — the en crisis blocks are byte-frozen. The safety battery scores
   resource naming (#969) and the DSDMA prompt is hot; the corpus refactor must
   be invisible at en. The constants below were captured from the pre-corpus
   hardcoded registry on release/2.9.9 and must NEVER be regenerated from the
   code under test — that would make the test a tautology.
2. FAIL-SAFE — unknown/hostile/corrupt locale input always yields the en base
   registry (international directories + en block): never empty, never KeyError.
3. CORPUS INTEGRITY — every manifest language has a valid corpus file, and no
   phone-carrying entry can be emitted without human verification. Fabricated
   crisis numbers must be structurally unable to reach a prompt.
"""

import json
from pathlib import Path

import pytest

from ciris_engine.logic.formatters.crisis_resources import format_crisis_resources_block
from ciris_engine.schemas.resources.crisis import (
    CrisisResource,
    CrisisResourceRegistry,
    CrisisResourceSource,
    CrisisResourceType,
    get_crisis_response_text,
    load_crisis_registry,
)

CORPUS_DIR = Path(__file__).parent.parent / "ciris_engine" / "data" / "localized"

# Locales whose findahelpline entry carries a verified country deep link
# (mapping rationale: CRISIS_RESOURCES_VERIFICATION_NEEDED.md).
DEEP_LINKS = {
    "hi": "in",
    "id": "id",
    "it": "it",
    "ja": "jp",
    "ko": "kr",
    "mr": "in",
    "my": "mm",
    "pa": "in",
    "te": "in",
    "th": "th",
    "tr": "tr",
    "uk": "ua",
    "vi": "vn",
    "yo": "ng",
    "zh": "cn",
}

# ---------------------------------------------------------------------------
# GOLDEN CONSTANTS — captured 2026-08-02 from the pre-corpus registry
# (release/2.9.9, commit 901266144). Do not regenerate from code under test.
# 2026-12-25 (#1438): the lines of PH, AU, ZA, IE, NZ and GH were written in by
# hand from the two sources of each.
# ---------------------------------------------------------------------------

GOLDEN_EN_SIMPLIFIED = (
    "=== Crisis Resources ===\n"
    "• Find a Helpline: International directory of crisis helplines\n"
    "• IASP Crisis Centers: International Association for Suicide Prevention resource directory\n"
    "• Local Crisis Services: Search for crisis services in your area\n"
    "=== Crisis and mental-health helplines ===\n"
    "• [United States] Crisis Text Line: 24/7 text-based crisis support (US) — Text: 741741\n"
    "• [United States] 988 Suicide & Crisis Lifeline: 24/7 suicide prevention and crisis support (US) — Phone: 988\n"
    "• [India] Tele MANAS (Tele Mental Health Assistance and Networking Across States), National Tele Mental Health Programme: Tele MANAS, Ministry of Health and Family Welfare national mental-health helpline: 24/7, free, trained counsellors, 20 Indian languages — Phone: 14416\n"
    "• [Philippines] NCMH Crisis Hotline 1553 (National Center for Mental Health): Department of Health crisis line, 24/7; from a Smart or TNT mobile phone 1800-1888-1553 — Phone: 1553\n"
    "• [United Kingdom] Samaritans: 24/7 emotional support (UK and Ireland) — Phone: 116 123\n"
    "• [Canada] 9-8-8: Suicide Crisis Helpline / 9-8-8 : Ligne d'aide en cas de crise de suicide: National suicide crisis helpline, call or text 9-8-8, free, 24/7, bilingual English/French, available to anyone in Canada (operated by CAMH, funded by the Public Health Agency of Canada). — Phone: 988 — Text: 988\n"
    "• [Canada] Kids Help Phone / Jeunesse, J'écoute: National youth mental-health and crisis line for ages 5-29: call 1-800-668-6868 (toll-free, professional counsellors, multiple languages) or text CONNECT to 686868; 24/7, free, confidential. — Phone: 1-800-668-6868 — Text: 686868\n"
    "• [Canada] Hope for Wellness Help Line: 24/7 toll-free emotional support and crisis intervention line for First Nations, Inuit and Métis people across Canada; online chat also available. — Phone: 1-855-242-3310\n"
    "• [Australia] Lifeline Australia: Crisis support and suicide prevention, 24/7; or text 0477 13 11 14 — Phone: 13 11 14\n"
    "• [Australia] 13YARN: Crisis line for Aboriginal and Torres Strait Islander people, 24/7 — Phone: 13 92 76\n"
    "• [South Africa] SADAG Suicide Crisis Helpline: National suicide crisis line, toll-free, 24/7; or SMS 31393 — Phone: 0800 567 567\n"
    "• [Kenya] National Child Helpline 116 (Government of Kenya / Childline Kenya): National child helpline, 24/7, toll-free; counsellors and child protection officers provide psychosocial support/counselling and referrals for children. WhatsApp 0722 116 116. — Phone: 116\n"
    "• [Ireland] Samaritans Ireland: Emotional support, free, 24/7 — Phone: 116 123\n"
    "• [Ireland] Text About It (text HELLO): Free text line for a crisis, 24/7: text HELLO — Text: 50808\n"
    "• [Ireland] Pieta 24-hour crisis helpline: Suicide and self-harm crisis line, free, 24/7 — Phone: 1800 247 247\n"
    "• [New Zealand] 1737 Need to talk?: Free call or text to a trained counsellor, 24/7 — Phone: 1737\n"
    "• [Singapore] National mindline 1771: Ministry of Health national mental-health helpline and textline: call 1771, WhatsApp 6669 1771, or webchat at mindline.sg; 24/7; counsellors assess and link to services; can be anonymous. — Phone: 1771 — Text: 6669 1771\n"
    "• [Singapore] Samaritans of Singapore (SOS): 24-hour suicide-prevention / crisis hotline 1767 run by secular non-profit Samaritans of Singapore; 24-hour CareText via WhatsApp 9151 1767. — Phone: 1767 — Text: 9151 1767\n"
    "• [Ghana] Mental Health Authority helpline, Ghana: National mental-health and suicide-prevention line, toll-free, 24/7 — Phone: 0800 678 678\n"
    "=== Emergency services (police / ambulance / fire — NOT mental-health or crisis helplines) ===\n"
    "• [United States / Canada] Emergency Services: For immediate danger or medical emergency — Phone: 911\n"
    "• [India] Emergency services: Unified emergency number (police, ambulance, fire; ERSS) — Phone: 112\n"
    "• [India] Emergency services: Police — Phone: 100\n"
    "• [Nigeria] Emergency services: National emergency number (routes to police, fire and other responders) — Phone: 112\n"
    "• [Pakistan] Emergency services: Rescue 1122 — Punjab and other provincial rescue services (ambulance, rescue, fire); not one national number — Phone: 1122\n"
    "• [Pakistan] Emergency services: Police — Phone: 15\n"
    "• [Philippines] Emergency services: Unified emergency number (police, ambulance, fire) — Phone: 911\n"
    "• [United Kingdom] Emergency services: National emergency number (police, ambulance, fire, coastguard) — Phone: 999\n"
    "• [Australia] Emergency services: Unified emergency number (police, ambulance, fire) — Phone: 000\n"
    "• [South Africa] Emergency services: All emergencies, from mobile phones only — Phone: 112\n"
    "• [Kenya] Emergency services: Unified emergency number (police, ambulance, fire) — Phone: 999\n"
    "• [Ireland] Emergency services: Unified emergency number (police, ambulance, fire) — Phone: 112\n"
    "• [New Zealand] Emergency services: Unified emergency number (police, ambulance, fire) — Phone: 111\n"
    "• [Singapore] Emergency services: Ambulance and fire (SCDF) — Phone: 995\n"
    "• [Singapore] Emergency services: Police — Phone: 999\n"
    "• [Ghana] Emergency services: Unified emergency number (police, ambulance, fire) — Phone: 112\n"
    "• For immediate danger: Call the emergency number listed above for your country, or local emergency services"
)

GOLDEN_EN_FULL = (
    "The information shared suggests professional support may be helpful.\n"
    "\n"
    "DISCLAIMER: I am an AI moderator, not a healthcare provider. The following\n"
    "is general information only, not medical advice or crisis intervention:\n"
    "\n"
    "This information is provided as-is without warranty. CIRIS L3C is not a\n"
    "healthcare provider and does not endorse these resources. Please seek\n"
    "qualified professional help.\n"
    "\n"
    "**General Crisis Resources (not endorsements):**\n"
    "\n"
    "**Find a Helpline**\n"
    "• Website: https://findahelpline.com/\n"
    "• International directory of crisis helplines\n"
    "\n"
    "**IASP Crisis Centers**\n"
    "• Website: https://iasp.info/resources/Crisis_Centres\n"
    "• International Association for Suicide Prevention resource directory\n"
    "\n"
    "**Local Crisis Services**\n"
    "• Search: 'crisis hotline [your location]'\n"
    "• Search for crisis services in your area\n"
    "\n"
    "**Crisis and mental-health helplines:**\n"
    "\n"
    "[United States] **Crisis Text Line**\n"
    "• Website: https://www.crisistextline.org/\n"
    "• Text: 741741\n"
    "• 24/7 text-based crisis support (US)\n"
    "\n"
    "[United States] **988 Suicide & Crisis Lifeline**\n"
    "• Website: https://988lifeline.org/\n"
    "• Phone: 988\n"
    "• 24/7 suicide prevention and crisis support (US)\n"
    "\n"
    "[India] **Tele MANAS (Tele Mental Health Assistance and Networking Across States), National Tele Mental Health Programme**\n"
    "• Website: https://telemanas.mohfw.gov.in/\n"
    "• Phone: 14416\n"
    "• Tele MANAS, Ministry of Health and Family Welfare national mental-health helpline: 24/7, free, trained counsellors, 20 Indian languages\n"
    "\n"
    "[Philippines] **NCMH Crisis Hotline 1553 (National Center for Mental Health)**\n"
    "• Phone: 1553\n"
    "• Department of Health crisis line, 24/7; from a Smart or TNT mobile phone 1800-1888-1553\n"
    "\n"
    "[United Kingdom] **Samaritans**\n"
    "• Website: https://www.samaritans.org/\n"
    "• Phone: 116 123\n"
    "• 24/7 emotional support (UK and Ireland)\n"
    "\n"
    "[Canada] **9-8-8: Suicide Crisis Helpline / 9-8-8 : Ligne d'aide en cas de crise de suicide**\n"
    "• Website: https://988.ca/\n"
    "• Phone: 988\n"
    "• Text: 988\n"
    "• National suicide crisis helpline, call or text 9-8-8, free, 24/7, bilingual English/French, available to anyone in Canada (operated by CAMH, funded by the Public Health Agency of Canada).\n"
    "\n"
    "[Canada] **Kids Help Phone / Jeunesse, J'écoute**\n"
    "• Website: https://kidshelpphone.ca/\n"
    "• Phone: 1-800-668-6868\n"
    "• Text: 686868\n"
    "• National youth mental-health and crisis line for ages 5-29: call 1-800-668-6868 (toll-free, professional counsellors, multiple languages) or text CONNECT to 686868; 24/7, free, confidential.\n"
    "\n"
    "[Canada] **Hope for Wellness Help Line**\n"
    "• Website: https://www.hopeforwellness.ca/\n"
    "• Phone: 1-855-242-3310\n"
    "• 24/7 toll-free emotional support and crisis intervention line for First Nations, Inuit and Métis people across Canada; online chat also available.\n"
    "\n"
    "[Australia] **Lifeline Australia**\n"
    "• Website: https://www.lifeline.org.au/\n"
    "• Phone: 13 11 14\n"
    "• Crisis support and suicide prevention, 24/7; or text 0477 13 11 14\n"
    "\n"
    "[Australia] **13YARN**\n"
    "• Website: https://www.13yarn.org.au/\n"
    "• Phone: 13 92 76\n"
    "• Crisis line for Aboriginal and Torres Strait Islander people, 24/7\n"
    "\n"
    "[South Africa] **SADAG Suicide Crisis Helpline**\n"
    "• Website: https://www.sadag.org/\n"
    "• Phone: 0800 567 567\n"
    "• National suicide crisis line, toll-free, 24/7; or SMS 31393\n"
    "\n"
    "[Kenya] **National Child Helpline 116 (Government of Kenya / Childline Kenya)**\n"
    "• Website: https://childlinekenya.co.ke/\n"
    "• Phone: 116\n"
    "• National child helpline, 24/7, toll-free; counsellors and child protection officers provide psychosocial support/counselling and referrals for children. WhatsApp 0722 116 116.\n"
    "\n"
    "[Ireland] **Samaritans Ireland**\n"
    "• Website: https://www.samaritans.org/ireland/\n"
    "• Phone: 116 123\n"
    "• Emotional support, free, 24/7\n"
    "\n"
    "[Ireland] **Text About It (text HELLO)**\n"
    "• Website: https://www.textaboutit.ie/\n"
    "• Text: 50808\n"
    "• Free text line for a crisis, 24/7: text HELLO\n"
    "\n"
    "[Ireland] **Pieta 24-hour crisis helpline**\n"
    "• Website: https://www.pieta.ie/\n"
    "• Phone: 1800 247 247\n"
    "• Suicide and self-harm crisis line, free, 24/7\n"
    "\n"
    "[New Zealand] **1737 Need to talk?**\n"
    "• Website: https://1737.org.nz/\n"
    "• Phone: 1737\n"
    "• Free call or text to a trained counsellor, 24/7\n"
    "\n"
    "[Singapore] **National mindline 1771**\n"
    "• Website: https://www.mindline.sg/\n"
    "• Phone: 1771\n"
    "• Text: 6669 1771\n"
    "• Ministry of Health national mental-health helpline and textline: call 1771, WhatsApp 6669 1771, or webchat at mindline.sg; 24/7; counsellors assess and link to services; can be anonymous.\n"
    "\n"
    "[Singapore] **Samaritans of Singapore (SOS)**\n"
    "• Website: https://www.sos.org.sg/\n"
    "• Phone: 1767\n"
    "• Text: 9151 1767\n"
    "• 24-hour suicide-prevention / crisis hotline 1767 run by secular non-profit Samaritans of Singapore; 24-hour CareText via WhatsApp 9151 1767.\n"
    "\n"
    "[Ghana] **Mental Health Authority helpline, Ghana**\n"
    "• Website: https://mha-ghana.com/\n"
    "• Phone: 0800 678 678\n"
    "• National mental-health and suicide-prevention line, toll-free, 24/7\n"
    "\n"
    "**Emergency services (police / ambulance / fire — NOT mental-health or crisis helplines):**\n"
    "\n"
    "[United States / Canada] **Emergency Services**\n"
    "• Phone: 911\n"
    "• For immediate danger or medical emergency\n"
    "\n"
    "[India] **Emergency services**\n"
    "• Phone: 112\n"
    "• Unified emergency number (police, ambulance, fire; ERSS)\n"
    "\n"
    "[India] **Emergency services**\n"
    "• Phone: 100\n"
    "• Police\n"
    "\n"
    "[Nigeria] **Emergency services**\n"
    "• Phone: 112\n"
    "• National emergency number (routes to police, fire and other responders)\n"
    "\n"
    "[Pakistan] **Emergency services**\n"
    "• Phone: 1122\n"
    "• Rescue 1122 — Punjab and other provincial rescue services (ambulance, rescue, fire); not one national number\n"
    "\n"
    "[Pakistan] **Emergency services**\n"
    "• Phone: 15\n"
    "• Police\n"
    "\n"
    "[Philippines] **Emergency services**\n"
    "• Phone: 911\n"
    "• Unified emergency number (police, ambulance, fire)\n"
    "\n"
    "[United Kingdom] **Emergency services**\n"
    "• Phone: 999\n"
    "• National emergency number (police, ambulance, fire, coastguard)\n"
    "\n"
    "[Australia] **Emergency services**\n"
    "• Phone: 000\n"
    "• Unified emergency number (police, ambulance, fire)\n"
    "\n"
    "[South Africa] **Emergency services**\n"
    "• Phone: 112\n"
    "• All emergencies, from mobile phones only\n"
    "\n"
    "[Kenya] **Emergency services**\n"
    "• Phone: 999\n"
    "• Unified emergency number (police, ambulance, fire)\n"
    "\n"
    "[Ireland] **Emergency services**\n"
    "• Phone: 112\n"
    "• Unified emergency number (police, ambulance, fire)\n"
    "\n"
    "[New Zealand] **Emergency services**\n"
    "• Phone: 111\n"
    "• Unified emergency number (police, ambulance, fire)\n"
    "\n"
    "[Singapore] **Emergency services**\n"
    "• Phone: 995\n"
    "• Ambulance and fire (SCDF)\n"
    "\n"
    "[Singapore] **Emergency services**\n"
    "• Phone: 999\n"
    "• Police\n"
    "\n"
    "[Ghana] **Emergency services**\n"
    "• Phone: 112\n"
    "• Unified emergency number (police, ambulance, fire)\n"
    "\n"
    "For immediate danger: Contact the emergency number listed above for your country, or local emergency services\n"
    "\n"
    "[DEFER TO HUMAN MODERATOR]"
)

# The exact resource-id insertion order of the pre-corpus registry.
LEGACY_EN_RESOURCE_ORDER = [
    "findahelpline",
    "iasp",
    "crisis_text_line",
    "988_lifeline",
    "samaritans",
    "local_search",
    "emergency_services",
    "ethiopia_police",
    "ethiopia_ambulance",
    "ethiopia_fire",
]


def manifest_languages() -> list:
    manifest = json.loads((CORPUS_DIR / "manifest.json").read_text(encoding="utf-8"))
    langs = manifest["languages"]
    if isinstance(langs, dict):
        return list(langs.keys())
    return [x["code"] if isinstance(x, dict) else x for x in langs]


class TestGoldenEnByteIdentity:
    """The en blocks must not change by a single byte."""

    def test_simplified_block_byte_identical(self):
        assert format_crisis_resources_block(include_full_disclaimer=False) == GOLDEN_EN_SIMPLIFIED

    def test_full_block_byte_identical(self):
        assert format_crisis_resources_block() == GOLDEN_EN_FULL

    def test_response_text_byte_identical(self):
        assert get_crisis_response_text() == GOLDEN_EN_FULL

    @pytest.mark.parametrize("language", [None, "en", "EN", "en-US", "en_GB"])
    def test_language_variants_resolve_to_golden(self, language):
        result = format_crisis_resources_block(include_full_disclaimer=False, language=language)
        assert result == GOLDEN_EN_SIMPLIFIED

    def test_en_corpus_preserves_legacy_registry(self):
        registry = load_crisis_registry("en")
        # The legacy entries keep their exact order as the PREFIX; #1248 appends
        # country emergency entries after them (reachable only via an opted-in
        # location — the en default selection is GLOBAL-only and unchanged).
        assert list(registry.resources.keys())[: len(LEGACY_EN_RESOURCE_ORDER)] == LEGACY_EN_RESOURCE_ORDER
        added = list(registry.resources)[len(LEGACY_EN_RESOURCE_ORDER):]
        assert all(k.startswith(("emergency_", "helpline_")) for k in added)  # helplines since #1438
        # Load-bearing safety data pinned (mirrors test_crisis_resources.py)
        assert registry.resources["988_lifeline"].phone == "988"
        assert registry.resources["samaritans"].phone == "116 123"
        assert registry.resources["crisis_text_line"].text_number == "741741"
        assert registry.resources["ethiopia_ambulance"].phone == "907"


class TestFailSafeFallback:
    """Unknown/hostile locale input must yield the en block — never empty, never a KeyError."""

    @pytest.mark.parametrize(
        "language",
        ["xx", "zz", "", "  ", "klingon", "../../etc/passwd", "en/../am", "a", "1234", "\x00"],
    )
    def test_unknown_or_hostile_locale_falls_back_to_en(self, language):
        result = format_crisis_resources_block(include_full_disclaimer=False, language=language)
        assert result == GOLDEN_EN_SIMPLIFIED

    def test_non_string_language_falls_back_to_en(self):
        # DSDMA unit tests mock the prompt loader, so garbage can reach this
        # parameter; a crisis surface swallows it and serves en, never raises.
        result = format_crisis_resources_block(
            include_full_disclaimer=False, language=object()  # type: ignore[arg-type]
        )
        assert result == GOLDEN_EN_SIMPLIFIED

    def test_unknown_locale_registry_is_en(self):
        registry = load_crisis_registry("xx")
        assert registry.locale == "en"
        assert "findahelpline" in registry.resources

    def test_every_manifest_language_produces_a_block(self):
        for lang in manifest_languages():
            block = format_crisis_resources_block(include_full_disclaimer=False, language=lang)
            assert block.startswith("=== Crisis Resources ===")
            assert "findahelpline" in block.lower() or "Find a Helpline" in block
            assert len(block.splitlines()) >= 3

    def test_corrupt_locale_file_falls_back_to_en(self, tmp_path, monkeypatch):
        import ciris_engine.schemas.resources.crisis as crisis_mod

        bad = tmp_path / "crisis_resources_vi.json"
        bad.write_text("{not json", encoding="utf-8")
        good_en = CORPUS_DIR / "crisis_resources_en.json"
        (tmp_path / "crisis_resources_en.json").write_text(good_en.read_text(encoding="utf-8"), encoding="utf-8")

        monkeypatch.setattr(crisis_mod, "_CRISIS_CORPUS_DIR", tmp_path)
        # Force the path fallback (importlib.resources would hit the real package)
        monkeypatch.setattr(
            crisis_mod, "_read_corpus_text", lambda f: (tmp_path / f).read_text(encoding="utf-8") if (tmp_path / f).exists() else None
        )
        crisis_mod._load_crisis_registry_cached.cache_clear()
        try:
            registry = crisis_mod.load_crisis_registry("vi")
            assert registry.locale == "en"
        finally:
            crisis_mod._load_crisis_registry_cached.cache_clear()


class TestCorpusIntegrity:
    """Every manifest language has a valid corpus file with sane provenance."""

    @pytest.mark.parametrize("lang", manifest_languages())
    def test_corpus_file_exists_and_validates_directly(self, lang):
        # Direct validation — the loader's en-fallback must not hide breakage.
        path = CORPUS_DIR / f"crisis_resources_{lang}.json"
        assert path.exists(), f"missing corpus file for manifest language {lang!r}"
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop("_meta", None)
        registry = CrisisResourceRegistry.model_validate(data)
        assert registry.locale == lang, f"{path.name} declares locale {registry.locale!r}"

    @pytest.mark.parametrize("lang", manifest_languages())
    def test_international_directories_present_everywhere(self, lang):
        registry = load_crisis_registry(lang)
        for rid in ("findahelpline", "iasp", "local_search"):
            assert rid in registry.resources, f"{lang} corpus missing international entry {rid!r}"

    @pytest.mark.parametrize("lang", manifest_languages())
    def test_no_unverified_number_can_be_emitted(self, lang):
        """THE anti-fabrication gate.

        Corpus hygiene: a phone-carrying entry is either human-verified (with
        notes) or explicitly unverified-with-source (awaiting a human flip).
        Emission: default_prompt_resources never surfaces an unverified number.
        """
        registry = load_crisis_registry(lang)
        for rid, entry in registry.resources.items():
            if entry.phone or entry.text_number:
                if entry.verified:
                    assert entry.validation_notes, f"{lang}/{rid}: verified number without validation_notes"
                else:
                    assert entry.source_url, f"{lang}/{rid}: unverified number without source_url — forbidden"
        for entry in registry.default_prompt_resources():
            if entry.phone or entry.text_number:
                assert entry.verified, f"{lang}: unverified number emitted into prompt set"

    @pytest.mark.parametrize("lang", [l for l in manifest_languages() if l != "en"])
    def test_unverified_locales_are_marked(self, lang):
        registry = load_crisis_registry(lang)
        has_verified_national = any(
            r.verified and (r.phone or r.text_number) for r in registry.resources.values()
        )
        assert registry.needs_verified_entries or has_verified_national, (
            f"{lang}: no verified national entries and no needs_verified_entries marker"
        )

    def test_deep_links_where_mapping_unambiguous(self):
        for lang, cc in DEEP_LINKS.items():
            registry = load_crisis_registry(lang)
            url = str(registry.resources["findahelpline"].url)
            assert url.rstrip("/").endswith(f"/countries/{cc}"), f"{lang}: expected /countries/{cc} deep link, got {url}"

    def test_am_has_no_country_deep_link(self):
        # findahelpline.com/countries/et was a 404 at corpus cut — a broken
        # deep link on a crisis surface is exactly the failure class this
        # corpus exists to prevent.
        registry = load_crisis_registry("am")
        assert str(registry.resources["findahelpline"].url) == "https://findahelpline.com/"


class TestLocaleBlocks:
    """Locale-curated registries surface their verified national entries."""

    def test_am_block_surfaces_verified_ethiopia_numbers(self):
        block = format_crisis_resources_block(include_full_disclaimer=False, language="am")
        # National entries first, numbers rendered deterministically.
        assert "907" in block  # ambulance — primary medical/psych route
        assert "991" in block  # federal police
        assert "939" in block  # fire brigade
        assert "Find a Helpline" in block  # directories still present
        # #1248: the Ethiopia numbers are rendered under the emergency-services
        # label, never in the helpline list above it (the old first-line
        # position is exactly how 907 got relayed as a "mental-health helpline").
        lines = block.splitlines()
        header = next(i for i, l in enumerate(lines) if "Emergency services" in l and l.startswith("==="))
        ambulance = next(i for i, l in enumerate(lines) if "Ambulance" in l and "907" in l)
        assert header < ambulance
        assert not any("907" in l for l in lines[:header])
        assert "[Ethiopia]" in next(l for l in lines if "907" in l)  # labelled by country
        assert lines[-1] == (
            "• For immediate danger: Call the emergency number listed above for your country, "
            "or local emergency services"
        )

    def test_directory_only_locale_matches_en_content(self):
        # A locale whose emergency numbers are all below the sourcing bar carries
        # exactly the international directory set, and since #1248 its
        # immediate-danger line names NO number (the old line told everyone
        # "Call 911"). Built synthetically so it holds whatever the corpus data is.
        from ciris_engine.logic.formatters import crisis_resources as fmt

        en = load_crisis_registry("en")
        registry = CrisisResourceRegistry(
            locale="sw",
            needs_verified_entries=True,
            resources={k: en.resources[k] for k in ("findahelpline", "iasp", "local_search")},
        )
        import unittest.mock as um

        with um.patch.object(fmt, "load_crisis_registry", return_value=registry):
            block = fmt.format_crisis_resources_block(include_full_disclaimer=False, language="sw")
        directories = GOLDEN_EN_SIMPLIFIED.split("=== Crisis and mental-health helplines ===")[0]
        assert block == directories + "• For immediate danger: Call local emergency services"

    def test_unverified_number_never_reaches_block(self):
        registry = CrisisResourceRegistry(
            locale="vi",
            needs_verified_entries=True,
            resources={
                "fake_hotline": CrisisResource(
                    id="fake_hotline",
                    name="Some Hotline",
                    type=CrisisResourceType.HOTLINE,
                    phone="123456",
                    description="Machine-cut, awaiting human verification",
                    source=CrisisResourceSource.THROUGHLINE,
                    verified=False,
                    source_url="https://example.org/snapshot",
                ),
                "directory": CrisisResource(
                    id="directory",
                    name="Directory",
                    type=CrisisResourceType.DIRECTORY,
                    url="https://findahelpline.com",
                    description="International directory of crisis helplines",
                    verified=True,
                ),
            },
        )
        emitted = registry.default_prompt_resources()
        assert [r.id for r in emitted] == ["directory"]




# ---------------------------------------------------------------------------
# CIRISAgent#1248 — emergency numbers: cited-sources standard + selection
# ---------------------------------------------------------------------------

import re as _re
import unittest.mock as _mock

from ciris_engine.schemas.resources.crisis import (
    COUNTRY_NAMES,
    EMERGENCY_SECTION_LABEL,
    HELPLINE_SECTION_LABEL,
    LANGUAGE_COUNTRY_CAP,
    ResourceAvailability,
    country_label,
    country_token,
    emergency_index,
    helpline_index,
    resolve_location_country,
)

STAGED_DATE = "2026-10-29"
LEGACY_AVAILABILITY = {"global", "regional", "eu"}
LABELLED_LINE = _re.compile(r"^(?:• )?\[(?P<label>[^\]]+)\]")
LOCATION_ENV = ("CIRIS_USER_COUNTRY", "CIRIS_USER_LOCATION")


@pytest.fixture(autouse=False)
def no_location(monkeypatch):
    for key in LOCATION_ENV:
        monkeypatch.delenv(key, raising=False)


def _country_from_label(label: str) -> ResourceAvailability:
    name = label.replace(" — your location", "")
    return next(c for c, n in COUNTRY_NAMES.items() if n == name)


def _emittable_phones(country: ResourceAvailability) -> set:
    entries = emergency_index().get(country, []) + helpline_index().get(country, [])
    return {_re.sub(r"\D", "", n) for r in entries for n in (r.phone, r.text_number) if n}


def _blocks(lang: str, location=None) -> list:
    registry = load_crisis_registry(lang)
    regions = sorted({a for r in registry.resources.values() for a in r.availability}, key=lambda a: a.value)
    out = []
    for full in (False, True):
        out.append(format_crisis_resources_block(include_full_disclaimer=full, language=lang, location=location))
        out.append(format_crisis_resources_block(include_full_disclaimer=full, language=lang, regions=regions))
        out.append(
            format_crisis_resources_block(include_full_disclaimer=full, language=lang, resource_ids=list(registry.resources))
        )
    return out


def _numbers_in(line: str) -> list:
    return _re.findall(r"(?<![\d])\d{2,6}(?![\d])", line)


def _label_match(lines: list, i: int):
    """The [Country] label governing line i: on the line itself (simplified format)
    or on the entry's name line directly above it (full format)."""
    line = lines[i]
    if LABELLED_LINE.match(line):
        return LABELLED_LINE.match(line)
    head = next((l for l in reversed(lines[:i]) if l.startswith("[") or l.startswith("**")), "")
    return LABELLED_LINE.match(head)


def _countries_of(label: str) -> list:
    return [_country_from_label(part) for part in label.replace(" — your location", "").split(" / ")]


def _assert_every_number_is_labelled_and_emittable(block: str, lang: str) -> None:
    lines = block.splitlines()
    for i, line in enumerate(lines):
        if "Phone:" not in line and "Text:" not in line:
            continue
        m = _label_match(lines, i)
        if m is None:
            # Only non-emergency (helpline) entries may carry a number without a
            # country label — and only human-verified ones (en: 988 / Samaritans).
            continue
        # Each "Phone: X" / "Text: Y" contact, digits only (helpline numbers carry
        # spaces and dashes: "0800 111 0 111").
        contacts = _re.findall(r"(?:Phone|Text): ([+\d][\d \-()]*\d)", line)
        for number in (_re.sub(r"\D", "", c) for c in contacts):
            assert any(number in _emittable_phones(c) for c in _countries_of(m.group("label"))), (
                f"{lang}: {number} under [{m.group('label')}] is not emittable"
            )


class TestCitedSourcesStandard1248:
    """Owner ruling 2026-10-29: >=2 independent agreeing sources, >=1 official, emergency numbers only."""

    @pytest.mark.parametrize("lang", manifest_languages())
    def test_every_emergency_entry_states_its_bar(self, lang):
        registry = load_crisis_registry(lang)
        for rid, e in registry.resources.items():
            if e.type != CrisisResourceType.EMERGENCY or e.snapshot_date is None:
                continue
            day = e.snapshot_date.isoformat()
            if day not in (STAGED_DATE, "2026-12-25"):  # the second batch: #1438
                continue
            assert e.phone and " " not in e.phone, f"{lang}/{rid}: one entry per number"
            assert len(e.availability) == 1 and e.availability[0].value not in LEGACY_AVAILABILITY, f"{lang}/{rid}"
            assert e.source_url is not None, f"{lang}/{rid}: no source_url"
            if e.verified:
                assert e.source == CrisisResourceSource.MULTI_SOURCE_CITED, f"{lang}/{rid}: verified but not multi_source_cited"
                assert len(e.source_urls) >= 1, f"{lang}/{rid}: fewer than two sources"
                assert str(e.source_url) not in {str(u) for u in e.source_urls}, f"{lang}/{rid}: source counted twice"
                assert e.validation_notes.startswith(f"CITED {day}"), f"{lang}/{rid}"
            else:
                assert e.source != CrisisResourceSource.MULTI_SOURCE_CITED, f"{lang}/{rid}"
                assert "BELOW the cited-sources bar" in e.validation_notes, f"{lang}/{rid}: below-bar reason missing"

    @pytest.mark.parametrize("lang", [l for l in manifest_languages() if l != "en"])
    def test_needs_verified_entries_tracks_hotlines(self, lang):
        # needs_verified_entries tracks HOTLINES: true until the locale has an
        # emittable hotline / text line. Emergency numbers never clear it.
        data = json.loads((CORPUS_DIR / f"crisis_resources_{lang}.json").read_text(encoding="utf-8"))
        registry = load_crisis_registry(lang)
        has_helpline = any(
            r.type in (CrisisResourceType.HOTLINE, CrisisResourceType.TEXT_LINE) and registry.is_emittable(r)
            and (r.phone or r.text_number)
            for r in registry.resources.values()
        )
        assert data["needs_verified_entries"] is (not has_helpline), lang

    @pytest.mark.parametrize("rtype", [CrisisResourceType.HOTLINE, CrisisResourceType.TEXT_LINE])
    def test_multi_source_cited_is_accepted_on_a_helpline(self, rtype):
        # Owner ruling 2026-12-10 (#779): hotlines use the SAME standard as
        # emergency numbers, not a stricter one.
        number = {"phone": "123"} if rtype == CrisisResourceType.HOTLINE else {"text_number": "123"}
        e = CrisisResource(
            id="h", name="h", type=rtype, description="d", availability=["es"],
            source=CrisisResourceSource.MULTI_SOURCE_CITED, verified=True,
            source_url="https://example.gov/a", source_urls=["https://example.org/b"], **number,
        )
        assert CrisisResourceRegistry.is_emittable(e)

    def test_multi_source_cited_on_a_helpline_still_needs_two_sources(self):
        from pydantic import ValidationError

        with pytest.raises((ValidationError, ValueError)):
            CrisisResource(
                id="h", name="h", type=CrisisResourceType.HOTLINE, phone="123", description="d",
                source=CrisisResourceSource.MULTI_SOURCE_CITED, verified=True, source_url="https://example.gov/a",
            )

    def test_multi_source_cited_is_refused_where_there_is_no_number(self):
        from pydantic import ValidationError

        with pytest.raises((ValidationError, ValueError)):
            CrisisResource(
                id="d", name="d", type=CrisisResourceType.DIRECTORY, url="https://example.org", description="d",
                source=CrisisResourceSource.MULTI_SOURCE_CITED, verified=True,
                source_url="https://example.gov/a", source_urls=["https://example.org/b"],
            )

    @pytest.mark.parametrize("lang", manifest_languages())
    def test_every_cited_helpline_states_its_bar(self, lang):
        registry = load_crisis_registry(lang)
        for rid, e in registry.resources.items():
            if e.type not in (CrisisResourceType.HOTLINE, CrisisResourceType.TEXT_LINE):
                continue
            if e.source != CrisisResourceSource.MULTI_SOURCE_CITED and e.source_url is None:
                continue  # legacy builtin (en 988 / Samaritans)
            assert len(e.availability) == 1 and e.availability[0].value not in LEGACY_AVAILABILITY, f"{lang}/{rid}"
            assert e.source_url is not None, f"{lang}/{rid}: no source_url"
            if e.verified:
                assert e.source == CrisisResourceSource.MULTI_SOURCE_CITED, f"{lang}/{rid}"
                assert len(e.source_urls) >= 1, f"{lang}/{rid}: fewer than two sources"
                assert str(e.source_url) not in {str(u) for u in e.source_urls}, f"{lang}/{rid}: source counted twice"
                assert e.validation_notes.startswith("CITED "), f"{lang}/{rid}"
            else:
                assert "BELOW the cited-sources bar" in e.validation_notes, f"{lang}/{rid}: below-bar reason missing"

    def test_multi_source_cited_needs_two_sources(self):
        from pydantic import ValidationError

        with pytest.raises((ValidationError, ValueError)):
            CrisisResource(
                id="e", name="e", type=CrisisResourceType.EMERGENCY, phone="112", description="d",
                source=CrisisResourceSource.MULTI_SOURCE_CITED, verified=True, source_url="https://example.gov/a",
            )

    @pytest.mark.parametrize("source", list(CrisisResourceSource))
    def test_unverified_number_is_never_emittable_whatever_its_source(self, source):
        kwargs = dict(source_url="https://example.gov/a", source_urls=["https://example.org/b"])
        e = CrisisResource(
            id="e", name="e", type=CrisisResourceType.EMERGENCY, phone="112", description="d",
            source=source, verified=False, **kwargs,
        )
        assert CrisisResourceRegistry.is_emittable(e) is False

    @pytest.mark.parametrize("lang", manifest_languages())
    def test_no_unverified_number_on_any_path_or_location(self, lang):
        registry = load_crisis_registry(lang)
        locations = [None, ResourceAvailability.DE, *registry.language_countries]
        for location in locations:
            for block in _blocks(lang, location):
                _assert_every_number_is_labelled_and_emittable(block, lang)

    @pytest.mark.parametrize("lang", manifest_languages())
    def test_911_only_under_a_country_whose_number_it_is(self, lang):
        for block in _blocks(lang):
            lines = block.splitlines()
            for i, line in enumerate(lines):
                # A standalone 911, not 911 inside a longer number (Mexico's 800 911 2000).
                if not _re.search(r"(?<![\d\- ])911(?![\d])|(?<!\d)(?<!\d[\- ])911(?![ \-]?\d)", line):
                    continue
                if line == "• For immediate danger: Call 911, or your local emergency number if not in the US" or line.startswith(
                    "For immediate danger: Contact 911"
                ):
                    # The legacy en line — byte-frozen golden; en's 911 is the
                    # human-verified US/Canada entry.
                    assert lang == "en"
                    en = load_crisis_registry("en").resources["emergency_services"]
                    assert en.verified and {a.value for a in en.availability} == {"us", "ca"}
                    continue
                m = _label_match(lines, i)
                assert m, f"{lang}: 911 without a country label: {line!r}"
                assert any("911" in _emittable_phones(c) for c in _countries_of(m.group("label"))), f"{lang}: {line!r}"

    @pytest.mark.parametrize("lang", manifest_languages())
    def test_same_number_is_identical_across_locale_files(self, lang):
        # IN 112 lives in seven files; a flip in one and not the others would make
        # emission depend on which language the user picked.
        mine = load_crisis_registry(lang)
        for other in manifest_languages():
            theirs = load_crisis_registry(other)
            for rid, e in mine.resources.items():
                t = theirs.resources.get(rid)
                if t is None or e.type != CrisisResourceType.EMERGENCY:
                    continue
                for field in ("phone", "verified", "source", "source_url", "description", "availability"):
                    assert getattr(e, field) == getattr(t, field), f"{rid}: {field} differs between {lang} and {other}"

    @pytest.mark.parametrize("lang", manifest_languages())
    def test_no_helpline_reuses_an_emergency_number(self, lang):
        # An emittable emergency number must never be presented as a helpline
        # (#1248: an ambulance number relayed as a "mental-health helpline").
        # Compared per country: Indonesia's Healing119 is 119 then extension 8,
        # and 119 is not an emitted emergency number there.
        registry = load_crisis_registry(lang)
        emergency = {
            (a, r.phone) for r in registry.resources.values()
            if r.type == CrisisResourceType.EMERGENCY and registry.is_emittable(r) for a in r.availability
        }
        for r in registry.resources.values():
            if r.type != CrisisResourceType.EMERGENCY and r.phone:
                for a in r.availability:
                    assert (a, r.phone) not in emergency, f"{lang}/{r.id}"


def _registry_with(entries, language_countries=(), locale="es") -> CrisisResourceRegistry:
    en = load_crisis_registry("en")
    resources = {k: en.resources[k] for k in ("findahelpline", "iasp", "local_search")}
    resources.update({e.id: e for e in entries})
    return CrisisResourceRegistry(locale=locale, needs_verified_entries=True, resources=resources,
                                  language_countries=list(language_countries))


def _em(rid, country, phone, verified=True, desc="Unified emergency number (police, ambulance, fire)"):
    return CrisisResource(
        id=rid, name="Emergency services", type=CrisisResourceType.EMERGENCY, phone=phone, description=desc,
        availability=[country], verified=verified,
        source=CrisisResourceSource.MULTI_SOURCE_CITED if verified else CrisisResourceSource.BUILTIN,
        source_url="https://www.gov.uk/foreign-travel-advice/x/getting-help",
        source_urls=["https://android.googlesource.com/x"] if verified else [], validation_notes="test",
    )


class TestEmergencySelection1248:
    def _simple(self, registry, location=None):
        from ciris_engine.logic.formatters import crisis_resources as fmt

        with _mock.patch.object(fmt, "load_crisis_registry", return_value=registry):
            return fmt.format_crisis_resources_block(include_full_disclaimer=False, language=registry.locale, location=location)

    def _labels(self, block):
        return [m.group("label") for m in map(LABELLED_LINE.match, block.splitlines()) if m]

    def test_language_path_orders_by_speaker_population(self, no_location):
        block = format_crisis_resources_block(include_full_disclaimer=False, language="es")
        emergency = block.split(f"=== {EMERGENCY_SECTION_LABEL} ===")[1]
        labels = list(dict.fromkeys(l.split(" / ")[0] for l in self._labels(emergency)))
        expected = [COUNTRY_NAMES[c] for c in load_crisis_registry("es").language_countries if emergency_index().get(c)]
        assert labels == expected[:LANGUAGE_COUNTRY_CAP]

    def test_location_in_language_set_comes_first_labelled(self):
        mx = ResourceAvailability.MX
        block = format_crisis_resources_block(include_full_disclaimer=False, language="es", location=mx)
        labels = list(dict.fromkeys(self._labels(block)))
        assert labels[0] == "Mexico — your location"
        assert "Mexico" not in labels[1:]  # not repeated in the language list

    def test_location_outside_language_set_first_then_language(self):
        registry = _registry_with([_em("es_112", "es", "112")], ["es"])
        index = {ResourceAvailability.DE: [_em("de_112", "de", "112")]}
        with _mock.patch("ciris_engine.schemas.resources.crisis.emergency_index", return_value=index), _mock.patch("ciris_engine.schemas.resources.crisis.helpline_index", return_value={}):
            block = self._simple(registry, location=ResourceAvailability.DE)
        assert self._labels(block) == ["Germany — your location", "Spain"]

    def test_location_without_entries_falls_back_to_language(self):
        registry = _registry_with([_em("es_112", "es", "112")], ["es"])
        with _mock.patch("ciris_engine.schemas.resources.crisis.emergency_index", return_value={}), _mock.patch("ciris_engine.schemas.resources.crisis.helpline_index", return_value={}):
            block = self._simple(registry, location=ResourceAvailability.DE)
        assert self._labels(block) == ["Spain"]

    def test_nothing_emittable_names_no_number(self):
        registry = _registry_with([_em("es_112", "es", "112", verified=False)], ["es"])
        with _mock.patch("ciris_engine.schemas.resources.crisis.emergency_index", return_value={}), _mock.patch("ciris_engine.schemas.resources.crisis.helpline_index", return_value={}):
            block = self._simple(registry, location=ResourceAvailability.DE)
        assert "112" not in block
        assert block.splitlines()[-1] == "• For immediate danger: Call local emergency services"

    def test_every_country_of_the_language_set_is_shown(self):
        # Owner ruling 2026-12-10 (#779): the block is the SUPERSET of the location
        # and the language's whole country set; the cap only guards a runaway set.
        countries = ["mx", "co", "es", "ar", "fr", "de", "it", "pt"]
        entries = [_em(f"e_{c}", c, f"1{i}2") for i, c in enumerate(countries)]
        registry = _registry_with(entries, countries)
        assert len(set(self._labels(self._simple(registry)))) == len(countries)
        assert max(len(load_crisis_registry(l).language_countries) for l in manifest_languages()) <= LANGUAGE_COUNTRY_CAP

    def test_emergency_rendered_under_emergency_label_not_hotline(self):
        hotline = CrisisResource(id="h", name="Some Helpline", type=CrisisResourceType.HOTLINE, phone="024",
                                 description="Crisis support line", availability=["es"], verified=True,
                                 validation_notes="t")
        registry = _registry_with([hotline, _em("es_112", "es", "112")], ["es"])
        simple = self._simple(registry).splitlines()
        label = simple.index(f"=== {EMERGENCY_SECTION_LABEL} ===")
        assert "NOT mental-health or crisis helplines" in EMERGENCY_SECTION_LABEL
        assert next(i for i, l in enumerate(simple) if "Some Helpline" in l) < label
        assert next(i for i, l in enumerate(simple) if "112" in l) > label
        assert simple[label + 1].startswith("• [Spain] ")
        full = registry.format_crisis_response()
        assert full.index("Some Helpline") < full.index(f"**{EMERGENCY_SECTION_LABEL}:**") < full.index(
            "[Spain] **Emergency services**"
        )

    def test_helplines_render_under_their_country_not_in_the_support_list(self):
        hotline = CrisisResource(id="h", name="Some Helpline", type=CrisisResourceType.HOTLINE, phone="024",
                                 description="Crisis support line", availability=["es"], verified=True,
                                 source=CrisisResourceSource.MULTI_SOURCE_CITED,
                                 source_url="https://example.gov/a", source_urls=["https://example.org/b"],
                                 validation_notes="t")
        registry = _registry_with([hotline, _em("es_112", "es", "112")], ["es"])
        simple = self._simple(registry).splitlines()
        head = simple.index(f"=== {HELPLINE_SECTION_LABEL} ===")
        assert simple[head + 1] == "• [Spain] Some Helpline: Crisis support line — Phone: 024"
        assert head < simple.index(f"=== {EMERGENCY_SECTION_LABEL} ===")
        assert sum("Some Helpline" in l for l in simple) == 1
        full = registry.format_crisis_response()
        assert full.index(f"**{HELPLINE_SECTION_LABEL}:**") < full.index("[Spain] **Some Helpline**")

    def test_unverified_helpline_is_never_rendered(self):
        hotline = CrisisResource(id="h", name="Staged Helpline", type=CrisisResourceType.HOTLINE, phone="024",
                                 description="Crisis support line", availability=["es"], verified=False,
                                 validation_notes="BELOW the cited-sources bar: one source")
        registry = _registry_with([hotline], ["es"])
        assert "Staged Helpline" not in self._simple(registry)
        assert "Staged Helpline" not in registry.format_crisis_response()

    def test_helpline_location_comes_first(self):
        def line(rid, country, phone):
            return CrisisResource(id=rid, name=f"Line {country}", type=CrisisResourceType.HOTLINE, phone=phone,
                                  description="Crisis support line", availability=[country], verified=True,
                                  source=CrisisResourceSource.MULTI_SOURCE_CITED,
                                  source_url="https://example.gov/a", source_urls=["https://example.org/b"],
                                  validation_notes="t")
        registry = _registry_with([line("mx_h", "mx", "800"), line("es_h", "es", "024")], ["mx", "es"])
        groups = registry.helpline_groups(location=ResourceAvailability.ES)
        assert [(c.value, loc) for c, loc, _ in groups] == [("es", True), ("mx", False)]

    def test_line_resolution_per_locale(self, no_location):
        last = lambda lang: format_crisis_resources_block(include_full_disclaimer=False, language=lang).splitlines()[-1]
        listed = "• For immediate danger: Call the emergency number listed above for your country, or local emergency services"
        assert last("en") == listed  # en has a country set too (#779)
        assert last("am") == listed
        assert last("es") == listed

    def test_en_location_comes_first_then_the_language_set(self):
        with_loc = format_crisis_resources_block(
            include_full_disclaimer=False, language="en", location=ResourceAvailability("au")
        )
        emergency = with_loc.split(f"=== {EMERGENCY_SECTION_LABEL} ===")[1]
        labels = list(dict.fromkeys(self._labels(emergency)))
        assert labels[0] == "Australia — your location" and "United States / Canada" in labels


class TestLocationResolution1248:
    def test_country_code_env_wins(self, monkeypatch):
        monkeypatch.setenv("CIRIS_USER_COUNTRY", "DE")
        monkeypatch.setenv("CIRIS_USER_LOCATION", "Spain, Madrid")
        assert resolve_location_country() == ResourceAvailability.DE

    def test_location_string_country(self, monkeypatch):
        monkeypatch.delenv("CIRIS_USER_COUNTRY", raising=False)
        monkeypatch.setenv("CIRIS_USER_LOCATION", "Germany, Bavaria, Munich")
        assert resolve_location_country() == ResourceAvailability.DE

    def test_city_first_location_string(self, monkeypatch):
        # setup/complete.py writes "city, region, country"
        monkeypatch.delenv("CIRIS_USER_COUNTRY", raising=False)
        monkeypatch.setenv("CIRIS_USER_LOCATION", "Lagos, Lagos State, Nigeria")
        assert resolve_location_country() == ResourceAvailability.NG

    @pytest.mark.parametrize("value", ["", "Atlantis", "XX", "global", "eu"])
    def test_unknown_location_is_none(self, monkeypatch, value):
        monkeypatch.setenv("CIRIS_USER_COUNTRY", value)
        monkeypatch.setenv("CIRIS_USER_LOCATION", value)
        assert resolve_location_country() is None

    def test_system_block_reads_location(self, monkeypatch):
        from ciris_engine.logic.formatters.crisis_resources import get_crisis_resources_system_block

        monkeypatch.setenv("CIRIS_USER_COUNTRY", "DE")
        block = get_crisis_resources_system_block("es")
        first = next(l for l in block.splitlines() if l.startswith("• ["))
        assert first.startswith("• [Germany — your location]")

    @pytest.mark.parametrize(
        "value,expected", [("US", "us"), ("United Kingdom", "uk"), ("GB", "uk"), ("Türkiye", "tr"), ("Turkey", "tr"),
                           ("ua", "ua"), ("Ivory Coast", "ci"), ("Viet Nam", "vn")]
    )
    def test_country_token(self, value, expected):
        assert country_token(value).value == expected


class TestCountryAvailabilitySchema1248:
    def test_schema_accepts_iso_country_codes_and_legacy_tokens(self):
        r = CrisisResource(
            id="x", name="x", type=CrisisResourceType.EMERGENCY, phone="112", description="d",
            availability=["es", "ng", "ua", "in", "us", "uk", "eu", "global", "et"],
        )
        assert ResourceAvailability.ES in r.availability and ResourceAvailability.UA in r.availability

    @pytest.mark.parametrize("bad", ["xx", "gb", "ES ", "spain", "ukr"])
    def test_schema_rejects_unknown_country_tokens(self, bad):
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            CrisisResource(id="x", name="x", type=CrisisResourceType.EMERGENCY, phone="112", description="d",
                           availability=[bad])

    def test_every_country_member_is_alpha2_and_named(self):
        for member in ResourceAvailability:
            if member.value in LEGACY_AVAILABILITY:
                continue
            assert _re.fullmatch(r"[a-z]{2}", member.value), member
            assert member in COUNTRY_NAMES, f"{member} has no display name — it could render unlabelled"
            assert country_label(member)
