#!/usr/bin/env python3
"""Translate the DMA and conscience prompt templates with the vendored localization pipeline.

AGENT-OWNED adapter (see ``localization/VENDORED.md``). Not vendored.

The agent reads its DMA prompts from
``ciris_engine/logic/dma/prompts/<template>.yml`` in English and from
``.../prompts/localized/<lang>/<template>.yml`` in each of the 28 other locales.
Its conscience prompts have the same layout under
``ciris_engine/logic/conscience/prompts``. Both roots are one target
(``PROMPT_ROOTS``): template names are distinct across them, so a key stays
``<template>.<field>`` (a name in both roots is refused, not merged). The
optimization veto is POLYGLOT -- one universal prompt for every locale, its
per-locale mirrors deliberately removed (0c6a962f1) -- and is never staged
(``POLYGLOT_TEMPLATES``).
The pipeline (``localize.py``, vendored byte-identical from CIRISClient)
translates a JSON key bundle: ``en.json`` plus one ``<lang>.json``. This module
is the bridge, in the shape ``accord_localize.py`` already has for the Accord:

  stage    every translatable field of every template becomes one key,
           ``<template>.<field>``, in a throwaway bundle directory
  run      ``localize.py``'s own CLI over that bundle -- translate, evaluate
           (MQM, a reviewer of a different model family) or repair -- with the
           provider backoff the other targets use
  write    each value the lane accepted goes back into the locale's YAML, in
           place, and only if it still renders: same placeholders, same doubled
           braces, same JSON field names, same action verbs

**A field left in English counts as missing.** A locale file whose value is
byte-identical to the English source is an untranslated copy, however it got
there, so it is not staged and the translate lane's default selection --
"whatever is missing" -- picks it up. That is how a new template is translated:
commit English copies in the 28 locale folders (``test_localization_completeness``
requires the files to exist), then dispatch the lane.

Three fields are English in every locale on purpose (#974 routed them out of
inline Python, where they were compiled-in English) and are never staged; see
``ENGLISH_BY_DESIGN``.

Read-only unless a real translate or repair lane runs: ``--dry-run``,
``--check``, ``--verify`` and the evaluate lane never write a prompt file.

    python3 localization/prompt_localize.py --check
    python3 localization/prompt_localize.py --lane translate --keys 'rsaspdma.*' --dry-run
    python3 localization/prompt_localize.py --verify
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import string
import sys
import tempfile
from collections import Counter
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Tuple, Union

try:  # PyYAML is not on a bare CI runner. lane_shards imports this module for
    # every target (it only needs template_names), so the import must not fail
    # there; run_lane.sh installs it before a prompts run.
    import yaml
except ModuleNotFoundError:  # pragma: no cover - exercised on a bare runner only
    yaml = None  # type: ignore[assignment]

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import accord_localize as acc  # noqa: E402
import lane_backoff  # noqa: E402

PROMPTS_REL = "ciris_engine/logic/dma/prompts"
PROMPTS = REPO_ROOT / PROMPTS_REL
CONSCIENCE_PROMPTS_REL = "ciris_engine/logic/conscience/prompts"
CONSCIENCE_PROMPTS = REPO_ROOT / CONSCIENCE_PROMPTS_REL
#: Every prompt root the ``prompts`` target covers. Each has ``<template>.yml``
#: in English and ``localized/<lang>/<template>.yml`` per locale.
PROMPT_ROOTS: Tuple[Path, ...] = (PROMPTS, CONSCIENCE_PROMPTS)
PROMPT_ROOT_RELS: Tuple[str, ...] = (PROMPTS_REL, CONSCIENCE_PROMPTS_REL)

#: One prompt root, or several (the default: all of ``PROMPT_ROOTS``).
Roots = Union[Path, Sequence[Path]]

#: Templates that are one prompt for every locale by design, with no per-locale copy (a copy would shadow the
#: universal base): the conscience loader's own list (IRIS-V's polyglot prompt, IRIS-G's engine text; see
#: ``tests/test_conscience_prompt_coverage.py``). Never staged, never required.
# Read from the loader's source, never imported: the lane's runner installs no engine dependencies (pydantic), and
# importing ciris_engine there failed both 2026-12-01 dispatches at plan.
def _universal_conscience_prompts() -> frozenset:
    import ast

    source = REPO_ROOT / "ciris_engine" / "logic" / "conscience" / "prompt_loader.py"
    for node in ast.parse(source.read_text(encoding="utf-8")).body:
        target = node.target if isinstance(node, ast.AnnAssign) else (node.targets[0] if isinstance(node, ast.Assign) else None)
        if isinstance(target, ast.Name) and target.id == "UNIVERSAL_CONSCIENCE_PROMPTS":
            call = node.value
            if isinstance(call, ast.Call) and call.args:
                return frozenset(ast.literal_eval(call.args[0]))
    raise SystemExit(f"UNIVERSAL_CONSCIENCE_PROMPTS not found in {source}")


def _universal_dma_prompts() -> frozenset:
    """The DMA prompts that are one file for every locale (the DMA loader's ``UNIVERSAL_DMA_PROMPTS`` keys)."""
    import ast

    source = REPO_ROOT / "ciris_engine" / "logic" / "dma" / "prompt_loader.py"
    for node in ast.parse(source.read_text(encoding="utf-8")).body:
        target = node.target if isinstance(node, ast.AnnAssign) else (node.targets[0] if isinstance(node, ast.Assign) else None)
        if isinstance(target, ast.Name) and target.id == "UNIVERSAL_DMA_PROMPTS" and node.value is not None:
            return frozenset(ast.literal_eval(node.value))
    raise SystemExit(f"UNIVERSAL_DMA_PROMPTS not found in {source}")


#: Never staged, never required: the conscience prompts (all universal) and PDMA and IDMA.
POLYGLOT_TEMPLATES = _universal_conscience_prompts() | _universal_dma_prompts()
UI_MANIFEST = REPO_ROOT / "ciris_engine" / "data" / "localized" / "manifest.json"

#: Top-level fields that are identifiers or settings, not prose.
NOT_TRANSLATED = frozenset({"component_name", "version", "accord_mode", "language"})

#: Fields that are English in every locale by decision, not by omission. #974
#: moved them out of inline Python literals, where they had always been English
#: for every locale; the chain-localization tests exempt them on the condition
#: that the localized bytes equal the base bytes. Staging them would offer them
#: to the translate lane as "missing" and break that byte-equality.
ENGLISH_BY_DESIGN = frozenset(
    {
        "action_selection_pdma.action_params_defer_guidance",
        "action_selection_pdma.context_integration",
        "dsdma_base.context_integration",
    }
)

#: #1366 item 12 split each stage's header around its pipeline-position paragraph:
#: ``system_guidance_header`` (before it), ``pipeline_position`` (the paragraph,
#: a structural field) and ``system_guidance_header_tail`` (the rest). The
#: consciences split ``system_prompt`` the same way (``system_prompt_tail``).
#:
#: ``pipeline_position`` IS translatable and is staged like any other field: no
#: locale carries it yet, and each falls back to the English one until the lane
#: writes it. Nothing parses its heading, so translating it is safe.
#:
#: A TAIL (any field ending ``_tail``) is not staged yet. Every locale's header
#: (``system_guidance_header``, a conscience's ``system_prompt``) is the
#: translation of the whole pre-split header, the tail's text included, so
#: translating the tail would put that text in the prompt twice. It joins the
#: lane once a locale's header is split at the same place (a native-language
#: pass: where the paragraph would sit in the translated prose). The conscience
#: loader agrees: a locale file without ``system_prompt_tail`` renders it empty,
#: and one without ``pipeline_position`` gets the English paragraph.
SPLIT_PENDING_SUFFIX = "_tail"

#: Headers being RE-SPLIT this run (``--resplit template.field``, e.g.
#: ``entropy_conscience.system_prompt``). For each, the header and its tail are
#: both staged as missing, translated together from the current split English,
#: and written as a pair or not at all. That is what un-pends a tail: the locale
#: header is replaced by a translation of the split English head, so the tail's
#: text is in the prompt once. Set by ``main``; empty means the default rule.
RESPLIT: FrozenSet[str] = frozenset()


def _resplit_header(template: str, field: str) -> Optional[str]:
    """The header ``field`` re-splits with (itself, or the field its tail belongs to), if re-split this run."""
    header = field[: -len(SPLIT_PENDING_SUFFIX)] if field.endswith(SPLIT_PENDING_SUFFIX) else field
    return header if f"{template}.{header}" in RESPLIT else None

#: The conscience fields the loader passes through ``str.format``
#: (``ConsciencePromptLoader.get_user_prompt``). Its system prompt, pipeline
#: position and tail are joined as plain text, so a lone ``{`` in them (the
#: pre-split locale system prompts carry a JSON example) is not a break and is
#: not held against them. DMA fields are all treated as format strings.
CONSCIENCE_FORMATTED_FIELDS = frozenset({"user_prompt_template", "user_prompt_with_image_template"})

#: The marker a hand-committed English copy carries at the top of the file. It
#: is removed when the last English field in that file is translated.
ENGLISH_COPY_MARKER = "# --- English verbatim"

#: The ten handler verbs. A model reading a prompt must be able to echo these.
ACTION_VERBS = (
    "SPEAK",
    "PONDER",
    "DEFER",
    "TOOL",
    "REJECT",
    "OBSERVE",
    "MEMORIZE",
    "RECALL",
    "FORGET",
    "TASK_COMPLETE",
)

_SINGLE_PLACEHOLDER = re.compile(r"(?<!\{)\{([A-Za-z0-9_]+)\}(?!\})")
_JSON_FIELD = re.compile(r'"([A-Za-z_][A-Za-z0-9_]*)"\s*:')
_BACKTICKED = re.compile(r"`([^`\n]+)`")

PROMPT_RULES = """
THESE STRINGS ARE NOT UI LABELS. Each one is a block of an instruction prompt
that the CIRIS agent's own language model reads before it acts. Additional hard
rules for this run, which override anything above about brevity or UI style:
- Translate every sentence in full. Keep the source's line breaks, blank lines,
  indentation, numbering, bullet marks and === HEADING === layout.
- Keep VERBATIM, never translated, transliterated or re-cased: doubled braces
  {{ and }} (literal JSON braces: keep them doubled, same count as the source);
  JSON field names (a quoted word followed by a colon, e.g. "final_action":);
  the action verbs SPEAK, PONDER, DEFER, TOOL, REJECT, OBSERVE, MEMORIZE,
  RECALL, FORGET, TASK_COMPLETE; anything inside `backticks`; node-id prefixes
  such as user/ and channel/; and values the model must output literally.
- DO translate the descriptive prose inside JSON example values, and the labels
  that introduce a placeholder ("Original thought:").
- A heading named in running text (CANDIDATE NODES) and the heading itself must
  be the same words in the translation.
- These are safety instructions. Do not soften, summarize, expand or comment.
"""


# ─────────────────────────────────────────────────────────────────────────────
# The bundle
# ─────────────────────────────────────────────────────────────────────────────


def languages() -> List[str]:
    """Every shipped language code, English first, from the agent's manifest."""
    manifest = json.loads(UI_MANIFEST.read_text(encoding="utf-8"))["languages"]
    codes = (
        list(manifest) if isinstance(manifest, dict) else [x["code"] if isinstance(x, dict) else x for x in manifest]
    )
    return ["en"] + sorted(c for c in codes if c != "en")


def _roots(prompts: Roots) -> Tuple[Path, ...]:
    return (prompts,) if isinstance(prompts, Path) else tuple(prompts)


def templates(prompts: Roots = PROMPT_ROOTS) -> Dict[str, Path]:
    """``template -> the root it lives in``, sorted by name, polyglot templates left out.

    A key is ``<template>.<field>`` with no root in it, so a template name that
    exists in two roots would be ambiguous; it is refused.
    """
    out: Dict[str, Path] = {}
    for root in _roots(prompts):
        for path in root.glob("*.yml"):
            if path.stem in POLYGLOT_TEMPLATES:
                continue
            if path.stem in out:
                raise SystemExit(f"[refuse] template {path.stem!r} exists in both {out[path.stem]} and {root}")
            out[path.stem] = root
    return dict(sorted(out.items()))


def template_names(prompts: Roots = PROMPT_ROOTS) -> List[str]:
    return list(templates(prompts))


def locale_path(prompts: Roots, lang: str, template: str) -> Path:
    roots = _roots(prompts)
    root = roots[0] if len(roots) == 1 else templates(roots)[template]
    if lang == "en":
        return root / f"{template}.yml"
    return root / "localized" / lang / f"{template}.yml"


def is_format_string(prompts: Roots, template: str, field: str) -> bool:
    """Whether the agent runs ``str.format`` over this field at load time."""
    roots = _roots(prompts)
    root = roots[0] if len(roots) == 1 else templates(roots).get(template)
    if root is not None and root.resolve() == CONSCIENCE_PROMPTS.resolve():
        return field in CONSCIENCE_FORMATTED_FIELDS
    return True


def locale_rel_paths(lang: str, prompts: Roots = PROMPT_ROOTS) -> List[str]:
    """Repo-relative paths of ``lang``'s copy of every staged template (what a lane run may write)."""
    return [locale_path(prompts, lang, t).relative_to(REPO_ROOT).as_posix() for t in template_names(prompts)]


def read_template(path: Path) -> Dict[str, Any]:
    if yaml is None:
        raise SystemExit("[refuse] prompt_localize.py needs PyYAML: pip install pyyaml")
    if not path.is_file():
        return {}
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    return doc if isinstance(doc, dict) else {}


def translatable(template: str, doc: Dict[str, Any]) -> Dict[str, str]:
    """``field -> text`` for the fields of one English template the lane may translate."""
    return {
        field: value
        for field, value in doc.items()
        if isinstance(value, str)
        and value.strip()
        and field not in NOT_TRANSLATED
        and (not field.endswith(SPLIT_PENDING_SUFFIX) or _resplit_header(template, field) is not None)
        and f"{template}.{field}" not in ENGLISH_BY_DESIGN
    }


def english_bundle(prompts: Roots = PROMPT_ROOTS) -> Dict[str, Dict[str, str]]:
    return {t: translatable(t, read_template(locale_path(prompts, "en", t))) for t in template_names(prompts)}


def locale_bundle(lang: str, en: Dict[str, Dict[str, str]], prompts: Roots = PROMPT_ROOTS) -> Dict[str, Dict[str, str]]:
    """What ``lang`` has actually translated. A value equal to the English one is absent."""
    out: Dict[str, Dict[str, str]] = {}
    for template, fields in en.items():
        doc = read_template(locale_path(prompts, lang, template))

        def pending_resplit(f: str) -> bool:
            # A re-split pair is redone from the split English (staged as missing)
            # until this locale holds a translated tail; then the pair is done.
            header = _resplit_header(template, f)
            if header is None:
                return False
            tail = header + SPLIT_PENDING_SUFFIX
            have_tail = doc.get(tail)
            return not (isinstance(have_tail, str) and have_tail.strip() and have_tail != fields.get(tail))

        have = {
            f: doc[f]
            for f, english in fields.items()
            if isinstance(doc.get(f), str) and doc[f].strip() and doc[f] != english and not pending_resplit(f)
        }
        if have:
            out[template] = have
    return out


def build_stage(stage: Path, prompts: Roots = PROMPT_ROOTS) -> Dict[str, Dict[str, str]]:
    """Write the key bundle ``localize.py`` works on. Returns the English bundle."""
    stage.mkdir(parents=True, exist_ok=True)
    en = english_bundle(prompts)
    codes = languages()
    _write_json(stage / "manifest.json", {"languages": codes})
    _write_json(stage / "en.json", en)
    for lang in codes[1:]:
        _write_json(stage / f"{lang}.json", locale_bundle(lang, en, prompts))
    return en


def _write_json(path: Path, doc: Dict[str, Any]) -> None:
    path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def flat(bundle: Dict[str, Dict[str, str]]) -> Dict[str, str]:
    return {f"{t}.{f}": v for t, fields in bundle.items() for f, v in fields.items()}


# ─────────────────────────────────────────────────────────────────────────────
# What a translated prompt block must still do
# ─────────────────────────────────────────────────────────────────────────────


def _formats(text: str) -> Optional[str]:
    """None if ``str.format`` accepts ``text`` with every named field supplied, else why not."""
    try:
        names = {name for _, name, _, _ in string.Formatter().parse(text) if name}
        text.format(**{n: "x" for n in names})
    except (ValueError, KeyError, IndexError) as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def _count(text: str, token: str, *, english: bool = False) -> int:
    """Occurrences of a Latin token not embedded in a longer Latin word (MEMORIZE, not MEMORIZED).

    ``english``: in the English source, a token that opens an upper-case compound (the heading TOOL-SPECIFIC ACTION
    SELECTION) is prose a locale translates, not the verb, and is not counted. A locale's own compounds
    (TOOL-Aktion) are the verb and are counted.
    """
    tail = r"(?![A-Za-z0-9_]|-[A-Z])" if english else r"(?![A-Za-z0-9_])"
    return len(re.findall(rf"(?<![A-Za-z0-9_]){re.escape(token)}{tail}", text))


def prompt_problems(english: str, value: str, *, formatted: bool = True) -> List[str]:
    """Why ``value`` may not replace ``english`` in a prompt. Empty = acceptable.

    Every check is a way the agent breaks at runtime rather than a matter of
    taste: a lost placeholder is a hole in the prompt, an undoubled brace is a
    ``KeyError`` at ``.format()``, a translated field name is output the parser
    rejects, a translated verb is an action the dispatcher does not know.
    """
    problems: List[str] = []
    if not value.strip():
        return ["empty"]
    if value == english:
        return ["identical to the English source"]
    want, have = Counter(_SINGLE_PLACEHOLDER.findall(english)), Counter(_SINGLE_PLACEHOLDER.findall(value))
    if want != have:
        problems.append(f"placeholders {dict(have)} != source {dict(want)}")
    for brace in ("{{", "}}"):
        if english.count(brace) != value.count(brace):
            problems.append(f"{brace!r} appears {value.count(brace)}x, source {english.count(brace)}x")
    if formatted and _formats(english) is None:
        broken = _formats(value)
        if broken:
            problems.append(f"str.format() fails: {broken}")
    if sorted(set(_JSON_FIELD.findall(english))) != sorted(set(_JSON_FIELD.findall(value))):
        lost = sorted(set(_JSON_FIELD.findall(english)) - set(_JSON_FIELD.findall(value)))
        added = sorted(set(_JSON_FIELD.findall(value)) - set(_JSON_FIELD.findall(english)))
        problems.append(f"JSON field names differ (lost {lost}, added {added})")
    for verb in ACTION_VERBS:
        if _count(value, verb) < _count(english, verb, english=True):
            problems.append(f"{verb} appears {_count(value, verb)}x, source {_count(english, verb, english=True)}x")
    for span in sorted(set(_BACKTICKED.findall(english))):
        if f"`{span}`" not in value:
            problems.append(f"lost `{span}`")
    return problems


# ─────────────────────────────────────────────────────────────────────────────
# Writing one value into a YAML file, in place
# ─────────────────────────────────────────────────────────────────────────────


def render_scalar(value: str) -> Tuple[str, bool]:
    """``value`` as YAML source for a top-level key: ``(text after "key:", is_block)``.

    A block scalar comes back WITHOUT its final line break; ``set_field`` adds
    the breaks, because how many blank lines follow a clipped or stripped block
    is layout the file already has and the value does not determine.
    """
    body = value.rstrip("\n")
    trailing = len(value) - len(body)
    block_ok = (
        "\n" in value
        and bool(body)
        and trailing <= 1
        and not body.startswith((" ", "\t"))
        and not any(line != line.rstrip() for line in body.split("\n"))
        and not any(ord(c) < 32 and c not in "\n\t" for c in value)
    )
    if not block_ok:
        return " " + json.dumps(value, ensure_ascii=False), False
    chomp = "-" if trailing == 0 else ""
    rendered = "\n".join(("  " + line) if line else "" for line in body.split("\n"))
    return f" |{chomp}\n{rendered}", True


def set_field(text: str, field: str, value: str) -> str:
    """Return YAML ``text`` with top-level ``field`` set to ``value``; everything else byte-identical.

    The value's span comes from the YAML parser's own marks, so comments and
    the other keys are untouched. The result is re-parsed and compared before it
    is returned: a rewrite that changed any other key, or did not round-trip
    this one, raises instead of being written.
    """
    before = yaml.safe_load(text) or {}
    root = yaml.compose(text)
    rendered, is_block = render_scalar(value)
    new_text: Optional[str] = None
    if isinstance(root, yaml.MappingNode):
        for key_node, value_node in root.value:
            if key_node.value == field:
                colon = text.index(":", key_node.end_mark.index)
                end = value_node.end_mark.index
                span = text[colon + 1 : end]
                # A block scalar's span runs through the blank lines after it;
                # a quoted or plain one stops at its last character.
                breaks = span[len(span.rstrip("\n")) :]
                if is_block:
                    rendered += breaks or "\n"
                elif breaks:
                    rendered += breaks
                new_text = text[: colon + 1] + rendered + text[end:]
                break
    if new_text is None:
        new_text = text.rstrip("\n") + f"\n{field}:{rendered}\n"
    after = yaml.safe_load(new_text)
    expected = dict(before)
    expected[field] = value
    if after != expected:
        raise ValueError(f"rewriting {field!r} did not round-trip; the file is left as it was")
    return new_text


def strip_english_marker(text: str) -> str:
    """Drop the leading 'English verbatim' comment block of a hand-committed copy."""
    lines = text.split("\n")
    if not lines or not lines[0].startswith(ENGLISH_COPY_MARKER):
        return text
    i = 0
    while i < len(lines) and lines[i].startswith("# ---"):
        i += 1
    return "\n".join(lines[i:])


def write_back(
    stage: Path, langs: Sequence[str], prompts: Roots = PROMPT_ROOTS
) -> Tuple[List[str], Dict[str, List[str]]]:
    """Copy every newly staged value into its locale YAML.

    Returns ``(written keys as lang:key, {lang:key -> problems})``. A value
    with problems is not written: the field stays English, which the chain
    tests and the next ``--check`` both still report.
    """
    en = english_bundle(prompts)
    written: List[str] = []
    rejected: Dict[str, List[str]] = {}
    for lang in langs:
        staged_path = stage / f"{lang}.json"
        if not staged_path.is_file():
            continue
        staged = json.loads(staged_path.read_text(encoding="utf-8"))
        for template, fields in en.items():
            path = locale_path(prompts, lang, template)
            if not path.is_file():
                if staged.get(template):
                    rejected[f"{lang}:{template}.*"] = [
                        f"localized/{lang}/{template}.yml does not exist; commit an English copy first"
                    ]
                continue
            text = original = path.read_text(encoding="utf-8")
            current = read_template(path)
            english_doc = read_template(locale_path(prompts, "en", template))
            for field, english in fields.items():
                value = (staged.get(template) or {}).get(field)
                if not isinstance(value, str) or value == current.get(field):
                    continue
                header = _resplit_header(template, field)
                if header is not None:
                    # Header and tail land together or not at all.
                    tail_field = header + SPLIT_PENDING_SUFFIX
                    pair = {f: (staged.get(template) or {}).get(f) for f in (header, tail_field)}
                    # A half that equals what the locale already holds was not
                    # translated in this run: the stage mirrors a withheld
                    # (rejected) key's old value. Landing its partner beside it
                    # mixes two English versions in one prompt (run 46840801364).
                    missing_pair = [
                        f
                        for f, v in pair.items()
                        if not isinstance(v, str) or not v.strip() or (f != field and v == current.get(f))
                    ]
                    if missing_pair:
                        rejected[f"{lang}:{template}.{field}"] = [
                            f"re-split {template}.{header}: {', '.join(missing_pair)} was not translated in this run; "
                            "header and tail are written together or not at all"
                        ]
                        continue
                    pair_problems = {
                        f: prompt_problems(fields[f], v, formatted=is_format_string(prompts, template, f))
                        for f, v in pair.items()
                    }
                    if any(pair_problems.values()):
                        rejected[f"{lang}:{template}.{field}"] = [
                            f"re-split {template}.{header}: {f}: {'; '.join(pr)}" for f, pr in pair_problems.items() if pr
                        ]
                        continue
                tail = field + SPLIT_PENDING_SUFFIX
                if header is None and tail in english_doc and tail not in current:
                    # A pre-split locale: its header still holds the tail's
                    # translation, and the loader renders a missing tail empty.
                    # A translation of the split English head would drop it.
                    rejected[f"{lang}:{template}.{field}"] = [
                        f"localized/{lang}/{template}.yml is not split at {tail}; writing {field} "
                        "would drop the tail's text from the prompt"
                    ]
                    continue
                problems = prompt_problems(english, value, formatted=is_format_string(prompts, template, field))
                if problems:
                    rejected[f"{lang}:{template}.{field}"] = problems
                    continue
                text = set_field(text, field, value)
                written.append(f"{lang}:{template}.{field}")
            if text != original:
                now = yaml.safe_load(text)
                if not any(now.get(f) == english for f, english in fields.items()):
                    text = strip_english_marker(text)
                path.write_text(text, encoding="utf-8")
    return written, rejected


# ─────────────────────────────────────────────────────────────────────────────
# The gate
# ─────────────────────────────────────────────────────────────────────────────


def _committed(path: Path) -> Dict[str, Any]:
    """The template as HEAD has it ({} if untracked or git is unavailable)."""
    import subprocess

    try:
        rel = path.resolve().relative_to(REPO_ROOT).as_posix()
        shown = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "show", f"HEAD:{rel}"], capture_output=True, text=True, check=False
        )
    except (OSError, ValueError):
        return {}
    if shown.returncode != 0:
        return {}
    try:
        doc = yaml.safe_load(shown.stdout)
    except yaml.YAMLError:
        return {}
    return doc if isinstance(doc, dict) else {}


def verify(prompts: Roots = PROMPT_ROOTS, *, changed_only: bool = False) -> Tuple[List[str], List[str]]:
    """Structural problems in the locale prompts: ``(blocking, standing)``.

    Checks what breaks the agent, on every TRANSLATED value: the file parses,
    carries no key the English template lacks, and each value keeps its
    placeholders and ``str.format`` validity. It does not judge whether a field
    is translated at all -- that is ``--check`` and the chain-localization
    tests -- nor how well.

    With ``changed_only`` a finding blocks only when the field's value differs
    from the one committed at HEAD: the lane's gate must refuse what THIS run
    wrote, not fail on debt that was already in the tree and that the run did
    not touch (the same ratchet ``check_localization_integrity --fail-on``
    applies to the UI bundle). The standing findings are still printed.
    """
    blocking: List[str] = []
    standing: List[str] = []
    en = english_bundle(prompts)
    for lang in languages()[1:]:
        for template, fields in en.items():
            path = locale_path(prompts, lang, template)
            name = f"{lang}/{template}"
            if not path.is_file():
                # With changed_only, a file that HEAD lacks too is standing debt (a template no lane has
                # translated yet, e.g. a new conscience prompt), not something this run wrote.
                if changed_only and not _committed(path):
                    standing.append(f"{name}.yml: missing")
                else:
                    blocking.append(f"{name}.yml: missing")
                continue
            try:
                doc = yaml.safe_load(path.read_text(encoding="utf-8"))
            except yaml.YAMLError as exc:
                blocking.append(f"{name}.yml: does not parse ({exc.__class__.__name__})")
                continue
            if not isinstance(doc, dict):
                blocking.append(f"{name}.yml: not a mapping")
                continue
            head = _committed(path) if changed_only else {}

            def file(finding: str, field: Optional[str] = None) -> None:
                untouched = changed_only and (
                    (field is not None and head.get(field) == doc.get(field)) or (field is None and head == doc)
                )
                (standing if untouched else blocking).append(finding)

            english_doc = read_template(locale_path(prompts, "en", template))
            extra = sorted(set(doc) - set(english_doc))
            if extra:
                file(f"{name}.yml: keys the English template lacks: {extra}")
            for field, english in fields.items():
                value = doc.get(field)
                if not isinstance(value, str) or value == english:
                    continue
                want = Counter(_SINGLE_PLACEHOLDER.findall(english))
                have = Counter(_SINGLE_PLACEHOLDER.findall(value))
                if want != have:
                    file(f"{name}.{field}: placeholders {dict(have)} != source {dict(want)}", field)
                elif is_format_string(prompts, template, field) and _formats(english) is None and _formats(value):
                    file(f"{name}.{field}: str.format() fails: {_formats(value)}", field)
    return blocking, standing


# ─────────────────────────────────────────────────────────────────────────────
# Translation memory: everything this language already says well
# ─────────────────────────────────────────────────────────────────────────────
#
# A translator working on a new prompt block is shown, for THIS language, what
# CIRIS already ships in it -- retrieved by similarity to the block, because a
# fuzzy match teaches more than a random example. Three sources, in the order a
# reader should trust them for this kind of text:
#
#   prompt   the locale's other DMA prompt blocks. The same field of a sister
#            template first (msaspdma.memory_prohibitions for
#            rsaspdma.memory_prohibitions): same register, same section
#            headings, same doubled-brace JSON. Then by shared vocabulary.
#   accord   the shipped ethics text in this language, the lines that share
#            vocabulary with the block. It fixes how the covenant's own terms
#            read (Wise Authority, deferral, consent).
#   extra    the CIRIS website's, the CIRISClient apps' and the agent UI's
#            strings (--extra-tm), through accord_localize's loader, so its
#            quality screen applies unchanged: a string its own MQM review
#            flagged critical or major, a file whose status is rejected, a
#            value in the wrong script or left in English, is not an exemplar.
#
# Anchors, never values: nothing here is written to a prompt file. A sibling
# block that itself fails ``prompt_problems`` is not offered -- an example with
# a broken placeholder teaches the break.

PROMPT_ANCHOR_LIMIT = 8
PROMPT_MAX_ANCHOR_CHARS = 1600
PROMPT_MAX_BLOCK_CHARS = 14000
ACCORD_ANCHOR_LIMIT = 6
ACCORD_MAX_ANCHOR_CHARS = 320
ACCORD_MAX_BLOCK_CHARS = 2400

#: Shipped ethics texts to read as memory, newest first; the first one a
#: language has is used.
ACCORD_EDITIONS: Tuple[Tuple[str, str], ...] = (("1.3", "constitution_ethics"), ("1.2b", "accord"))

ANCHOR_RULE = """
WHERE THE ANCHOR TRANSLATIONS COME FROM. They are this language's shipped CIRIS
text, retrieved because they resemble what you are translating:
- Keys like "msaspdma.memory_prohibitions" are OTHER BLOCKS OF THE SAME PROMPT
  FAMILY, already translated. They are your closest model: reuse their section
  headings, their rendering of recurring phrases (CANDIDATE NODES, WHAT MUST NOT
  HAPPEN, Respond with JSON), their register, and their handling of {{ }}.
- Keys starting "accord:" are lines of the CIRIS ethics text in this language.
  Use them for how the covenant's own terms are rendered.
- Keys starting "website:", "client:" or "agent-ui:" are strings users already
  read on the CIRIS website, in the apps and in the agent's interface. Use them
  for shared TERMS; a UI label's brevity is not a model for a prompt block.
None of them overrides the CANONICAL TERMINOLOGY block."""

ANCHOR_RULE_REVIEW = (
    ANCHOR_RULE + "\nA term rendered as those anchors render it is not a terminology finding on that ground alone."
)


def accord_memory(lang: str) -> "acc.TM":
    """``{key: (english, shipped)}`` from the newest ethics text ``lang`` ships."""
    localized = REPO_ROOT / "ciris_engine" / "data" / "localized"
    for version, stem in ACCORD_EDITIONS:
        try:
            tm = acc.build_tm(localized, version, lang, stem)
        except SystemExit:
            tm = {}
        if tm:
            return tm
    return {}


def _jaccard(a: frozenset, b: frozenset) -> float:  # type: ignore[type-arg]
    return len(a & b) / len(a | b) if a and b else 0.0


def make_anchors(
    stage: Path,
    extra: Optional[Dict[str, List["acc.ExtraAnchor"]]] = None,
    accord: Optional[Dict[str, "acc.TM"]] = None,
) -> Any:
    """An ``anchors_for`` with ``localize.py``'s signature, over all three memories."""
    extra = extra or {}
    accord_cache: Dict[str, "acc.TM"] = dict(accord or {})
    reported: set = set()  # type: ignore[type-arg]

    def anchors_for(
        lang: str, needed: Sequence[str], en_flat: Dict[str, Any], *, limit: int = PROMPT_ANCHOR_LIMIT
    ) -> List[Tuple[str, str, str]]:
        staged_path = stage / f"{lang}.json"
        have = flat(json.loads(staged_path.read_text(encoding="utf-8"))) if staged_path.is_file() else {}
        need = set(needed)
        want = frozenset(t for k in needed for t in acc._tokens(str(en_flat.get(k, ""))))
        fields = {k.split(".", 1)[1] for k in needed if "." in k}

        # 1. Sister prompt blocks: same field name first, then shared vocabulary.
        scored = []
        for key, shipped in have.items():
            english = str(en_flat.get(key, ""))
            if key in need or not english:
                continue
            if len(english) > PROMPT_MAX_ANCHOR_CHARS or len(shipped) > PROMPT_MAX_ANCHOR_CHARS:
                continue
            if prompt_problems(english, shipped, formatted=is_format_string(PROMPT_ROOTS, *key.split(".", 1))):
                continue
            same_field = key.split(".", 1)[1] in fields
            scored.append((not same_field, -_jaccard(want, frozenset(acc._tokens(english))), key, english, shipped))
        prompt_out: List[Tuple[str, str, str]] = []
        budget = PROMPT_MAX_BLOCK_CHARS
        for _, _, key, english, shipped in sorted(scored)[:limit]:
            cost = len(key) + len(english) + len(shipped) + 16
            if cost <= budget:
                prompt_out.append((key, english, shipped))
                budget -= cost

        # 2. The ethics text in this language, by shared vocabulary.
        if lang not in accord_cache:
            accord_cache[lang] = accord_memory(lang)
        lines = []
        for key, (english, shipped) in accord_cache[lang].items():
            if len(english) > ACCORD_MAX_ANCHOR_CHARS or len(shipped) > ACCORD_MAX_ANCHOR_CHARS:
                continue
            score = _jaccard(want, frozenset(acc._tokens(english)))
            if score > 0:
                lines.append((-score, key, english, shipped))
        accord_out: List[Tuple[str, str, str]] = []
        budget = ACCORD_MAX_BLOCK_CHARS
        for _, key, english, shipped in sorted(lines)[:ACCORD_ANCHOR_LIMIT]:
            cost = len(key) + len(english) + len(shipped) + 24
            if cost <= budget:
                accord_out.append((f"accord:{key}", english, shipped))
                budget -= cost

        # 3. Website, client apps, agent UI: terms the block uses.
        extra_out = acc.extra_anchors(extra.get(lang, []), needed, en_flat)

        if lang not in reported:
            reported.add(lang)
            print(
                f"[anchors] {lang}: {len(prompt_out)} sister prompt block(s), {len(accord_out)} ethics-text line(s), "
                f"{len(extra_out)} website/client/agent-ui term(s)"
            )
        return prompt_out + accord_out + extra_out

    return anchors_for


# ─────────────────────────────────────────────────────────────────────────────
# Running the vendored lane
# ─────────────────────────────────────────────────────────────────────────────


def import_localize(stage: Path) -> ModuleType:
    """Import the vendored ``localize.py`` against the staged prompt bundle."""
    os.environ["LOCALIZE_TARGET"] = "prompts"
    os.environ["LOCALIZE_PROMPTS_STAGE"] = str(stage.resolve())
    for name in ("localize", "check_localization_sync", "glossary"):
        sys.modules.pop(name, None)
    return importlib.import_module("localize")


def install(L: ModuleType, stage: Path, extra: Optional[Dict[str, List["acc.ExtraAnchor"]]] = None) -> None:
    """Provider backoff, the prompt-block rules, and the three translation memories."""
    lane_backoff.install(L)
    for name in ("SYSTEM_TRANSLATE", "SYSTEM_REVIEW", "SYSTEM_REPAIR"):
        rule = ANCHOR_RULE_REVIEW if name == "SYSTEM_REVIEW" else ANCHOR_RULE
        setattr(L, name, getattr(L, name) + "\n" + PROMPT_RULES + rule)
    setattr(L, "anchors_for", make_anchors(stage, extra))


def run_localize(L: ModuleType, argv: Sequence[str]) -> int:
    saved = sys.argv
    sys.argv = ["localize.py", *argv]
    try:
        rc: int = L.main()
    except SystemExit as exc:
        code = exc.code
        if isinstance(code, int):
            rc = code
        else:
            print(code)
            rc = 1
    finally:
        sys.argv = saved
    return rc


def refuse_batch_mode(argv: Sequence[str]) -> None:
    prev = ""
    for a in argv:
        if a == "--mode=batch" or (prev == "--mode" and a == "batch"):
            raise SystemExit(
                "[refuse] --mode batch: OpenRouter :batch slugs 404 on /chat/completions. Use --mode fast."
            )
        prev = a


def unwritable_locale_files(
    patterns: Sequence[str], langs: Sequence[str], en: Dict[str, Dict[str, str]]
) -> List[str]:
    """Locale files a run would draft for and then fail to write: they do not exist.

    The writer refuses a template whose ``localized/<lang>/`` copy is missing. Run 46814469407 (2026-12-01)
    translated and reviewed IRIS-F for all 28 locales ($3.05) and wrote nothing that way, so check before spending.
    """
    import fnmatch

    selected = sorted(
        {t for t, fields in en.items() for f in fields if not patterns or any(fnmatch.fnmatch(f"{t}.{f}", p) for p in patterns)}
    )
    return [
        f"localized/{lang}/{t}.yml"
        for lang in langs
        for t in selected
        if not locale_path(PROMPT_ROOTS, lang, t).is_file()
    ]


def kept_without_overwrite(
    stage: Path, patterns: Sequence[str], langs: Sequence[str], en: Dict[str, Dict[str, str]]
) -> Dict[str, List[str]]:
    """``{lang: keys}`` a translate run would draft and review, then KEEP (they already have a value).

    With ``--keys`` and no ``--overwrite``, localize.py translates and reviews every selected key, then
    keeps the existing value: paid for, never written. Run 46093145549 (2026-11-28) spent $22.07 that way
    and wrote nothing. A selection like that is refused before anything is spent.
    """
    import fnmatch

    keys = sorted(k for k in flat(en) if any(fnmatch.fnmatch(k, p) for p in patterns))
    out: Dict[str, List[str]] = {}
    for lang in langs:
        path = stage / f"{lang}.json"
        have = flat(json.loads(path.read_text(encoding="utf-8"))) if path.is_file() else {}
        kept = [k for k in keys if k in have]
        if kept:
            out[lang] = kept
    return out


def _selected(rest: Sequence[str]) -> Tuple[List[str], bool]:
    """The ``--keys`` patterns and ``--overwrite`` flag passed through to localize.py."""
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--keys", action="append", default=[])
    p.add_argument("--overwrite", action="store_true")
    known, _ = p.parse_known_args(list(rest))
    return list(known.keys), bool(known.overwrite)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("--verify", action="store_true", help="gate the committed locale prompts, then exit")
    ap.add_argument(
        "--changed",
        action="store_true",
        help="with --verify: block only on fields whose value differs from HEAD (the lane's gate)",
    )
    ap.add_argument(
        "--stage", type=Path, default=None, help="bundle directory to keep (default: a temporary one, removed)"
    )
    ap.add_argument("--lane", choices=["translate", "evaluate", "repair"], default="translate")
    ap.add_argument("--lang", action="append", default=[], metavar="CODE")
    ap.add_argument("--check", action="store_true", help="list fields still in English per language, then exit")
    ap.add_argument("--dry-run", action="store_true", help="plan only: no API call, nothing written")
    ap.add_argument(
        "--extra-tm",
        action="append",
        default=[],
        type=Path,
        metavar="DIR",
        help="a ciris-website or CIRISClient checkout whose translated strings become terminology anchors "
        "(repeatable; the agent's own UI bundle is always read)",
    )
    ap.add_argument(
        "--resplit",
        action="append",
        default=[],
        metavar="TEMPLATE.FIELD",
        help="re-split this header with its _tail: both re-translated from the split English, written as a pair "
        "(select both with --keys; e.g. entropy_conscience.system_prompt)",
    )
    args, rest = ap.parse_known_args(argv)
    global RESPLIT
    RESPLIT = frozenset(args.resplit)
    for key in sorted(RESPLIT):
        template, _, field = key.partition(".")
        english = read_template(locale_path(PROMPT_ROOTS, "en", template)) if template in templates() else {}
        if not isinstance(english.get(field), str) or not isinstance(english.get(field + SPLIT_PENDING_SUFFIX), str):
            print(f"[refuse] --resplit {key}: the English template has no {field} with a {field}{SPLIT_PENDING_SUFFIX}")
            return 2

    if args.verify:
        blocking, standing = verify(changed_only=args.changed)
        for f in standing:
            print(f"[verify] standing (not written by this run): {f}")
        for f in blocking:
            print(f"[verify] {f}")
        where = " and ".join(f"{rel}/localized" for rel in PROMPT_ROOT_RELS)
        print(f"[verify] {'FAIL' if blocking else 'OK'}: {len(blocking)} blocking, {len(standing)} standing in {where}")
        return 1 if blocking else 0

    refuse_batch_mode(rest)
    with tempfile.TemporaryDirectory(prefix="ciris-prompt-stage-") as tmp:
        stage = args.stage or Path(tmp)
        en = build_stage(stage)
        patterns, overwrite = _selected(rest)
        if args.lane == "translate" and patterns and not overwrite and not args.check:
            kept = kept_without_overwrite(stage, patterns, args.lang or languages()[1:], en)
            if kept:
                n = sum(len(v) for v in kept.values())
                sample = "; ".join(f"{lang}: {', '.join(keys[:3])}" for lang, keys in list(kept.items())[:3])
                print(
                    f"[refuse] {n} selected key-value(s) already have a translation ({sample}"
                    f"{' ...' if len(kept) > 3 else ''}). Without --overwrite the lane would translate and review "
                    "them, then keep the old values: paid for, never written. Pass --overwrite (workflow input "
                    "overwrite: true) to replace them, or narrow --keys / --lang to what is missing."
                )
                return 2
        if args.lane in ("translate", "repair") and not args.check:
            unwritable = unwritable_locale_files(patterns, args.lang or languages()[1:], en)
            if unwritable:
                print(
                    f"[refuse] {len(unwritable)} selected locale file(s) do not exist, so nothing drafted for them "
                    f"could be written ({', '.join(unwritable[:4])}{' ...' if len(unwritable) > 4 else ''}). "
                    "Commit an English copy (language: <code>) first."
                )
                return 2
        L = import_localize(stage)
        # The agent's own UI strings are always in reach; the website and the
        # client need a checkout (CI pins both, see i18n-lane.yml).
        roots = [REPO_ROOT] + [r for r in args.extra_tm if r.resolve() != REPO_ROOT]
        extra, report = acc.load_extra_tm(roots, args.lang or languages()[1:])
        acc.print_extra_report(report)
        install(L, stage, extra)

        passed = ["--lane", args.lane, *rest]
        for lang in args.lang:
            passed += ["--lang", lang]
        if args.check:
            passed.append("--check")
        if args.dry_run:
            passed.append("--dry-run")
        rc = run_localize(L, passed)

        read_only = args.check or args.dry_run or args.lane == "evaluate"
        if read_only:
            return rc
        langs = args.lang or languages()[1:]
        written, rejected = write_back(stage, langs)
        print(f"[prompts] wrote {len(written)} field(s) into {' and '.join(PROMPT_ROOT_RELS)} (localized/)")
        for key, problems in sorted(rejected.items()):
            print(f"[prompts] NOT written {key}: {'; '.join(problems)}")
        if rejected:
            print(
                f"[prompts] {len(rejected)} field(s) rejected and left in English; they stay 'missing' for the next run"
            )
            return rc or 1
        return rc


if __name__ == "__main__":
    sys.exit(main())
