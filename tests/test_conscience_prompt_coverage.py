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
retired prompts. Each base prompt is in exactly one of two states:

  - UNIVERSAL (`prompt_loader.UNIVERSAL_CONSCIENCE_PROMPTS`): one file for every
    locale by design. IRIS-V's prompt is polyglot; IRIS-G's two prompts are
    engine text. A per-locale copy would shadow the base, so none may exist, and
    the loader would not read one.
  - otherwise LOCALIZED: IRIS-F, which judges the draft against what the person
    asked, in the person's language (Eric, 2026-12-04). Every locale must have
    its copy. A copy whose questions (system_prompt / system_prompt_tail) are
    still English is the lane's seed or a half-landed pair: the loader serves the
    whole English prompt AND warns `[CONSCIENCE_LOCALE_GAP]`, never a mixed one,
    never silently.

Nothing here lists which locales are translated: each check asks the copy itself
(`prompt_loader._untranslated_copy`), so it holds while the copies are seeds and
after the i18n lane translates them. One test, `test_every_locale_copy_is_translated`,
is red for as long as any copy is still a seed: that is the gap, shown.

The loader's handling of translated, seed, half-landed and missing copies is
also exercised on a made-up prompt in a temporary directory, so it is covered
whatever state the shipped copies are in.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from ciris_engine.logic.conscience import prompt_loader
from ciris_engine.logic.conscience.prompt_loader import UNIVERSAL_CONSCIENCE_PROMPTS, ConsciencePromptLoader

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST = REPO_ROOT / "ciris_engine" / "data" / "localized" / "manifest.json"
EN_BASE = REPO_ROOT / "ciris_engine" / "logic" / "conscience" / "prompts"
LOCALIZED_ROOT = EN_BASE / "localized"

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


def test_there_are_locales_to_check() -> None:
    assert len(LOCALES) == 28


@pytest.mark.parametrize("name", sorted(UNIVERSAL_CONSCIENCE_PROMPTS))
def test_no_locale_shadows_a_universal_prompt(name: str) -> None:
    assert _locale_copies(name) == [], f"per-locale copies of {name}.yml would shadow the universal base"


def test_the_localized_tree_holds_only_localized_prompts_of_manifest_locales() -> None:
    """Nothing else for a loader to pick up: no universal prompt, no retired one, no directory that is not a locale."""
    expected = {f"{locale}/{name}.yml" for locale in LOCALES for name in LOCALIZED_PROMPTS}
    found = {p.relative_to(LOCALIZED_ROOT).as_posix() for p in LOCALIZED_ROOT.rglob("*") if p.is_file()}
    assert found - expected == set(), sorted(found - expected)


@pytest.mark.parametrize("locale", LOCALES)
def test_locale_has_every_localized_prompt(locale: str) -> None:
    """The i18n lane can only write into a file that exists (a seed counts)."""
    missing = [name for name in LOCALIZED_PROMPTS if not (LOCALIZED_ROOT / locale / f"{name}.yml").is_file()]
    assert not missing, f"Locale '{locale}' is missing localized conscience prompts: {missing}"


def _untranslated(name: str, locale: str) -> bool:
    """Whether ``locale``'s copy of ``name`` still holds the English questions (the loader's own test)."""
    return prompt_loader._untranslated_copy(LOCALIZED_ROOT / locale / f"{name}.yml", EN_BASE / f"{name}.yml")


@pytest.mark.parametrize("name", LOCALIZED_PROMPTS)
def test_every_locale_copy_is_translated(name: str) -> None:
    """RED while any locale's copy is an English seed: those locales are served the English prompt (with the gap
    warning). It turns green when the i18n lane has translated every copy; nothing here needs editing then."""
    seeds = [locale for locale in LOCALES if _untranslated(name, locale)]
    assert seeds == [], f"{name}: {len(seeds)} of {len(LOCALES)} locale copies are untranslated: {seeds}"


def test_every_localized_conscience_prompt_parses_as_yaml() -> None:
    """Defends against translation work that introduces YAML syntax errors."""
    import yaml

    files = sorted(LOCALIZED_ROOT.glob("*/*.yml"))
    assert len(files) == len(LOCALES) * len(LOCALIZED_PROMPTS)
    for yml in files:
        try:
            data = yaml.safe_load(yml.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            pytest.fail(f"YAML parse error in {yml.relative_to(REPO_ROOT)}: {exc}")
        assert isinstance(data, dict), f"{yml} must be a YAML mapping"
        assert data.get("system_prompt"), f"{yml.relative_to(REPO_ROOT)} missing required 'system_prompt' key"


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
@pytest.mark.parametrize("name", sorted(UNIVERSAL_CONSCIENCE_PROMPTS))
def test_a_universal_prompt_is_the_one_base_file_for_every_locale_without_a_gap(
    name: str, locale: str, fresh_warnings: None, caplog: pytest.LogCaptureFixture
) -> None:
    english = ConsciencePromptLoader(prompts_dir=str(EN_BASE), language="en").load_prompts(name)
    with caplog.at_level(logging.WARNING, logger=prompt_loader.logger.name):
        prompts = ConsciencePromptLoader(prompts_dir=str(EN_BASE), language=locale).load_prompts(name)
    assert prompts.system_prompt
    assert prompts.served_language == "en"
    assert prompts.model_dump() == english.model_dump()
    assert _gap_warnings(caplog, name) == []


@pytest.mark.parametrize("locale", LOCALES)
@pytest.mark.parametrize("name", LOCALIZED_PROMPTS)
def test_a_localized_prompt_is_served_whole_in_one_language(
    name: str, locale: str, fresh_warnings: None, caplog: pytest.LogCaptureFixture
) -> None:
    """A translated copy is served as the locale's; an untranslated one never is: the whole English prompt is
    served instead, labelled en, with the gap warning (never silent, never mixed). Which case a locale is in is
    read from its copy, so this holds before and after the lane translates it."""
    english = ConsciencePromptLoader(prompts_dir=str(EN_BASE), language="en").load_prompts(name)
    with caplog.at_level(logging.WARNING, logger=prompt_loader.logger.name):
        prompts = ConsciencePromptLoader(prompts_dir=str(EN_BASE), language=locale).load_prompts(name)
    if _untranslated(name, locale):
        assert prompts.served_language == "en"
        assert prompts.model_dump() == english.model_dump()
        [message] = _gap_warnings(caplog, name)
        assert repr(locale) in message
    else:
        assert prompts.served_language == locale
        assert prompts.system_prompt != english.system_prompt and prompts.system_prompt_tail != english.system_prompt_tail
        assert _gap_warnings(caplog, name) == []


@pytest.mark.parametrize("name", sorted(UNIVERSAL_CONSCIENCE_PROMPTS))
def test_a_planted_locale_copy_of_a_universal_prompt_is_never_read(
    name: str, tmp_path: Path, fresh_warnings: None, caplog: pytest.LogCaptureFixture
) -> None:
    """One file for every locale: a fully translated copy, were one planted, would shadow it, so it is not read."""
    import shutil

    import yaml

    root = tmp_path / "prompts"
    (root / "localized" / "es").mkdir(parents=True)
    shutil.copy2(EN_BASE / f"{name}.yml", root / f"{name}.yml")
    planted = yaml.safe_load((EN_BASE / f"{name}.yml").read_text(encoding="utf-8"))
    for field in ("system_prompt", "pipeline_position", "system_prompt_tail"):
        planted[field] = f"PLANTADO {field}"
    (root / "localized" / "es" / f"{name}.yml").write_text(
        yaml.safe_dump(planted, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    assert not prompt_loader._untranslated_copy(root / "localized" / "es" / f"{name}.yml", root / f"{name}.yml")
    english = ConsciencePromptLoader(prompts_dir=str(root), language="en").load_prompts(name)
    with caplog.at_level(logging.WARNING, logger=prompt_loader.logger.name):
        prompts = ConsciencePromptLoader(prompts_dir=str(root), language="es").load_prompts(name)
    assert prompts.served_language == "en"
    assert prompts.model_dump() == english.model_dump()
    assert "PLANTADO" not in prompts.system_prompt
    assert _gap_warnings(caplog, name) == []


# ──────────────────────────────────────────────
# The localized path, on a made-up prompt (covered whatever state the shipped IRIS-F copies are in)
# ──────────────────────────────────────────────

_DEMO = "demo_conscience"
_DEMO_EN = {
    "version": "1.0",
    "description": "A made-up localized conscience prompt",
    "language": "en",
    "system_prompt": "You are IRIS-D. Read the draft.",
    "pipeline_position": "You run after action selection.",
    "system_prompt_tail": "Answer the two questions.",
    "user_prompt_template": "Draft: {text}",
}
_DEMO_ES = {
    **_DEMO_EN,
    "language": "es",
    "system_prompt": "Eres IRIS-D. Lee el borrador.",
    "pipeline_position": "Actúas después de la selección de acción.",
    "system_prompt_tail": "Responde a las dos preguntas.",
    "user_prompt_template": "Borrador: {text}",
}


def _demo_tree(root: Path, es_copy: dict[str, str] | None) -> Path:
    import yaml

    (root / "localized" / "es").mkdir(parents=True)
    (root / f"{_DEMO}.yml").write_text(yaml.safe_dump(_DEMO_EN, allow_unicode=True, sort_keys=False), encoding="utf-8")
    if es_copy is not None:
        (root / "localized" / "es" / f"{_DEMO}.yml").write_text(
            yaml.safe_dump(es_copy, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
    return root


def test_the_made_up_prompt_is_not_universal() -> None:
    assert _DEMO not in UNIVERSAL_CONSCIENCE_PROMPTS


def test_a_translated_copy_is_served_as_the_locales_own(
    tmp_path: Path, fresh_warnings: None, caplog: pytest.LogCaptureFixture
) -> None:
    root = _demo_tree(tmp_path / "prompts", _DEMO_ES)
    with caplog.at_level(logging.WARNING, logger=prompt_loader.logger.name):
        prompts = ConsciencePromptLoader(prompts_dir=str(root), language="es").load_prompts(_DEMO)
    assert prompts.served_language == "es"
    assert (prompts.system_prompt, prompts.system_prompt_tail) == (_DEMO_ES["system_prompt"], _DEMO_ES["system_prompt_tail"])
    assert _gap_warnings(caplog, _DEMO) == []


@pytest.mark.parametrize(
    "es_copy",
    [
        pytest.param(dict(_DEMO_EN), id="english-seed"),
        pytest.param({**_DEMO_ES, "system_prompt_tail": _DEMO_EN["system_prompt_tail"]}, id="half-landed-pair"),
        pytest.param(None, id="no-copy"),
    ],
)
def test_an_untranslated_copy_is_never_served_the_whole_english_prompt_is_with_the_gap_warning(
    es_copy: dict[str, str] | None, tmp_path: Path, fresh_warnings: None, caplog: pytest.LogCaptureFixture
) -> None:
    """Never silent, never mixed: a seed, a half-translated pair or a missing copy all serve English whole, labelled
    en, and warn once."""
    root = _demo_tree(tmp_path / "prompts", es_copy)
    with caplog.at_level(logging.WARNING, logger=prompt_loader.logger.name):
        loader = ConsciencePromptLoader(prompts_dir=str(root), language="es")
        prompts = loader.load_prompts(_DEMO)
        ConsciencePromptLoader(prompts_dir=str(root), language="es").load_prompts(_DEMO)  # a second loader: no repeat
    assert prompts.served_language == "en"
    assert (prompts.system_prompt, prompts.system_prompt_tail) == (_DEMO_EN["system_prompt"], _DEMO_EN["system_prompt_tail"])
    [message] = _gap_warnings(caplog, _DEMO)
    assert repr("es") in message
