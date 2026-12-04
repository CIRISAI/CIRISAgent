"""
Prompt Loader for DMA Systems

This module provides functionality to load prompts from YAML files,
separating prompt content from business logic for better maintainability.

Supports localized prompts by checking for language-specific versions in
prompts/localized/{lang}/ directories.
"""

import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import yaml

from ciris_engine.schemas.dma.prompts import PromptCollection

logger = logging.getLogger(__name__)


def _sanitize_for_log(value: str, max_length: int = 20) -> str:
    """Sanitize a value for safe inclusion in log messages."""
    sanitized = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", value)
    return sanitized[:max_length] + "..." if len(sanitized) > max_length else sanitized


# Default language for prompts
DEFAULT_LANGUAGE = "en"

# Polyglot block substitution: {{POLYGLOT_<NAME>}} on its own line is replaced
# at load time with the contents of data/localized/polyglot/<name_lowercase>.txt.
# The placeholder's leading indent is re-applied to every polyglot line so the
# substituted block stays inside its YAML block-scalar. See
# ciris_engine/data/localized/polyglot/CLAUDE.md for the polyglot doctrine.
POLYGLOT_PATTERN = re.compile(r"^(?P<indent>[ \t]*)\{\{POLYGLOT_(?P<name>[A-Z0-9_]+)\}\}[ \t]*$", re.MULTILINE)
POLYGLOT_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "localized" / "polyglot"

#: DMA prompts that are ONE file for every locale, and the locale that file is recorded as (Eric, 2026-12-04:
#: "PDMA universal IDMA english only ... drafter and second passes localized").
#:   pdma_ethical  "mul": it weighs against the ethics text, and its framing is the polyglot block
#:                 ({{POLYGLOT_PDMA_FRAMING}}), woven from many languages and loaded for every locale.
#:   idma          "en": it reads the signed rules, the verified sender and the record, which are engine text in
#:                 English for every locale, as IRIS-G does.
#: A per-locale copy would shadow the one file (data/localized/polyglot/CLAUDE.md section 6), so none exists and
#: none is read. Every other DMA prompt is localized.
UNIVERSAL_DMA_PROMPTS: Dict[str, str] = {
    "pdma_ethical": "mul",
    "idma": "en",
    # CSDMA and DSDMA are not called (PDMA weighs realism and scope). Their English files stay with the evaluator
    # classes; the 56 locale copies were removed 2026-12-04 (Eric: "clean up all leftovers, they are saved in git
    # history"), so there is one file each and nothing for the translation lane to keep in step.
    "csdma_common_sense": "en",
    "dsdma_base": "en",
}

# Detects identifier-style placeholders that survived `.format()` — i.e. the
# template referenced a variable that was never passed to format(). Identifier-
# only intentionally: matches `{user_id}` and `{full_context_str}` but NOT JSON
# examples like `{"key": "val"}`, action-verb sets like `{speak, defer}`, or
# numeric values like `{0.5}`. Any match is a real bug, not a false positive.
UNEXPANDED_PLACEHOLDER_PATTERN = re.compile(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}")


def safe_format(template: str, *, source: str, **kwargs: Any) -> str:
    """`.format(**kwargs)` with a post-pass that catches unexpanded placeholders.

    An unexpanded `{identifier}` in the rendered string means the template
    references a variable that was not passed — usually a stale field name
    after a schema reshape, a typo in the YAML, or a missing kwarg at the
    call site. The LLM would silently receive a malformed prompt with literal
    placeholder tokens; output quality degrades without any error signal.

    Behaviour:
      - PRODUCTION (default): leftovers logged at WARNING with `source` so
        ops can see which template/locale leaked which identifier.
      - STRICT (env `CIRIS_STRICT_PROMPT_FORMAT=1`): leftovers raise
        `ValueError` so test suites turn this into a hard failure.

    Args:
        template: The template string (typically loaded from a YAML field).
        source: Human-readable provenance for diagnostics (e.g.
            "pdma_ethical.system_guidance_header[en]"). Surfaces in both
            the warning log and the strict-mode exception message.
        **kwargs: Variables passed through to `str.format`.

    Returns:
        The formatted string. In production, returns even if leftovers
        exist (warning logged); in strict mode, raises before returning.

    Raises:
        ValueError: in strict mode if any unexpanded placeholders survive.
        KeyError: if `template.format(**kwargs)` itself raises (the
            "missing kwarg" failure mode is loud — this guard catches the
            silent "stale field name" mode where the kwarg simply isn't in
            kwargs but the template still references it via .format()'s
            permissive double-brace escape mishandling, etc.).
    """
    rendered = template.format(**kwargs)
    leftovers = sorted(set(UNEXPANDED_PLACEHOLDER_PATTERN.findall(rendered)))
    if leftovers:
        msg = (
            f"[PROMPT-FORMAT] Unexpanded placeholders in {source}: {leftovers}. "
            f"Template references variable(s) not passed to .format(). Likely "
            f"causes: stale field name after schema reshape, typo in YAML, or "
            f"missing kwarg at the call site."
        )
        if os.environ.get("CIRIS_STRICT_PROMPT_FORMAT", "").lower() in ("1", "true", "yes"):
            raise ValueError(msg)
        logger.warning(msg)
    return rendered


def _apply_research_overrides(template_name: str, collection: PromptCollection) -> PromptCollection:
    """Overlay the manifest's `dma_prompt` namespace onto a parsed collection.

    No-op (and constructs no state) unless the research gate is fully open.
    Fails loudly rather than partially: a manifest key naming a field the base
    template does not define is rejected at manifest load (R1), so anything
    reaching here must resolve.
    """
    from ciris_engine.logic.utils.research_overrides import get_active_overrides

    manifest = get_active_overrides()
    if manifest is None:
        return collection

    applied = []
    for key, value in manifest.overrides.dma_prompt.items():
        name, _, field = key.partition(".")
        if name != template_name:
            continue
        if hasattr(collection, field):
            setattr(collection, field, value)
        else:
            # #995 P1-6 — a live YAML key that is not a declared
            # PromptCollection field. `load_prompt_template` routes unknown keys
            # into `custom_prompts`, and `get_prompt()` reads that bucket, so
            # such a field DOES reach a prompt: `dsaspdma.taxonomy_text` is
            # 3,273 B of rights/needs deferral taxonomy steering DEFER
            # classification, and `tsaspdma.tool_correction_section` is 899 B
            # localized in 28 bundles.
            #
            # This used to raise. Raising made the key uncoverable rather than
            # wrong — the operator could not override operative doctrine at all.
            # Writing into the same bucket the loader and reader already use
            # makes every live field overridable without a schema entry per key,
            # which is the structural fix; R1 still rejects keys outside the
            # scanned key space, so a genuinely bogus key is refused at load.
            collection.custom_prompts[field] = value
        applied.append(field)
    # #1366 item 12: a replaced host also replaces the fields split out of it (rendered empty, never CIRIS text).
    from ciris_engine.logic.utils.research_overrides import implied_blank_fields

    for field in sorted(implied_blank_fields("dma_prompt", template_name, set(applied))):
        # Unconditionally: a locale copy without the field (None) would otherwise fall back to the English one.
        setattr(collection, field, "")
        applied.append(field)

    if applied:
        # Replaced fields are not the file's text, so the collection no longer has one served locale.
        collection.served_language = None
        logger.warning(
            "[RESEARCH-OVERRIDES] DMA template %s: replaced %s",
            template_name,
            sorted(applied),
        )
    return collection


def apply_research_overrides_to_mapping(template_name: str, prompts: Dict[str, Any]) -> Dict[str, Any]:
    """Overlay the ``dma_prompt`` namespace onto a RAW YAML MAPPING (#989).

    ``BaseDMA._load_prompts`` reads prompt YAML with ``yaml.safe_load`` and
    keeps a plain dict on ``self.prompts`` — it never constructs a
    ``PromptCollection``, so :func:`_apply_research_overrides` (which
    ``setattr``s onto a model) could not serve it. That mismatch, not a policy
    decision, is why thirteen fields were override-immune while the loader
    logged successful replacements for their siblings.

    Same manifest, same keys, same fail-loud posture; only the container
    differs. Returns the mapping unchanged when the research gate is closed,
    so production composition is byte-identical.
    """
    from ciris_engine.logic.utils.research_overrides import get_active_overrides

    manifest = get_active_overrides()
    if manifest is None:
        return prompts

    applied = []
    for key, value in manifest.overrides.dma_prompt.items():
        name, _, field = key.partition(".")
        if name != template_name:
            continue
        # No hasattr() guard here: a raw mapping has no schema to check
        # against, and R1 already rejected at manifest load any key whose
        # field the base template does not define. Silently creating an
        # unknown key would be the same lie in the other direction.
        prompts[field] = value
        applied.append(field)
    # #1366 item 12: a replaced host also replaces the fields split out of it (rendered empty, never CIRIS text).
    from ciris_engine.logic.utils.research_overrides import implied_blank_fields

    for field in sorted(implied_blank_fields("dma_prompt", template_name, set(applied))):
        if field in prompts:
            prompts[field] = ""
            applied.append(field)

    if applied:
        logger.warning(
            "[RESEARCH-OVERRIDES] DMA mapping %s: replaced %s",
            template_name,
            sorted(applied),
        )
    return prompts


#: Parsed template YAML by (path, mtime_ns, size); see DMAPromptLoader._read_template_data.
#: Bounded by the number of template files (an edited file adds one entry).
_TEMPLATE_DATA_CACHE: Dict[Tuple[str, int, int], Dict[str, Any]] = {}

#: libyaml's safe loader when PyYAML was built with it (the manylinux wheels are);
#: same safe-load semantics, several times faster than the pure-Python loader.
_YAML_SAFE_LOADER: Any = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


class DMAPromptLoader:
    """Loads and manages DMA prompts from YAML files.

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
            # Default to prompts/ directory in same location as this file
            self.prompts_dir = Path(__file__).parent / "prompts"
        else:
            self.prompts_dir = Path(prompts_dir)

        self.language = language
        self.localized_dir = self.prompts_dir / "localized" / language

        if not self.prompts_dir.exists():
            logger.warning(f"Prompts directory does not exist: {self.prompts_dir}")

    def set_language(self, language: str) -> None:
        """Update the language for prompt loading.

        Args:
            language: ISO 639-1 language code
        """
        self.language = language
        self.localized_dir = self.prompts_dir / "localized" / language
        logger.debug(f"DMA prompt language set to: {_sanitize_for_log(language)}")

    def _normalize_accord_mode(self, value: Any) -> str:
        """Normalize accord_header value to accord_mode string.

        Handles legacy boolean values and string modes:
        - True (bool) -> 'full'
        - False (bool) -> 'none'
        - 'full', 'compressed', 'none' (str) -> as-is
        - None -> 'full' (default)
        """
        if value is None:
            return "full"
        if isinstance(value, bool):
            return "full" if value else "none"
        str_value = str(value).lower()
        if str_value in ("true", "1", "yes"):
            return "full"
        if str_value in ("false", "0", "no"):
            return "none"
        if str_value in ("full", "compressed", "none"):
            return str_value
        # Default to full for unknown values
        return "full"

    def _substitute_polyglot_blocks(self, raw_content: str, template_path: Path) -> str:
        """Substitute ``{{POLYGLOT_<NAME>}}`` placeholders before YAML parsing.

        Each placeholder must occupy its own line. The placeholder's leading
        indent is re-applied to every non-empty line of the polyglot content
        so the substituted block stays inside its YAML block-scalar. Empty
        polyglot lines are emitted truly empty (matching YAML convention for
        blank lines inside a ``|`` scalar).
        """

        from ciris_engine.logic.utils.research_overrides import override_corpus

        def _replace(m: "re.Match[str]") -> str:
            indent = m.group("indent")
            name = m.group("name")

            # corpus namespace: polyglot.<name>. Substituted in-memory at the
            # loader boundary — never by writing to ciris_engine/data/, so the
            # production hash-pinned integrity guarantee stays intact.
            research_block = override_corpus(f"polyglot.{name.lower()}")
            if research_block is not None:
                logger.warning("[RESEARCH-OVERRIDES] polyglot block %s replaced in-memory", name.lower())
                return "\n".join(f"{indent}{ln}" if ln else "" for ln in research_block.rstrip("\n").split("\n"))

            polyglot_path = POLYGLOT_DIR / f"{name.lower()}.txt"
            if not polyglot_path.exists():
                logger.error(
                    f"[DMA-PROMPT] Polyglot block not found: {polyglot_path} " f"(referenced from {template_path})"
                )
                raise FileNotFoundError(f"Polyglot block {{{{POLYGLOT_{name}}}}} not found at {polyglot_path}")
            block_text = polyglot_path.read_text(encoding="utf-8").rstrip("\n")
            indented = "\n".join(f"{indent}{ln}" if ln else "" for ln in block_text.split("\n"))
            logger.debug(
                f"[DMA-PROMPT] Substituted {{{{POLYGLOT_{name}}}}} " f"({len(block_text)} chars) from {polyglot_path}"
            )
            return indented

        return POLYGLOT_PATTERN.sub(_replace, raw_content)

    def _read_template_data(self, template_name: str, template_path: Path) -> Dict[str, Any]:
        """The template's parsed YAML, read from disk once per file version.

        Every DMA call loads its template, and a thought makes about ten: with
        the file re-read, polyglot blocks re-substituted and the YAML re-parsed
        by the pure-Python loader each time, this was ~20% of the event loop's
        time under a burst. The parse is cached per (path, mtime, size), so an
        edited file is picked up on its next load. Research overrides can
        replace polyglot blocks in-memory, so nothing is cached while a
        research manifest is active. Callers only read the returned mapping.
        """
        from ciris_engine.logic.utils.research_overrides import get_active_overrides

        stat = template_path.stat()
        key = (str(template_path), stat.st_mtime_ns, stat.st_size)
        cacheable = get_active_overrides() is None
        if cacheable:
            cached = _TEMPLATE_DATA_CACHE.get(key)
            if cached is not None:
                return cached

        logger.info(f"[DMA-PROMPT] Loading template from: {template_path}")
        with open(template_path, "r", encoding="utf-8") as f:
            raw_content = f.read()
        logger.info(f"[DMA-PROMPT] Read {len(raw_content)} chars from {template_name}.yml")
        raw_content = self._substitute_polyglot_blocks(raw_content, template_path)
        template_data = yaml.load(raw_content, Loader=_YAML_SAFE_LOADER)

        if not isinstance(template_data, dict):
            logger.error(f"[DMA-PROMPT] Invalid template format: expected dict, got {type(template_data)}")
            raise ValueError(f"Invalid template format in {template_path}: expected dict, got {type(template_data)}")

        logger.info(f"[DMA-PROMPT] Parsed template {template_name}: keys={list(template_data.keys())}")
        if cacheable:
            _TEMPLATE_DATA_CACHE[key] = template_data
        return template_data

    def load_prompt_template(self, template_name: str) -> PromptCollection:
        """
        Load a prompt template from a YAML file.

        Checks for localized version first if language is not English.
        Falls back to English version if localized version not found.

        Args:
            template_name: Name of the template file (without .yml extension)

        Returns:
            PromptCollection containing the prompt template data

        Raises:
            FileNotFoundError: If the template file doesn't exist
            yaml.YAMLError: If the YAML file is malformed
        """
        template_path = None
        universal_locale = UNIVERSAL_DMA_PROMPTS.get(template_name)
        if universal_locale is not None:
            # One file for every locale: no localized copy is looked for, and this is not a fallback.
            template_path = self.prompts_dir / f"{template_name}.yml"

        # Try localized version first if not English
        if template_path is None and self.language != DEFAULT_LANGUAGE and self.localized_dir.exists():
            localized_path = self.localized_dir / f"{template_name}.yml"
            if localized_path.exists():
                template_path = localized_path
                logger.debug(f"Using localized prompt template: {localized_path}")

        # Fall back to default (English) version
        if template_path is None:
            template_path = self.prompts_dir / f"{template_name}.yml"
            if self.language != DEFAULT_LANGUAGE:
                # R3 — no silent locale fallback under an active manifest. This
                # fallback is a `debug` log in production; in a research arm it
                # means a locale missing one YAML silently serves the original
                # CIRIS English prompt, so the arm contains exactly what it was
                # built to exclude.
                from ciris_engine.logic.utils.research_overrides import get_active_overrides

                if get_active_overrides() is not None:
                    raise RuntimeError(
                        f"research overrides active: no localized DMA prompt "
                        f"{template_name}.yml for language {self.language!r} "
                        f"({self.localized_dir}). Falling back to the English CIRIS base "
                        f"would put the original CIRIS prompt into a research arm. "
                        f"Provide the localized template or override "
                        f"'{template_name}.*' in the manifest."
                    )
                logger.debug(f"Localized prompt not found for {self.language}, using English: {template_path}")

        if not template_path.exists():
            logger.error(f"[DMA-PROMPT] Template file NOT FOUND: {template_path}")
            raise FileNotFoundError(f"Prompt template not found: {template_path}")

        try:
            template_data = self._read_template_data(template_name, template_path)

            # Convert dict to PromptCollection
            # Populate every string field the schema declares, DERIVED from the
            # model rather than hand-enumerated.
            #
            # This used to list all 26 fields by name, which meant a NEW schema
            # field was populated nowhere: the constructor did not set it, and the
            # custom_prompts fallback below explicitly skips anything already in
            # model_fields. So declaring a field for a working YAML key silently
            # blanked that block — no error, no warning, the prompt just lost a
            # section. Two lists that had to agree, nothing keeping them in sync,
            # and silence when they drifted.
            _special = {"component_name", "description", "version", "accord_mode",
                        "supports_agent_modes", "agent_variations", "custom_prompts"}
            declared_strings = {
                key: value
                for key, value in template_data.items()
                if key in PromptCollection.model_fields
                and key not in _special
                and isinstance(value, str)
            }
            prompt_collection = PromptCollection(
                component_name=template_name,
                description=template_data.get("description", f"Prompts for {template_name}"),
                version=template_data.get("version", "1.0"),
                accord_mode=self._normalize_accord_mode(template_data.get("accord_header", "full")),
                supports_agent_modes=bool(template_data.get("supports_agent_modes", True)),
                **declared_strings,
            )

            # Add any agent-specific variations
            for key, value in template_data.items():
                if "_mode_" in key and isinstance(value, str):
                    prompt_collection.agent_variations[key] = value
                elif key not in PromptCollection.model_fields and isinstance(value, str):
                    prompt_collection.custom_prompts[key] = value

            # The locale of the file read; _apply_research_overrides clears it when it replaces any field.
            prompt_collection.served_language = universal_locale or (
                self.language if template_path.parent == self.localized_dir else DEFAULT_LANGUAGE
            )
            return _apply_research_overrides(template_name, prompt_collection)

        except yaml.YAMLError as e:
            logger.error(f"Failed to parse YAML template {template_path}: {e}")
            raise
        except Exception as e:
            logger.error(f"Failed to load template {template_path}: {e}")
            raise

    def pipeline_position(self, template_name: str) -> str:
        """The paragraph alone (see :meth:`pipeline_position_served`)."""
        return self.pipeline_position_served(template_name)[0]

    def pipeline_position_served(self, template_name: str) -> Tuple[str, Optional[str]]:
        """The stage's pipeline-position paragraph (#1366 item 12), read from the ENGINE template.

        Never from an agent template's overrides: callers pass the loader's own collection, which no
        ``*_overrides`` key reaches (a research manifest still can: ``load_prompt_template`` applies it). A
        locale whose copy lacks the field gets the English one, so the segment is present in every language.
        """
        collection = self.load_prompt_template(template_name)
        text, locale = collection.pipeline_position, collection.served_language
        # None: the locale's copy has no such field. "" (a research manifest replaced the field it was split out
        # of) is an answer, not an absence: no fallback.
        if text is None and self.language != DEFAULT_LANGUAGE:
            english = DMAPromptLoader(prompts_dir=str(self.prompts_dir), language=DEFAULT_LANGUAGE)
            fallback = english.load_prompt_template(template_name)
            text, locale = fallback.pipeline_position, fallback.served_language
        return text or "", locale

    def _position_of(self, template_data: PromptCollection) -> str:
        """``template_data``'s own paragraph, else the engine one for its component (English fallback)."""
        if template_data.pipeline_position is not None:
            return template_data.pipeline_position
        try:
            return self.pipeline_position(template_data.component_name)
        except FileNotFoundError:
            return ""

    def get_system_message(self, template_data: PromptCollection, **kwargs: Any) -> str:
        """
        Build a system message from template data and variables.

        ``pipeline_position`` (#1366 item 12), when passed, is the paragraph's text (the assembler hands a
        sentinel here to locate its segment); otherwise it is read from the template. It is placed right after
        ``system_guidance_header`` and followed by ``system_guidance_header_tail``: a structural slot, so the
        segment never depends on the paragraph's (translatable) wording.

        Args:
            template_data: The loaded template data
            **kwargs: Variables to substitute in the template

        Returns:
            Formatted system message string
        """
        system_parts = []
        component = getattr(template_data, "component_name", "unknown")
        lang = self.language
        position = kwargs.pop("pipeline_position", None)
        if position is None:
            position = self._position_of(template_data)

        # Add main system guidance header
        if template_data.system_guidance_header:
            system_parts.append(
                safe_format(
                    template_data.system_guidance_header,
                    source=f"{component}.system_guidance_header[{lang}]",
                    **kwargs,
                )
            )

        # The pipeline position, then the rest of the header (#1366 item 12). The paragraph has no slots, so it
        # takes none of the caller's values; it goes through safe_format for its own provenance tag (the
        # compose dump's block boundary).
        if position:
            system_parts.append(safe_format(position, source=f"{component}.pipeline_position[{lang}]"))
        if template_data.system_guidance_header_tail:
            system_parts.append(
                safe_format(
                    template_data.system_guidance_header_tail,
                    source=f"{component}.system_guidance_header_tail[{lang}]",
                    **kwargs,
                )
            )

        # Add domain principles if present
        if template_data.domain_principles:
            system_parts.append(
                safe_format(
                    template_data.domain_principles,
                    source=f"{component}.domain_principles[{lang}]",
                    **kwargs,
                )
            )

        # Add evaluation steps if present
        if template_data.evaluation_steps:
            system_parts.append(
                safe_format(
                    template_data.evaluation_steps,
                    source=f"{component}.evaluation_steps[{lang}]",
                    **kwargs,
                )
            )

        # Add evaluation criteria if present
        if template_data.evaluation_criteria:
            system_parts.append(
                safe_format(
                    template_data.evaluation_criteria,
                    source=f"{component}.evaluation_criteria[{lang}]",
                    **kwargs,
                )
            )

        # Add response format guidance if present
        if template_data.response_format:
            system_parts.append(
                safe_format(
                    template_data.response_format,
                    source=f"{component}.response_format[{lang}]",
                    **kwargs,
                )
            )

        # Add response guidance if present
        if template_data.response_guidance:
            system_parts.append(
                safe_format(
                    template_data.response_guidance,
                    source=f"{component}.response_guidance[{lang}]",
                    **kwargs,
                )
            )

        # Add the closing reminder LAST — #990.
        #
        # This composer is an allowlist: it renders six fields and silently
        # drops every other populated key on the collection. `closing_reminder`
        # was never one of the six. `git log -S "template_data.closing_reminder"`
        # over this file returns zero commits — it has never been composed, in
        # any release, by any DMA that routes through here.
        #
        # Two DMAs hand-compose their own (`action_selection_pdma`, `dsaspdma`),
        # which is why the field looked live. The two that route through this
        # method did not: `idma.closing_reminder` — the propaganda-pattern
        # final check that forces k_eff = 1.0 / phase = "rigidity" /
        # fragility_flag = TRUE on contested claims — has been inert since
        # v2.6.0, and `tsaspdma.closing_reminder` since v1.9.5. Both were
        # faithfully translated into 29 locales the whole time, which is
        # precisely why nobody caught it: 29 translated copies read as proof
        # that a block ships.
        #
        # Last is the correct position: a closing reminder is the final
        # instruction the model reads, and it is where both hand-composing
        # DMAs already put theirs (action_selection_pdma.py:43,
        # dsaspdma.py:219).
        if template_data.closing_reminder:
            system_parts.append(
                safe_format(
                    template_data.closing_reminder,
                    source=f"{component}.closing_reminder[{lang}]",
                    **kwargs,
                )
            )

        return "\n\n".join(system_parts)

    def get_user_message(self, template_data: PromptCollection, **kwargs: Any) -> str:
        """
        Build a user message from template data and variables.

        Args:
            template_data: The loaded template data
            **kwargs: Variables to substitute in the template

        Returns:
            Formatted user message string
        """
        if template_data.context_integration:
            component = getattr(template_data, "component_name", "unknown")
            return safe_format(
                template_data.context_integration,
                source=f"{component}.context_integration[{self.language}]",
                **kwargs,
            )
        else:
            # Fallback for basic context integration
            return f"Thought to evaluate: {kwargs.get('original_thought_content', '')}"

    def get_accord_mode(self, template_data: PromptCollection) -> str:
        """
        Get the accord mode for this template.

        Args:
            template_data: The loaded template data

        Returns:
            Accord mode: 'full', 'compressed', or 'none'
        """
        return template_data.accord_mode

    def uses_accord_header(self, template_data: PromptCollection) -> bool:
        """
        Check if template requires accord text as system header.

        Args:
            template_data: The loaded template data

        Returns:
            True if accord header should be used (mode is 'full' or 'compressed')
        """
        return template_data.accord_mode in ("full", "compressed")


# Per-language DMA loader cache. Each language gets its own independent loader
# so concurrent thoughts in different languages never trample each other's
# state. The previous singleton + mutable-language design caused the same bug
# the conscience loader had: a Spanish thought could end up using Amharic
# prompts because some other thread mutated the global between selection
# and the actual DMA call.
_loader_cache: dict[str, DMAPromptLoader] = {}


def get_prompt_loader(language: Optional[str] = None) -> DMAPromptLoader:
    """Get a DMA prompt loader for the requested language.

    Returns a per-language loader (cached). The agent should always pass the
    language of the THOUGHT/USER being evaluated — not rely on a global env
    var — so multilingual deployments build prompts per thought in its own
    language.

    Args:
        language: Optional ISO 639-1 language code. If None, falls back to
            the env var via get_preferred_language() — but callers should
            normally pass an explicit language derived from the user profile.

    Returns:
        DMAPromptLoader instance for the requested language.
    """
    if language is None:
        try:
            from ciris_engine.logic.utils.localization import get_preferred_language

            language = get_preferred_language()
        except ImportError:
            language = DEFAULT_LANGUAGE

    loader = _loader_cache.get(language)
    if loader is None:
        loader = DMAPromptLoader(language=language)
        _loader_cache[language] = loader
        logger.info(f"DMA prompt loader created for language: {_sanitize_for_log(language)}")
    return loader


def set_prompt_language(language: str) -> None:
    """Apply a language change by dropping the cached DMA prompt loaders.

    Loaders are cached per-language in _loader_cache and each loader caches
    the templates it has parsed. When the deployment language changes —
    sync_language_preference() after a user updates preferred_language —
    those caches must be invalidated so the next get_prompt_loader() call
    rebuilds against the new CIRIS_PREFERRED_LANGUAGE.

    This used to be a no-op, which meant a mid-run language change never
    reached DMA prompt building: prompts kept rendering in the language that
    was current at first load.
    """
    _loader_cache.clear()
    _TEMPLATE_DATA_CACHE.clear()
    logger.info(
        f"set_prompt_language({_sanitize_for_log(language)}): cleared DMA prompt "
        "loader cache — prompts will rebuild for the new language"
    )
    try:
        from ciris_engine.logic.utils.localization import clear_language_cache

        clear_language_cache()
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug(f"clear_language_cache unavailable: {exc}")
