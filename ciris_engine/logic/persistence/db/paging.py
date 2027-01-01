"""Walking through persist's lists.

Every list verb (task_list, thought_list, correlation_query, cirisgraph_query_nodes, audit_list_entries, ...) answers
one page: `items`, newest first, and `next_cursor`, a cursor object that is absent on the last page. The next request
takes that object back as JSON.

The cursor is persist's to make. 2.18.0 had three readings of it, two of them wrong, and until 3.2 eleven places built one
by hand from the last row's `created_at`. The tasks and thoughts are in the order of their last change, so a row that had
taken longer than its neighbours let the next page begin too far back, and the ones in between were in no page at all.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Iterator, Optional

from ciris_engine.schemas.types import JSONDict

ROWS_AT_ONCE = 200


def next_page_cursor(page: Any) -> Optional[str]:
    """The `cursor_json` for the page after `page`, or None when `page` was the last."""
    if not isinstance(page, dict):
        return None
    cursor = page.get("next_cursor")
    if cursor is None:
        cursor = page.get("cursor")  # tolerated: no current persist page uses it
    if not cursor:
        return None
    return cursor if isinstance(cursor, str) else json.dumps(cursor)


def rows_of(
    listing: Callable[[str, Optional[str], int], Any],
    asked: JSONDict,
    *,
    not_after: Optional[str] = None,
    at_once: int = ROWS_AT_ONCE,
) -> Iterator[JSONDict]:
    """Every row of a list, newest first. A page is read when it is come to: who stops early reads no more.

    `not_after` (RFC 3339): begin with the rows that were not changed after that time.
    """
    cursor = json.dumps({"version": "v1", "last_ts": not_after, "last_id": ""}) if not_after else None
    while True:
        said = listing(json.dumps(asked), cursor, at_once)
        page = json.loads(said) if isinstance(said, (str, bytes)) else said
        rows = (page.get("items") if isinstance(page, dict) else None) or []
        yield from rows
        cursor = next_page_cursor(page)
        if not rows or not cursor:
            return
