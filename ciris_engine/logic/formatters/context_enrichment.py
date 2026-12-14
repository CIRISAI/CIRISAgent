"""Context-enrichment results, as the drafter is shown them and as IRIS-G's record lists them.

The engine runs every tool an adapter marks ``context_enrichment=True`` while it builds a thought's context
(``system_snapshot_helpers._run_context_enrichment_tools``) and puts the results in the system snapshot. The drafter
reads them (``formatters.system_snapshot``); the record IRIS-G checks a draft's claims against did not, so on a phone
with Home Assistant connected the true reply "Yes, I can see your Home Assistant devices" was failed three times as
"the record shows no actions ran in this task", and the person got a deferral (2026-12-14).

One rendering of a result's data for both readers (:func:`enrichment_output_text`), and the typed entries a
conscience context carries (:func:`enrichment_entries_of`).
"""

from __future__ import annotations

import json
import logging
from typing import Any, List, Mapping, Optional

from ciris_engine.schemas.conscience.context import ContextEnrichmentEntry, EnrichmentOutcome

logger = logging.getLogger(__name__)

#: The most of one result's JSON the drafter is shown (and so the most IRIS-G is shown).
MAX_ENRICHMENT_OUTPUT_CHARS = 2000

#: The marker after a result cut at :data:`MAX_ENRICHMENT_OUTPUT_CHARS`.
TRUNCATED_MARK = "\n  ... (truncated)"

#: The key an info-only entry carries (``_execute_enrichment_tool``): the tool's description, the tool did not run.
_INFO_ONLY_KEY = "_tool_highlight"


def enrichment_output_text(result: Any) -> str:
    """A result's data as the drafter is shown it: indented JSON, cut at :data:`MAX_ENRICHMENT_OUTPUT_CHARS`."""
    if not isinstance(result, Mapping):
        return str(result)
    try:
        text = json.dumps(result, indent=2, default=str)
    except (TypeError, ValueError):
        return str(result)
    if len(text) > MAX_ENRICHMENT_OUTPUT_CHARS:
        text = text[:MAX_ENRICHMENT_OUTPUT_CHARS] + TRUNCATED_MARK
    return text


def _item_count(result: Mapping[str, Any]) -> Optional[int]:
    """The count the result reports, else the length of its first list; None when it reports neither."""
    count = result.get("count")
    if isinstance(count, int) and not isinstance(count, bool):
        return count
    for value in result.values():
        if isinstance(value, list):
            return len(value)
    return None


def enrichment_entry(tool_key: str, result: Any, ran_at: Any = None) -> Optional[ContextEnrichmentEntry]:
    """One typed entry for a result keyed ``adapter_type:tool_name``; None for a key of another shape."""
    adapter_type, sep, tool_name = tool_key.partition(":")
    if not sep or not adapter_type or not tool_name:
        return None
    if isinstance(result, Mapping) and "error" in result:
        return ContextEnrichmentEntry(
            adapter_type=adapter_type,
            tool_name=tool_name,
            outcome=EnrichmentOutcome.ERROR,
            ran_at=ran_at,
            output=str(result.get("error"))[:MAX_ENRICHMENT_OUTPUT_CHARS],
        )
    if isinstance(result, Mapping) and result.get(_INFO_ONLY_KEY):
        return ContextEnrichmentEntry(
            adapter_type=adapter_type, tool_name=tool_name, outcome=EnrichmentOutcome.LISTED, ran_at=ran_at
        )
    return ContextEnrichmentEntry(
        adapter_type=adapter_type,
        tool_name=tool_name,
        outcome=EnrichmentOutcome.RETURNED,
        ran_at=ran_at,
        item_count=_item_count(result) if isinstance(result, Mapping) else None,
        output=enrichment_output_text(result),
    )


def enrichment_entries_of(processing_context: Any) -> List[ContextEnrichmentEntry]:
    """The enrichment results a thought's processing context carries (its system snapshot), as typed entries.

    The time is the enrichment cache's, when it still holds the key (a result served to this thought came from it or
    was put in it). Never raises: a conscience without these entries still judges, as before.
    """
    try:
        snapshot = (
            processing_context.get("system_snapshot")
            if isinstance(processing_context, dict)
            else getattr(processing_context, "system_snapshot", None)
        )
        if snapshot is None:
            return []
        results = (
            snapshot.get("context_enrichment_results")
            if isinstance(snapshot, dict)
            else getattr(snapshot, "context_enrichment_results", None)
        )
        if not isinstance(results, Mapping) or not results:
            return []
        from ciris_engine.logic.context.system_snapshot_helpers import get_enrichment_cache

        cache = get_enrichment_cache()
        entries = [enrichment_entry(str(key), value, cache.cached_at(str(key))) for key, value in results.items()]
        return [e for e in entries if e is not None]
    except Exception as e:  # noqa: BLE001 - the record is built without them, never fails the thought
        logger.debug("Could not read the context-enrichment results for the conscience record: %s", e)
        return []


__all__ = [
    "MAX_ENRICHMENT_OUTPUT_CHARS",
    "enrichment_entries_of",
    "enrichment_entry",
    "enrichment_output_text",
]
