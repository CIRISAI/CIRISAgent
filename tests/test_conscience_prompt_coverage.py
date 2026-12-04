"""Test: every conscience prompt is either one file for every locale, or localized in every locale.

Why this test exists:

  In April 2026 we discovered that 13 of 28 supported languages had only 2
  of the 4 conscience prompt files on disk. Production agents serving those
  locales were silently falling back to English for half their conscience
  prompts — meaning the conscience justifications and gating signals weren't
  in the user's language, downstream `retry_guidance` was incoherent, and
  the audit trail wasn't legible to operators.

  Every language in the manifest is a first-class deployment target. An
  English fallback for a non-English agent is a quality regression; a SILENT
  one is a regression no one sees.

The three conscience shards (FSD/CONSCIENCE_THREE_SHARDS.md) replaced the four
retired prompts and their localized copies (the `localized/` directory is gone).
Each base prompt is now in exactly one of three states, and this test makes the
state explicit:

  - UNIVERSAL (`prompt_loader.UNIVERSAL_CONSCIENCE_PROMPTS`): one file for every
    locale by design. IRIS-V's prompt is polyglot; IRIS-G's two prompts are
    engine text. A per-locale copy would shadow the base, so none may exist.
  - otherwise: localized, and every locale must have its copy. A copy whose
    questions (system_prompt / system_prompt_tail) are still English is the
    lane's seed or a half-landed pair: the loader serves the whole English prompt
    AND warns `[CONSCIENCE_LOCALE_GAP]`, never a mixed one, never silently.
    UNTRANSLATED below names those locales, so a change in either direction is seen.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
import yaml

from ciris_engine.logic.conscience import prompt_loader
from ciris_engine.logic.conscience.prompt_loader import UNIVERSAL_CONSCIENCE_PROMPTS, ConsciencePromptLoader

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST = REPO_ROOT / "ciris_engine" / "data" / "localized" / "manifest.json"
EN_BASE = REPO_ROOT / "ciris_engine" / "logic" / "conscience" / "prompts"
LOCALIZED_ROOT = EN_BASE / "localized"

#: Locales whose copy of a localized prompt is not translated yet (served whole in English, with the gap warning).
#: IRIS-F: the clean split (2026-12-03) and RATCHET's draft_declines wording (2026-12-04) changed its questions, so
#: every locale's copy was reset to the English seed until the i18n lane runs again. When a locale's copy is
#: translated, take it out of this set.
_ALL_LOCALES = frozenset(
    code for code in json.loads(MANIFEST.read_text(encoding="utf-8"))["languages"] if code != "en"
)
UNTRANSLATED: dict[str, frozenset[str]] = {"fidelity_conscience": _ALL_LOCALES}

BASE_PROMPTS: list[str] = sorted(p.stem for p in EN_BASE.glob("*.yml") if p.is_file())
LOCALIZED_PROMPTS: list[str] = sorted(set(BASE_PROMPTS) - UNIVERSAL_CONSCIENCE_PROMPTS)

with MANIFEST.open(encoding="utf-8") as f:
    _manifest = json.load(f)
LOCALES: list[str] = sorted(code for code in _manifest["languages"].keys() if code != "en")


def _locale_copies(name: str) -> list[str]:
    return sorted(locale for locale in LOCALES if (LOCALIZED_ROOT / locale / f"{name}.yml").is_file())


def test_every_base_prompt_has_a_declared_state() -> None:
    """The base set is the three shards' four prompts: three universal, IRIS-F localized."""
    assert set(BASE_PROMPTS) == {
        "voice_conscience",
        "governance_rule_conscience",
        "governance_record_conscience",
        "fidelity_conscience",
    }
    assert UNIVERSAL_CONSCIENCE_PROMPTS <= set(BASE_PROMPTS), "a universal prompt with no base file"
    assert LOCALIZED_PROMPTS == ["fidelity_conscience"]
    assert set(UNTRANSLATED) <= set(LOCALIZED_PROMPTS)


@pytest.mark.parametrize("name", sorted(UNIVERSAL_CONSCIENCE_PROMPTS))
def test_no_locale_shadows_a_universal_prompt(name: str) -> None:
    assert _locale_copies(name) == [], f"per-locale copies of {name}.yml would shadow the universal base"


@pytest.mark.parametrize("name", LOCALIZED_PROMPTS)
def test_untranslated_names_exactly_the_untranslated_copies(name: str) -> None:
    actual = {
        locale
        for locale in LOCALES
        if prompt_loader._untranslated_copy(LOCALIZED_ROOT / locale / f"{name}.yml", EN_BASE / f"{name}.yml")
    }
    assert actual == set(UNTRANSLATED.get(name, ())), f"{name}: update UNTRANSLATED to {sorted(actual)}"


@pytest.mark.parametrize("locale", LOCALES)
def test_locale_has_every_localized_prompt(locale: str) -> None:
    missing = [name for name in LOCALIZED_PROMPTS if not (LOCALIZED_ROOT / locale / f"{name}.yml").is_file()]
    assert not missing, f"Locale '{locale}' is missing localized conscience prompts: {missing}"


@pytest.fixture
def fresh_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loader warns once per (locale, prompt) per process; start each test from none."""
    monkeypatch.setattr(prompt_loader, "_WARNED_FALLBACKS", set())


def _gap_warnings(caplog: pytest.LogCaptureFixture, name: str) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "[CONSCIENCE_LOCALE_GAP]" in r.getMessage() and f"{name}.yml" in r.getMessage()
    ]


@pytest.mark.parametrize("locale", LOCALES)
@pytest.mark.parametrize("name", LOCALIZED_PROMPTS)
def test_a_localized_prompt_is_served_whole_in_one_language(
    name: str, locale: str, fresh_warnings: None, caplog: pytest.LogCaptureFixture
) -> None:
    """A translated copy is served as the locale's; an untranslated one never is: the whole English prompt is
    served instead, labelled en, with the gap warning (never silent, never mixed)."""
    english = ConsciencePromptLoader(prompts_dir=str(EN_BASE), language="en").load_prompts(name)
    with caplog.at_level(logging.WARNING, logger=prompt_loader.logger.name):
        prompts = ConsciencePromptLoader(prompts_dir=str(EN_BASE), language=locale).load_prompts(name)
    if locale in UNTRANSLATED.get(name, ()):
        assert prompts.served_language == "en"
        assert (prompts.system_prompt, prompts.system_prompt_tail) == (english.system_prompt, english.system_prompt_tail)
        [message] = _gap_warnings(caplog, name)
        assert repr(locale) in message
    else:
        assert prompts.served_language == locale
        assert prompts.system_prompt != english.system_prompt and prompts.system_prompt_tail != english.system_prompt_tail
        assert _gap_warnings(caplog, name) == []


@pytest.mark.parametrize("locale", LOCALES)
@pytest.mark.parametrize("name", sorted(UNIVERSAL_CONSCIENCE_PROMPTS))
def test_a_universal_prompt_loads_for_every_locale_without_a_gap(
    name: str, locale: str, fresh_warnings: None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger=prompt_loader.logger.name):
        prompts = ConsciencePromptLoader(prompts_dir=str(EN_BASE), language=locale).load_prompts(name)
    assert prompts.system_prompt
    assert _gap_warnings(caplog, name) == []


def test_every_localized_conscience_prompt_parses_as_yaml() -> None:
    """Defends against translation work that introduces YAML syntax errors (checked for whatever copies exist)."""
    for yml in sorted(LOCALIZED_ROOT.glob("*/*.yml")):
        with yml.open(encoding="utf-8") as f:
            try:
                data = yaml.safe_load(f)
            except yaml.YAMLError as exc:
                pytest.fail(f"YAML parse error in {yml.relative_to(REPO_ROOT)}: {exc}")
        assert isinstance(data, dict), f"{yml} must be a YAML mapping"
        assert "system_prompt" in data, f"{yml.relative_to(REPO_ROOT)} missing required 'system_prompt' key"
