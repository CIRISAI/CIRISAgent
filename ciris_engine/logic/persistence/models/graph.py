"""Graph persistence layer — 2.9.0 absorption into ciris-persist.

Pre-2.9.0 this module was the agent's sqlite-direct CRUD over `graph_nodes`
and `graph_edges`. Post-2.9.0 every function routes through the
`ciris-persist` Engine — agent owns the typing, persist owns the storage.

ServiceInitializer calls `set_persist_engine(engine)` after the post-A0a
migration (CIRISAgent#763 Lane A) wires `cirisgraph_*` with the agent's
existing data. After that, all callers of this module talk to persist
transparently.

`db_path` arguments are accepted for signature compatibility but ignored
— persist's Engine owns its own DSN. Tests that need to redirect storage
construct their own Engine and call `set_persist_engine` directly.

Note: `cirisgraph_delete_node(hard=True)` cascades to remove all connected
edges, so the previous edge-level delete helpers (`delete_graph_edge`,
`delete_edges_for_node`) were redundant raw-sqlite3 fallbacks. They were
removed during the 2.9.0 cleanup pass after verifying no production code
or test invoked them — the memory service's forget path now relies on
the hard-delete cascade entirely (closes the last raw-sqlite3 writer on
persist's cirisgraph_edges table).
"""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, List, Mapping, Optional, Tuple, Union

from ciris_engine.constants import UTC_TIMEZONE_SUFFIX
from ciris_engine.logic.persistence._substrate import Engine, NotFound  # one-wheel seam (#896)

from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.services.graph_core import (
    GraphEdge,
    GraphEdgeAttributes,
    GraphNode,
    GraphScope,
    NodeType,
)
from ciris_engine.logic.persistence.db.paging import next_page_cursor
from ciris_engine.logic.persistence.store_writes import store_writes

logger = logging.getLogger(__name__)

#: The node of a person is named after them.
_PERSON_PREFIX = "user/"

#: What a node's attributes have to hold, as in `MemorySearchFilter.attribute_values`.
AttributeValues = Mapping[str, Union[str, int, float, bool]]


# ---------------------------------------------------------------------------
# Module-level Engine singleton.
# ---------------------------------------------------------------------------

_engine: Optional[Engine] = None
_engine_dsn: Optional[str] = None


def set_persist_engine(engine: Engine, dsn: Optional[str] = None) -> None:
    """Wire the agent's PersistEngine into the persistence module.

    Called by ServiceInitializer post-A0a on first 2.9.0 boot. After this
    call, every function in this module routes through persist's typed
    API instead of legacy sqlite. The DSN argument is informational —
    used in error messages — and may be `None` for in-memory engines.
    """
    global _engine, _engine_dsn
    _engine = engine
    _engine_dsn = dsn
    # REDACT. GHSA-jghc-9g86-xg7c: a PostgreSQL DSN carries live credentials
    # (postgresql://user:password@host/db) and this line put them on stdout and
    # into the log file on every boot. SQLite DSNs are just paths, which is why
    # this went unnoticed — the fleet's Postgres agents were the exposed ones.
    from ciris_engine.logic.persistence.db.core import _redact_dsn

    logger.info("persist engine wired into persistence.models.graph (dsn=%s)", _redact_dsn(str(dsn)))


def _get_engine() -> Engine:
    """Return the wired engine; raise if not yet set."""
    if _engine is None:
        raise RuntimeError(
            "persist engine not initialized. Call "
            "`ciris_engine.logic.persistence.models.graph.set_persist_engine(engine)` "
            "before any graph operation (typically via ServiceInitializer)."
        )
    return _engine


def get_persist_engine() -> Optional[Engine]:
    """Public accessor — returns the wired engine, or None if not yet set.

    Services outside the persistence module use this to call persist's
    non-graph APIs (federation directory, audit chain, secrets, etc.).
    Returns None rather than raising so callers can short-circuit
    cleanly before the engine is wired (e.g., during early boot).
    """
    return _engine


def on_postgres() -> bool:
    """Whether the wired store is a PostgreSQL one."""
    from ciris_engine.logic.persistence.db.core import _is_postgres_dsn

    return _is_postgres_dsn(str(_engine_dsn or ""))


def store_file() -> Optional[Path]:
    """The database file of the wired SQLite store."""
    _, scheme, path = str(_engine_dsn or "").partition("sqlite:///")
    return Path(path) if scheme and path else None


# ---------------------------------------------------------------------------
# Scope mapping. Agent's GraphScope enum uses lowercase values ('local',
# 'community', 'identity', 'environment'); persist's `NodeFilter` /
# `GraphScope` enum is UPPERCASE per the CHECK constraint on
# `cirisgraph_nodes.scope`.
# ---------------------------------------------------------------------------

_SCOPE_TO_PERSIST = {
    "local": "LOCAL",
    "community": "COMMUNITY",
    "identity": "IDENTITY",
    "environment": "ENVIRONMENT",
}
_SCOPE_FROM_PERSIST = {v: k for k, v in _SCOPE_TO_PERSIST.items()}


def _to_persist_scope(scope: GraphScope) -> str:
    return _SCOPE_TO_PERSIST[scope.value]


def _from_persist_scope(scope_str: str) -> GraphScope:
    return GraphScope(_SCOPE_FROM_PERSIST[scope_str])


# ---------------------------------------------------------------------------
# JSON helpers.
# ---------------------------------------------------------------------------

class DateTimeEncoder(json.JSONEncoder):
    """Custom JSON encoder that handles datetime objects and Pydantic models."""

    def default(self, obj: Any) -> Any:
        if isinstance(obj, datetime):
            return obj.isoformat()
        if hasattr(obj, "model_dump"):
            return obj.model_dump()
        if hasattr(obj, "dict"):
            return obj.dict()
        return super().default(obj)


def parse_json_field(value: Any) -> Any:
    """Parse a JSON field that may already be a dict (persist auto-parses)
    or still a JSON string (raw column read)."""
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        return json.loads(value) if value else {}
    return {}


def _ensure_tz(iso_str: Optional[str]) -> Optional[str]:
    """Ensure an ISO datetime string carries a timezone suffix.

    Persist's RFC 3339 decoder rejects naive datetimes (e.g.
    `'2026-05-16T11:34:09.731717'`). When `datetime.now().isoformat()`
    produces a naive string, append `Z` so persist treats it as UTC.
    """
    if not iso_str:
        return iso_str
    if iso_str.endswith("Z"):
        return iso_str
    # Look for ±HH:MM or ±HHMM at the tail
    if len(iso_str) >= 6 and iso_str[-6] in "+-" and iso_str[-3] == ":":
        return iso_str
    if len(iso_str) >= 5 and iso_str[-5] in "+-" and iso_str[-3].isdigit():
        return iso_str
    return iso_str + "Z"


def _attributes_to_payload(attrs: Any) -> Any:
    """Normalize attributes to a JSON-serializable dict for persist's
    `attributes` payload field. Persist json.dumps it once on the way to
    storage; passing a pre-encoded JSON string would double-encode."""
    if attrs is None:
        return {}
    if hasattr(attrs, "model_dump"):
        attrs = attrs.model_dump()
    if isinstance(attrs, dict):
        # Round-trip through DateTimeEncoder to coerce datetimes; result
        # is a plain dict persist can json.dumps once.
        return json.loads(json.dumps(attrs, cls=DateTimeEncoder))
    if isinstance(attrs, str):
        # Caller already serialized — try to parse so persist gets a
        # dict, not a string. Fall back to empty dict on parse failure.
        try:
            return json.loads(attrs)
        except Exception:
            return {}
    return json.loads(json.dumps(attrs, cls=DateTimeEncoder))


def _node_from_persist_json(blob: Any) -> GraphNode:
    """Reshape persist's GraphNode JSON response into the agent's
    GraphNode pydantic model. Accepts either persist's JSON string
    response or a pre-parsed dict (some substrates return JSON, some
    return dicts directly via PyO3)."""
    d = json.loads(blob) if isinstance(blob, str) else blob
    attrs_field = d.get("attributes")
    if isinstance(attrs_field, str):
        attrs = json.loads(attrs_field) if attrs_field else {}
    else:
        attrs = attrs_field or {}
    return GraphNode(
        id=d["node_id"],
        type=d["node_type"],
        scope=_from_persist_scope(d["scope"]),
        attributes=attrs,
        version=d.get("version", 1),
        updated_by=d.get("updated_by", "system"),
        updated_at=d.get("updated_at"),
    )


def _edge_from_persist_json(blob: Any, fallback_scope: Optional[GraphScope] = None) -> GraphEdge:
    """Reshape persist's GraphEdge JSON response into the agent's
    GraphEdge pydantic model."""
    d = json.loads(blob) if isinstance(blob, str) else blob
    attrs_field = d.get("attributes")
    if isinstance(attrs_field, str):
        attrs = json.loads(attrs_field) if attrs_field else {}
    else:
        attrs = attrs_field or {}
    valid_attrs = {k: attrs[k] for k in ("created_at", "context") if k in attrs}
    scope_str = d.get("scope")
    scope = _from_persist_scope(scope_str) if scope_str else (fallback_scope or GraphScope.LOCAL)
    # persist omits `weight` when the edge has none (Option<f64>); passing None
    # into the agent's float field failed every such edge (2.18.0 scouts).
    weight = d.get("weight")
    return GraphEdge(
        source=d["source_node_id"],
        target=d["target_node_id"],
        relationship=d["relationship"],
        scope=scope,
        **({"weight": weight} if weight is not None else {}),
        attributes=GraphEdgeAttributes(**valid_attrs) if valid_attrs else GraphEdgeAttributes(),
    )


# ---------------------------------------------------------------------------
# Node CRUD.
# ---------------------------------------------------------------------------

def add_graph_node(
    node: GraphNode,
    time_service: TimeServiceProtocol

) -> str:
    """Insert or update a graph node, merging attributes if it exists.

    Goes through `engine.cirisgraph_upsert_node`. Optimistic concurrency
    via `expected_version` — if the row exists we pass its current
    version; otherwise 0.

    When a new USER node is inserted for somebody who has no agreement yet,
    their TEMPORARY one is created with it (recursively through this same
    function), so that nobody is remembered without an end.
    """
    engine = _get_engine()
    scope_str = _to_persist_scope(node.scope)

    # Lazy wall-clock: persist's decoder requires non-null updated_at /
    # created_at, but only ask time_service.now() if we actually need it
    # AND it returns something usable. Tests sometimes pass AsyncMock
    # time_services whose .now() returns a coroutine that breaks
    # .isoformat() — fall back to a fresh tz-aware now() in that case.
    def _wall_clock_iso() -> str:
        if time_service is not None:
            try:
                v = time_service.now()
                if hasattr(v, "isoformat"):
                    return str(v.isoformat())
            except Exception as exc:
                # A misbehaving time_service (e.g. an AsyncMock whose .now()
                # returns a coroutine) must never block a persist write —
                # fall through to a fresh wall-clock now() below.
                logger.debug("time_service.now() unusable, using wall clock: %s", exc)
        return datetime.now(timezone.utc).isoformat()

    new_attrs_dict: Any
    if hasattr(node.attributes, "model_dump"):
        new_attrs_dict = node.attributes.model_dump()
    elif isinstance(node.attributes, dict):
        new_attrs_dict = node.attributes
    else:
        new_attrs_dict = {}

    # Optimistic concurrency: read-then-upsert. Merge attributes when the
    # row exists so existing keys aren't lost (matches legacy semantics).
    # Persist returns None (not raise NotFound) when the row is missing.
    expected_version = 0
    existing_node = False
    existing_created_at: Optional[str] = None
    try:
        existing_blob = engine.cirisgraph_get_node(node.id, scope_str)
        if existing_blob is not None:
            existing = json.loads(existing_blob) if isinstance(existing_blob, str) else existing_blob
            existing_node = True
            expected_version = existing.get("version", 0)
            existing_created_at = existing.get("created_at")
            existing_attrs_field = existing.get("attributes")
            if isinstance(existing_attrs_field, str):
                existing_attrs = json.loads(existing_attrs_field) if existing_attrs_field else {}
            else:
                existing_attrs = existing_attrs_field or {}
            if isinstance(existing_attrs, dict) and isinstance(new_attrs_dict, dict):
                new_attrs_dict = {**existing_attrs, **new_attrs_dict}
    except NotFound:
        existing_node = False
    except Exception:
        logger.exception("read-before-upsert failed for node %s/%s", node.id, node.scope.value)
        existing_node = False

    if isinstance(node.updated_at, str):
        updated_at_str = node.updated_at
    elif node.updated_at is not None:
        updated_at_str = node.updated_at.isoformat()
    else:
        updated_at_str = _wall_clock_iso()

    # Pass attributes as a dict — persist json.dumps it once when
    # storing. Passing a pre-encoded JSON string double-encodes
    # (column ends up containing '"{\\"key\\":...}"' instead of '{"key":...}').
    # Round-trip through DateTimeEncoder + json.loads coerces datetime
    # values to ISO strings while keeping the outer shape as a dict.
    attrs_for_payload = json.loads(json.dumps(new_attrs_dict, cls=DateTimeEncoder))

    payload = {
        "node_id": node.id,
        "scope": scope_str,
        "node_type": node.type.value,
        "attributes": attrs_for_payload,
        "version": (expected_version + 1) if existing_node else (node.version or 1),
        "updated_by": node.updated_by or "system",
        # Both updated_at and created_at must be RFC 3339 (tz-aware);
        # _ensure_tz appends 'Z' if the caller's isoformat was naive.
        "updated_at": _ensure_tz(updated_at_str),
        # Required by persist's GraphNode decoder. On update we preserve
        # the existing created_at; on insert we stamp now. Persist may
        # override with its own now() anyway (see CIRISPersist#49).
        "created_at": _ensure_tz(existing_created_at if existing_node else _wall_clock_iso()),
    }

    try:
        engine.cirisgraph_upsert_node(json.dumps(payload), expected_version)
    except Exception as exc:
        store_writes.failed(exc)
        logger.exception("Failed to upsert graph node %s/%s", node.id, node.scope.value)
        raise
    store_writes.taken()

    if not existing_node and node.type == NodeType.USER:
        _give_new_person_an_agreement(node, time_service)

    return node.id


def _give_new_person_an_agreement(node: GraphNode, time_service: TimeServiceProtocol) -> None:
    """The record the consent service reads, ``consent/<person>``, for somebody the agent has a USER node of."""
    from ciris_engine.logic.persistence.models.agreements import begin_agreement
    from ciris_engine.schemas.consent.agreement import TEMPORARY_TERM

    person = node.id[len(_PERSON_PREFIX) :] if node.id.startswith(_PERSON_PREFIX) else ""
    if not person:
        return
    try:
        until = time_service.now() + TEMPORARY_TERM
        if begin_agreement(person, until, "Default TEMPORARY consent on user creation", time_service):
            logger.info("A new person has a TEMPORARY agreement")
    except Exception as e:
        logger.warning("Could not create the agreement of a new person: %s", e)


def get_graph_node(
    node_id: str,
    scope: GraphScope

) -> Optional[GraphNode]:
    """Fetch a single graph node by (node_id, scope). None on miss.

    Persist's `cirisgraph_get_node` returns None on miss (not raises) — we
    accept both shapes defensively.
    """
    engine = _get_engine()
    try:
        blob = engine.cirisgraph_get_node(node_id, _to_persist_scope(scope))
        if blob is None:
            return None
        return _node_from_persist_json(blob)
    except NotFound:
        return None
    except Exception:
        logger.exception("get_graph_node failed for %s/%s", node_id, scope.value)
        return None


def delete_graph_node(
    node_id: str,
    scope: GraphScope

) -> int:
    """Delete a graph node. Returns 1 if deleted, 0 if not found."""
    engine = _get_engine()
    try:
        # hard=True: actually remove the row (vs soft-delete which persist
        # may support for cirislens audit retention — not our concern here).
        # It answers False for a node that is not there, and raises nothing.
        return 1 if engine.cirisgraph_delete_node(node_id, _to_persist_scope(scope), True) else 0
    except NotFound:
        return 0
    except Exception:
        logger.exception("delete_graph_node failed for %s/%s", node_id, scope.value)
        return 0


# ---------------------------------------------------------------------------
# Edge CRUD.
# ---------------------------------------------------------------------------

def add_graph_edge(edge: GraphEdge) -> str:
    """Insert or update a graph edge. Deterministic edge_id:
    `{source}->{target}->{relationship}` (matches legacy semantics)."""
    engine = _get_engine()
    edge_id = f"{edge.source}->{edge.target}->{edge.relationship}"
    # Pull created_at from attributes if the caller provided one (legacy
    # GraphEdgeAttributes uses created_at); otherwise stamp now. Persist
    # may override (see CIRISPersist#49) but the field is required by
    # the decoder either way.
    attrs_obj = edge.attributes
    created_at: Optional[str] = None
    if attrs_obj is not None:
        if hasattr(attrs_obj, "created_at"):
            ca = getattr(attrs_obj, "created_at", None)
            if ca is not None:
                created_at = ca.isoformat() if hasattr(ca, "isoformat") else str(ca)
        elif isinstance(attrs_obj, dict):
            ca = attrs_obj.get("created_at")
            if ca is not None:
                created_at = ca.isoformat() if hasattr(ca, "isoformat") else str(ca)
    if created_at is None:
        created_at = datetime.now(timezone.utc).isoformat()

    payload = {
        "edge_id": edge_id,
        "source_node_id": edge.source,
        "target_node_id": edge.target,
        "scope": _to_persist_scope(edge.scope),
        "relationship": edge.relationship,
        "weight": edge.weight,
        "attributes": _attributes_to_payload(edge.attributes),
        "created_at": _ensure_tz(created_at),
    }
    try:
        engine.cirisgraph_upsert_edge(json.dumps(payload))
    except Exception:
        logger.exception("Failed to upsert graph edge %s", edge_id)
        raise
    return edge_id


def get_edges_for_node(
    node_id: str,
    scope: Optional[GraphScope] = None

) -> List[GraphEdge]:
    """Get edges connected to a node. If scope is None, queries all 4
    scopes and merges — persist requires a scope per call."""
    engine = _get_engine()
    edges: List[GraphEdge] = []
    scopes = [scope] if scope is not None else [
        GraphScope.LOCAL, GraphScope.COMMUNITY, GraphScope.IDENTITY, GraphScope.ENVIRONMENT,
    ]
    for s in scopes:
        try:
            blob = engine.cirisgraph_get_edges_for_node(
                node_id, _to_persist_scope(s), "both", None
            )
            arr = json.loads(blob) if isinstance(blob, str) else blob
            for item in arr or []:
                edges.append(_edge_from_persist_json(item, fallback_scope=s))
        except NotFound:
            continue
        except Exception:
            logger.exception("get_edges_for_node failed for %s/%s", node_id, s.value)
    return edges


def get_edges_for_nodes_batch(
    node_ids: List[str],
    scope: Optional[GraphScope] = None

) -> List[GraphEdge]:
    """Get edges for multiple nodes, deduplicated by (source, target, relationship).

    Persist doesn't expose a batch edge query, so we iterate
    `cirisgraph_get_edges_for_node` per node_id. Cost is linear in
    len(node_ids); for hot paths this could justify an upstream ask."""
    if not node_ids:
        return []
    seen: set[tuple[str, str, str]] = set()
    out: List[GraphEdge] = []
    for nid in node_ids:
        for e in get_edges_for_node(nid, scope=scope):
            key = (e.source, e.target, e.relationship)
            if key in seen:
                continue
            seen.add(key)
            out.append(e)
    return out


# ---------------------------------------------------------------------------
# Node listing / querying.
# ---------------------------------------------------------------------------

def _query_nodes_paged(
    persist_scope: str,
    node_type: Optional[str],
    limit: int,
    attributes: Optional[AttributeValues] = None,
) -> List[GraphNode]:
    """Walk persist's cursor-paged node listing until we have `limit`
    rows or exhaust the page chain. The store itself leaves out nodes
    without these `attributes`, so `limit` counts nodes that have them."""
    engine = _get_engine()
    out: List[GraphNode] = []
    cursor: Optional[str] = None  # persist's ListCursor, JSON-encoded
    remaining = limit
    while remaining > 0:
        filt: dict[str, Any] = {"scope": persist_scope}
        if node_type is not None:
            filt["node_type"] = node_type
        if attributes:
            filt["attributes_contains"] = dict(attributes)
        page_size = min(remaining, 100)
        blob = engine.cirisgraph_query_nodes(
            json.dumps(filt),
            cursor,
            page_size,
        )
        page = json.loads(blob) if isinstance(blob, str) else blob
        items = page.get("items", []) if isinstance(page, dict) else []
        for it in items:
            try:
                out.append(_node_from_persist_json(it))
            except Exception:
                logger.exception("Failed to parse persist node row")
        if not items:
            break
        remaining -= len(items)
        cursor = next_page_cursor(page)
        if not cursor:
            break
    return out


def walk_nodes_with_age(scope: GraphScope, node_type: str) -> Iterator[Tuple[GraphNode, Optional[datetime]]]:
    """Every node of a type in a scope, with the moment it was first stored (None where that cannot be read).

    An update merges new attributes into the old ones, so a node's age is that of the oldest thing in it."""
    engine = _get_engine()
    cursor: Optional[str] = None
    while True:
        blob = engine.cirisgraph_query_nodes(
            json.dumps({"scope": _to_persist_scope(scope), "node_type": node_type}), cursor, 500)
        page = json.loads(blob) if isinstance(blob, str) else blob
        items = page.get("items", []) if isinstance(page, dict) else []
        for item in items:
            try:
                node = _node_from_persist_json(item)
            except Exception:
                logger.exception("Failed to parse persist node row")
                continue
            try:
                stored = datetime.fromisoformat(str(item.get("created_at")).replace("Z", UTC_TIMEZONE_SUFFIX))
            except ValueError:
                stored = None
            yield node, stored
        cursor = next_page_cursor(page)
        if not items or not cursor:
            return


def get_all_graph_nodes(
    scope: Optional[GraphScope] = None,
    node_type: Optional[str] = None,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
    attributes: Optional[AttributeValues] = None,
) -> List[GraphNode]:
    """Return all graph nodes matching the filter.

    Persist requires `scope` on every query (AV-47). When the caller
    passes None, we walk all 4 scopes and merge. `offset` is honored via
    in-Python slicing because persist uses opaque cursors rather than
    integer offsets — callers that rely on heavy offsets should switch
    to cursor pagination directly. `attributes`: only nodes that have each
    of these top-level attributes with this value.
    """
    effective_limit = limit if limit is not None else 1000
    scopes = [scope] if scope is not None else [
        GraphScope.LOCAL, GraphScope.COMMUNITY, GraphScope.IDENTITY, GraphScope.ENVIRONMENT,
    ]
    nodes: List[GraphNode] = []
    for s in scopes:
        try:
            nodes.extend(_query_nodes_paged(_to_persist_scope(s), node_type, effective_limit, attributes))
        except Exception:
            logger.exception("get_all_graph_nodes scope-walk failed for %s", s.value)
    if offset:
        nodes = nodes[offset:]
    if limit is not None:
        nodes = nodes[:limit]
    return nodes


def get_nodes_by_type(
    node_type: str,
    scope: Optional[GraphScope] = None,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
    attributes: Optional[AttributeValues] = None,
) -> List[GraphNode]:
    """Return all nodes of a given type — thin wrapper over `get_all_graph_nodes`."""
    return get_all_graph_nodes(
        scope=scope, node_type=node_type, limit=limit, offset=offset, attributes=attributes)
