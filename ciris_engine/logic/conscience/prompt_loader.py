"""
Prompt Loader for Conscience Systems

This module provides functionality to load conscience prompts from YAML files,
separating prompt content from business logic for better maintainability.

Supports localized prompts by checking for language-specific versions in
prompts/localized/{lang}/ directories.
"""

import logging
import re
from pathlib import Path
from typing import Optional, Set, Tuple

import yaml
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


def _sanitize_for_log(value: str, max_length: int = 50) -> str:
    """Sanitize user input for safe logging.

    Prevents log injection attacks by:
    - Removing newlines and control characters
    - Truncating to max_length
    - Replacing non-printable characters
    """
    if not isinstance(value, str):
        value = str(value)
    # Remove control characters (includes \r=0x0d, \n=0x0a in 0x00-0x1f range)
    sanitized = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", value)
    # Truncate
    if len(sanitized) > max_length:
        sanitized = sanitized[:max_length] + "..."
    return sanitized


# Default language for prompts
DEFAULT_LANGUAGE = "en"


class ConsciencePrompts(BaseModel):
    """Container for conscience prompt data."""

    version: str = Field(default="1.0")
    description: str = Field(default="")
    language: str = Field(default="en")
    system_prompt: str = Field(default="")
    # #1366 item 12 — where the conscience sits and what it cannot see: a STRUCTURAL field, emitted as its own
    # `pipeline_position` segment between `system_prompt` and `system_prompt_tail` (the bytes the one
    # system_prompt field rendered before). A locale without its own copy gets the English one.
    pipeline_position: Optional[str] = Field(default=None)
    system_prompt_tail: str = Field(default="")
    user_prompt_template: str = Field(default="")
    user_prompt_with_image_template: str = Field(default="")
    # The locale of the file actually served, after any fallback to English (the manifest's locale record).
    served_language: Optional[str] = Field(default=None)
    # The system prompt is deliberately multilingual (one polyglot prompt for every locale): its locale is "mul",
    # never a fallback. Set by the prompt file's own `polyglot_system_prompt: true`.
    polyglot_system_prompt: bool = Field(default=False)


#: Conscience prompts that are ONE file for every locale, by design (FSD/CONSCIENCE_THREE_SHARDS.md): IRIS-V's
#: polyglot prompt, IRIS-G's engine text (it compares a signed rule and the record with the draft), and IRIS-F's
#: (it compares the draft with the request; its wording is RATCHET's, locked, and it is a judge like the other
#: two, so since 2026-12-04 it is engine text in English for every locale). No conscience prompt is localized.
UNIVERSAL_CONSCIENCE_PROMPTS = frozenset(
    {"voice_conscience", "governance_rule_conscience", "governance_record_conscience", "fidelity_conscience"}
)
_WARNED_FALLBACKS: Set[Tuple[str, str]] = set()

#: The fields that carry a conscience's questions. A locale copy that still holds the English text of one of them is
#: the i18n lane's seed or a half-landed pair (header translated, questions not): served, it would mix languages
#: inside one prompt. Such a copy counts as no copy: the whole English prompt is served, with the gap warning.
_QUESTION_FIELDS = ("system_prompt", "system_prompt_tail")


def _untranslated_copy(localized: Path, base: Path) -> bool:
    try:
        loc = yaml.safe_load(localized.read_text(encoding="utf-8")) or {}
        eng = yaml.safe_load(base.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return False
    return any(isinstance(eng.get(f), str) and eng[f].strip() and loc.get(f) == eng[f] for f in _QUESTION_FIELDS)


class ConsciencePromptLoader:
    """Loads and manages conscience prompts from YAML files.

    Supports localized prompts by checking for language-specific versions.
    """

    def __init__(self, prompts_dir: Optional[str] = None, language: str = DEFAULT_LANGUAGE):
        """
        Initialize the prompt loader.

        Args:
            prompts_dir: Optional custom prompts directory path.
                        If None, uses the default prompts/ directory relative to this file.
            language: ISO 639-1 language code (e.g., 'en', 'am', 'es').
                     If localized version exists, it will be used; otherwise falls back to English.
        """
        if prompts_dir is None:
            self.prompts_dir = Path(__file__).parent / "prompts"
        else:
            self.prompts_dir = Path(prompts_dir)

        self.language = language
        self.localized_dir = self.prompts_dir / "localized" / language
        self._cache: dict[str, ConsciencePrompts] = {}

        if not self.prompts_dir.exists():
            logger.warning(f"Conscience prompts directory does not exist: {self.prompts_dir}")

    def set_language(self, language: str) -> None:
        """Update the language for prompt loading.

        Args:
            language: ISO 639-1 language code
        """
        if language != self.language:
            self.language = language
            self.localized_dir = self.prompts_dir / "localized" / language
            self._cache.clear()  # Clear cache when language changes
            logger.debug(f"Conscience prompt language set to: {language}")

    def load_prompts(self, conscience_type: str) -> ConsciencePrompts:
        """
        Load prompts for a specific conscience type from YAML file.

        Checks for localized version first if language is not English.
        Falls back to English version if localized version not found.

        Args:
            conscience_type: Name of the conscience prompt (e.g., 'voice_conscience', 'fidelity_conscience')

        Returns:
            ConsciencePrompts containing the prompt data

        Raises:
            FileNotFoundError: If the prompt file doesn't exist
        """
        cache_key = f"{self.language}:{conscience_type}"
        if cache_key in self._cache:
            return self._cache[cache_key]

        template_path = None

        # Try localized version first if not English
        # A universal prompt is one file for every locale: a locale copy, were one planted, is never read.
        if (
            self.language != DEFAULT_LANGUAGE
            and conscience_type not in UNIVERSAL_CONSCIENCE_PROMPTS
            and self.localized_dir.exists()
        ):
            localized_path = self.localized_dir / f"{conscience_type}.yml"
            if localized_path.exists() and not _untranslated_copy(localized_path, self.prompts_dir / localized_path.name):
                template_path = localized_path
                logger.debug(f"Using localized conscience prompt: {localized_path}")

        # Fall back to default (English) version
        if template_path is None:
            template_path = self.prompts_dir / f"{conscience_type}.yml"
            if self.language != DEFAULT_LANGUAGE:
                # R3 — no silent locale fallback under an active manifest: without
                # the guard a conscience prompt with no locale copy runs as the
                # original CIRIS English text in every arm of that locale.
                #
                # A manifest that overrides EVERY text field of this conscience
                # is the remedy the message below names: the base file is then
                # only the skeleton the overrides fill (they are applied further
                # down), and no CIRIS text of its own reaches the arm. Before this
                # check the guard raised regardless, the executor skipped the
                # conscience on the error, and every non-English research arm ran
                # with no optimization veto at all (2.16 battery, 2026-10-15).
                from ciris_engine.logic.utils.research_overrides import (
                    conscience_fully_overridden,
                    get_active_overrides,
                )

                if get_active_overrides() is not None and not conscience_fully_overridden(conscience_type):
                    raise RuntimeError(
                        f"research overrides active: no localized conscience prompt "
                        f"{conscience_type}.yml for language {self.language!r} "
                        f"({self.localized_dir}). Falling back to the English CIRIS base "
                        f"would put the original CIRIS conscience prompt into a research "
                        f"arm. Provide the localized file or override "
                        f"'{conscience_type}.*' in the manifest."
                    )
                if conscience_type in UNIVERSAL_CONSCIENCE_PROMPTS:
                    logger.debug(f"{conscience_type} is one prompt for every locale: {template_path}")
                elif (self.language, conscience_type) not in _WARNED_FALLBACKS:
                    # Never silent: a locale served the English text of a prompt meant to be localized is a gap
                    # someone must close (the i18n lane), not a default.
                    _WARNED_FALLBACKS.add((self.language, conscience_type))
                    logger.warning(
                        f"[CONSCIENCE_LOCALE_GAP] no translated {self.language!r} copy of {conscience_type}.yml: serving the "
                        f"English prompt ({template_path}) until the i18n lane translates it"
                    )

        if not template_path.exists():
            raise FileNotFoundError(f"Conscience prompt file not found: {template_path}")

        try:
            with open(template_path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f)

            if not isinstance(data, dict):
                raise ValueError(f"Invalid prompt format in {template_path}: expected dict")

            prompts = ConsciencePrompts(
                version=data.get("version", "1.0"),
                description=data.get("description", ""),
                language=data.get("language", self.language),
                system_prompt=data.get("system_prompt", ""),
                pipeline_position=data.get("pipeline_position"),
                system_prompt_tail=data.get("system_prompt_tail", ""),
                user_prompt_template=data.get("user_prompt_template", ""),
                user_prompt_with_image_template=data.get("user_prompt_with_image_template", ""),
                served_language=self.language if template_path.parent == self.localized_dir else DEFAULT_LANGUAGE,
                polyglot_system_prompt=bool(data.get("polyglot_system_prompt", False)),
            )

            # conscience_prompt namespace. No state constructed unless the
            # research gate is fully open.
            from ciris_engine.logic.utils.research_overrides import get_active_overrides

            manifest = get_active_overrides()
            if manifest is not None:
                applied = []
                for key, value in manifest.overrides.conscience_prompt.items():
                    name, _, field = key.partition(".")
                    if name != conscience_type:
                        continue
                    setattr(prompts, field, value)
                    applied.append(field)
                # #1366 item 12: a replaced system_prompt also replaces the fields split out of it (empty).
                from ciris_engine.logic.utils.research_overrides import implied_blank_fields

                for field in sorted(implied_blank_fields("conscience_prompt", conscience_type, set(applied))):
                    setattr(prompts, field, "")
                    applied.append(field)
                if applied:
                    # Replaced fields are not the file's text: no served locale, and a replaced system prompt is
                    # no longer the polyglot one.
                    prompts.served_language = None
                    if "system_prompt" in applied:
                        prompts.polyglot_system_prompt = False
                    logger.warning(
                        "[RESEARCH-OVERRIDES] conscience %s: replaced %s",
                        conscience_type,
                        sorted(applied),
                    )

            self._cache[cache_key] = prompts
            logger.debug(f"Loaded conscience prompts: {conscience_type}")
            return prompts

        except yaml.YAMLError as e:
            logger.error(f"Failed to parse YAML prompt {template_path}: {e}")
            raise
        except Exception as e:
            logger.error(f"Failed to load conscience prompts {template_path}: {e}")
            raise

    def get_system_prompt(self, conscience_type: str) -> str:
        """Get the system prompt for a conscience type: its parts (:meth:`get_system_prompt_parts`) joined."""
        return "\n\n".join(part for part in self.get_system_prompt_parts(conscience_type) if part)

    def get_system_prompt_parts(self, conscience_type: str) -> Tuple[str, str, str]:
        """``(system_prompt, pipeline_position, system_prompt_tail)`` for a conscience type (#1366 item 12).

        The pipeline position is read from the conscience's own prompt file (no agent template reaches it); a
        locale whose copy lacks it gets the English paragraph, so every language carries the segment.
        """
        prompts = self.load_prompts(conscience_type)
        position = prompts.pipeline_position
        # None: the locale's copy has no such field. "" (a research manifest replaced system_prompt) is an answer.
        if position is None and self.language != DEFAULT_LANGUAGE:
            english = ConsciencePromptLoader(prompts_dir=str(self.prompts_dir), language=DEFAULT_LANGUAGE)
            position = english.load_prompts(conscience_type).pipeline_position
        return prompts.system_prompt, position or "", prompts.system_prompt_tail

    def prompt_locales(self, conscience_type: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """Locales of ``(system prompt, pipeline position, user template)`` as served (``mul`` for a polyglot one).

        The pipeline position is English when the locale's copy lacks it (``get_system_prompt_parts``).
        """
        prompts = self.load_prompts(conscience_type)
        served = prompts.served_language  # None: a research manifest replaced fields, locale unknown
        system = "mul" if prompts.polyglot_system_prompt else served
        position = served if prompts.pipeline_position is not None else DEFAULT_LANGUAGE
        return system, position, served

    def get_user_prompt(self, conscience_type: str, image_context: Optional[str] = None, **kwargs: str) -> str:
        """Build user prompt from template with optional image context.

        Args:
            conscience_type: Type of conscience (e.g., 'voice_conscience')
            image_context: Optional image context metadata
            **kwargs: Variables to substitute in the template (e.g., text, action_description)

        Returns:
            Formatted user prompt string
        """
        prompts = self.load_prompts(conscience_type)

        if image_context:
            template = prompts.user_prompt_with_image_template or prompts.user_prompt_template
            kwargs["image_context"] = image_context
        else:
            template = prompts.user_prompt_template

        try:
            from ciris_engine.logic.dma.prompt_loader import safe_format

            return safe_format(template, source=f"conscience.{conscience_type}[{self.language}]", **kwargs)
        except KeyError as e:
            logger.warning(f"Missing template variable {e} in {conscience_type}")
            return template


# Per-language loader cache. Each language gets its own independent loader so
# concurrent thoughts in different languages never trample each other's state.
# The previous singleton + mutable-language design caused a real production bug:
# the first thought that ran (whatever language CIRIS_PREFERRED_LANGUAGE held)
# locked the loader, and every subsequent thought — regardless of its actual
# user — was evaluated with that language's conscience prompts. For a Spanish
# user whose response was being judged with Amharic instructions, the LLM
# judge over-scored entropy and forced spurious PONDERs.
_loader_cache: dict[str, ConsciencePromptLoader] = {}


def get_conscience_prompt_loader(language: Optional[str] = None) -> ConsciencePromptLoader:
    """Get a conscience prompt loader for the requested language.

    Returns a per-language loader (cached). The agent should always pass the
    language of the THOUGHT/USER being evaluated — not rely on a global env
    var — so multilingual deployments grade each thought in its own language.

    Args:
        language: Optional ISO 639-1 language code. If None, falls back to
            the env var via get_preferred_language() — but callers should
            normally pass an explicit language derived from the user profile.

    Returns:
        ConsciencePromptLoader instance for the requested language.
    """
    if language is None:
        try:
            from ciris_engine.logic.utils.localization import get_preferred_language

            language = get_preferred_language()
        except ImportError:
            language = DEFAULT_LANGUAGE

    loader = _loader_cache.get(language)
    if loader is None:
        loader = ConsciencePromptLoader(language=language)
        _loader_cache[language] = loader
        logger.info(f"Conscience prompt loader created for language: {_sanitize_for_log(language)}")
    return loader


def set_conscience_prompt_language(language: str) -> None:
    """Apply a language change by dropping the cached conscience prompt loaders.

    Loaders are cached per-language in _loader_cache and each caches the
    ConsciencePrompts it has parsed. On a deployment language change
    (sync_language_preference) those caches must be invalidated so the next
    get_conscience_prompt_loader() rebuilds for the new language. Previously
    a no-op — a mid-run language change never reached conscience prompts.
    """
    _loader_cache.clear()
    logger.info(
        f"set_conscience_prompt_language({_sanitize_for_log(language)}): cleared "
        "conscience prompt loader cache — prompts will rebuild for the new language"
    )
