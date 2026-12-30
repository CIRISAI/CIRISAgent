"""Graph persistence layer — 2.9.0 absorption into ciris-persist.

Pre-2.9.0 this module was the agent's sqlite-direct CRUD over `graph_nodes`
and `graph_edges`. Post-2.9.0 every function routes through the
`ciris-persist` Engine — agent owns the typing, persist owns the storage.

`initialize_database` calls `set_persist_engine(engine)` once the engine is
made. After that, all callers of this module talk to persist transparently.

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
from ciris_engine.logic.persistence._substrate import Conflict, Engine, NotFound  # one-wheel seam (#896)

from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.persistence.agent_records import AgentPut, StoredNode
from ciris_engine.schemas.services.graph_core import (
    GraphEdge,
    GraphEdgeAttributes,
    GraphNode,
    GraphScope,
    NodeType,
)
from ciris_engine.logic.persistence.db.paging import next_page_cursor
from ciris_engine.logic.persistence.models.kept_nodes import is_kept, looks_like_a_note
from ciris_engine.logic.persistence.store_writes import store_writes
from ciris_engine.schemas.types import JSONDict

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

    After this call, every function in this module routes through persist's
    typed API. The DSN argument is informational — used in error messages —
    and may be `None` for in-memory engines.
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

#: Every scope a node can be in, in persist's words.
PERSIST_SCOPES = tuple(_SCOPE_FROM_PERSIST)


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

#: How often a write is made again over a node that changed while it was being made.
ATTEMPTS = 5

#: Why a node the agent keeps has no record where trying again will not make one. For the other reasons (nobody owns
#: the agent yet, its key's record has ended) every node is put again once there can be records
#: (``persistence.models.agent_graph``).
STAYS_HERE = frozenset({"too_large", "newer_form"})

#: Why an edge is not written at all.
NODE_FORGOTTEN = "node_forgotten"


def keeps_records(engine: Engine) -> bool:
    """Whether this wheel records what the agent keeps (ciris-server 0.7.11). Until the pinned one does, every node is
    this store's alone, as it always was."""
    return callable(getattr(type(engine), "agent_graph_put_node", None))


def _wall_clock_iso(time_service: Optional[TimeServiceProtocol]) -> str:
    """The time service's now, or a fresh one: tests pass AsyncMock time services whose ``now()`` is a coroutine, and a
    misbehaving one must never block a persist write."""
    if time_service is not None:
        try:
            v = time_service.now()
            if hasattr(v, "isoformat"):
                return str(v.isoformat())
        except Exception as exc:
            logger.debug("time_service.now() unusable, using wall clock: %s", exc)
    return datetime.now(timezone.utc).isoformat()


def _stored(blob: Any) -> StoredNode:
    """What persist answers for a node: its JSON, or already a dict."""
    return StoredNode.model_validate_json(blob) if isinstance(blob, str) else StoredNode.model_validate(blob)


def _node_before(engine: Engine, node: GraphNode) -> Optional[StoredNode]:
    """The node as the store has it, before it is written over. Persist answers None, and raises nothing, for a row
    that is not there."""
    try:
        blob = engine.cirisgraph_get_node(node.id, _to_persist_scope(node.scope))
        return None if blob is None else _stored(blob)
    except NotFound:
        return None
    except Exception:
        logger.exception("read-before-upsert failed for node %s/%s", node.id, node.scope.value)
        return None


def _is_later(iso_str: str, than: Optional[str]) -> bool:
    """Whether one RFC 3339 time is later than another; False where either cannot be read."""
    try:
        a, b = (datetime.fromisoformat(str(_ensure_tz(t)).replace("Z", "+00:00")) for t in (iso_str, than))
        return a > b
    except ValueError:
        return False


def _said_at(
    node: GraphNode, before: Optional[StoredNode], kept: bool, time_service: Optional[TimeServiceProtocol]
) -> str:
    """The time a write is dated.

    Of a node the agent keeps, each attribute stands as it was said last, in whichever place that was. A change dated
    no later than the node it is made to would lose to it, so it is dated now."""
    if node.updated_at is None:
        return _wall_clock_iso(time_service)
    given = node.updated_at if isinstance(node.updated_at, str) else node.updated_at.isoformat()
    if kept and before is not None and not _is_later(given, before.updated_at):
        return datetime.now(timezone.utc).isoformat()
    return given


def _payload_over(
    node: GraphNode, before: Optional[StoredNode], kept: bool, time_service: Optional[TimeServiceProtocol]
) -> JSONDict:
    """The node as persist takes it, its attributes merged into the stored ones, which are not lost."""
    attributes: Any = node.attributes
    if hasattr(attributes, "model_dump"):
        attributes = attributes.model_dump()
    elif not isinstance(attributes, dict):
        attributes = {}
    if before is not None and isinstance(before.attributes, dict):
        attributes = {**before.attributes, **attributes}
    return {
        "node_id": node.id,
        "scope": _to_persist_scope(node.scope),
        "node_type": node.type.value,
        # A dict: persist json.dumps it once when storing, and a pre-encoded JSON string would be encoded twice (the
        # column held '"{\\"key\\":...}"' instead of '{"key":...}'). The round trip coerces datetimes to ISO strings.
        "attributes": json.loads(json.dumps(attributes, cls=DateTimeEncoder)),
        "version": (before.version + 1) if before is not None else (node.version or 1),
        "updated_by": node.updated_by or "system",
        # Both times must be RFC 3339 with a zone: _ensure_tz appends 'Z' to a naive one.
        "updated_at": _ensure_tz(_said_at(node, before, kept, time_service)),
        # Persist's decoder requires it. An update keeps the stored one, an insert stamps now. Persist may override it
        # with its own now() anyway (see CIRISPersist#49).
        "created_at": _ensure_tz(before.created_at if before is not None else _wall_clock_iso(time_service)),
    }


def _stayed_out(put: AgentPut) -> None:
    """Once there can be records again, everything the agent keeps is put once more, and this with it."""
    if put.reason not in STAYS_HERE and put.reason != NODE_FORGOTTEN:
        from ciris_engine.logic.persistence.models.agent_graph import something_stayed_out

        something_stayed_out()


def _put_kept_node(engine: Engine, payload: JSONDict, expected_version: int) -> None:
    """Write a node the agent keeps in every place it runs in: into this store's graph, and into its record."""
    put = AgentPut.model_validate_json(engine.agent_graph_put_node(json.dumps(payload), expected_version))
    if not put.recorded:
        level = logging.WARNING if put.reason in STAYS_HERE else logging.DEBUG
        logger.log(level, "node %s/%s is on this device alone: %s", payload["node_id"], payload["scope"], put.reason)
        _stayed_out(put)


def _write_node(node: GraphNode, time_service: Optional[TimeServiceProtocol]) -> bool:
    """Write the node over what the store has. Whether it was there before.

    What is read is not locked: another writer here, or another place's words brought to this graph, can come in
    between. Persist refuses the write then, and it is made again over what is there now."""
    engine = _get_engine()
    kept = is_kept(node.type, node.id) and keeps_records(engine)
    for attempt in range(1, ATTEMPTS + 1):
        before = _node_before(engine, node)
        payload = _payload_over(node, before, kept, time_service)
        # Optimistic concurrency: the version that was read, 0 for a node that is new.
        expected_version = before.version if before is not None else 0
        try:
            if kept:
                _put_kept_node(engine, payload, expected_version)
            else:
                engine.cirisgraph_upsert_node(json.dumps(payload), expected_version)
        except Conflict:
            if attempt < ATTEMPTS:
                logger.debug("node %s/%s changed while it was written: once more", node.id, node.scope.value)
                continue
            raise
        return before is not None
    raise RuntimeError("unreachable: the last attempt returns or raises")


def add_graph_node(node: GraphNode, time_service: TimeServiceProtocol) -> str:
    """Insert or update a graph node, merging attributes if it exists.

    A node the agent keeps in every place it runs in (``kept_nodes.is_kept``) goes into its record as well.

    When a new USER node is inserted for somebody who has no agreement yet,
    their TEMPORARY one is created with it (recursively through this same
    function), so that nobody is remembered without an end.
    """
    _get_engine()  # not wired yet: said as that, and not counted as a failed write
    try:
        existing_node = _write_node(node, time_service)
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


def get_graph_node(node_id: str, scope: GraphScope) -> Optional[GraphNode]:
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


def _kept_here(engine: Engine, node_id: str, scope_str: str) -> Optional[bool]:
    """Whether the node this store has under an id is one the agent keeps; None where it has none."""
    blob = engine.cirisgraph_get_node(node_id, scope_str)
    if blob is None:
        return None
    try:
        return is_kept(NodeType(_stored(blob).node_type), node_id)
    except ValueError:  # a type this agent does not know
        return False


def delete_graph_node(node_id: str, scope: GraphScope) -> int:
    """Delete a graph node with its edges. Returns 1 if deleted, 0 if not found.

    A node the agent keeps is forgotten: its content goes from every place the agent runs in, with whatever another of
    them wrote of it without knowing."""
    engine = _get_engine()
    scope_str = _to_persist_scope(scope)
    try:
        if keeps_records(engine) and _kept_here(engine, node_id, scope_str) is not False:
            return 1 if engine.agent_graph_forget_node(node_id, scope_str) else 0
        # hard=True: actually remove the row (vs soft-delete which persist
        # may support for cirislens audit retention — not our concern here).
        # It answers False for a node that is not there, and raises nothing.
        return 1 if engine.cirisgraph_delete_node(node_id, scope_str, True) else 0
    except NotFound:
        return 0
    except Exception:
        logger.exception("delete_graph_node failed for %s/%s", node_id, scope.value)
        return 0


# ---------------------------------------------------------------------------
# Edge CRUD.
# ---------------------------------------------------------------------------


def end_is_kept(engine: Engine, node_id: str, scope_str: str) -> bool:
    """Whether an end of an edge is a node the agent keeps. The node can be in another scope than the edge, or be none
    at all (the dream links its aspirations to the name ``agent_identity``): then its id has to say it."""
    for scope in sorted(PERSIST_SCOPES, key=lambda s: s != scope_str):
        kept = _kept_here(engine, node_id, scope)
        if kept is not None:
            return kept
    return not looks_like_a_note(node_id)


def _put_kept_edge(engine: Engine, payload: JSONDict) -> None:
    """Write an edge between nodes the agent keeps: into this store's graph, and into its record."""
    put = AgentPut.model_validate_json(engine.agent_graph_put_edge(json.dumps(payload)))
    if put.reason == NODE_FORGOTTEN:
        raise ValueError("the agent has forgotten one of the nodes this edge connects")
    if not put.recorded:
        level = logging.WARNING if put.reason in STAYS_HERE else logging.DEBUG
        logger.log(level, "edge %s/%s is on this device alone: %s", payload["edge_id"], payload["scope"], put.reason)
        _stayed_out(put)


def add_graph_edge(edge: GraphEdge) -> str:
    """Insert or update a graph edge. Deterministic edge_id:
    `{source}->{target}->{relationship}` (matches legacy semantics).

    An edge between two nodes the agent keeps goes into a record too, and stays as it was first written."""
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

    scope_str = _to_persist_scope(edge.scope)
    payload = {
        "edge_id": edge_id,
        "source_node_id": edge.source,
        "target_node_id": edge.target,
        "scope": scope_str,
        "relationship": edge.relationship,
        "weight": edge.weight,
        "attributes": _attributes_to_payload(edge.attributes),
        "created_at": _ensure_tz(created_at),
    }
    try:
        if keeps_records(engine) and all(end_is_kept(engine, end, scope_str) for end in (edge.source, edge.target)):
            _put_kept_edge(engine, payload)
        else:
            engine.cirisgraph_upsert_edge(json.dumps(payload))
    except Exception:
        logger.exception("Failed to upsert graph edge %s", edge_id)
        raise
    return edge_id


def get_edges_for_node(node_id: str, scope: Optional[GraphScope] = None) -> List[GraphEdge]:
    """Get edges connected to a node. If scope is None, queries all 4
    scopes and merges — persist requires a scope per call."""
    engine = _get_engine()
    edges: List[GraphEdge] = []
    scopes = (
        [scope]
        if scope is not None
        else [
            GraphScope.LOCAL,
            GraphScope.COMMUNITY,
            GraphScope.IDENTITY,
            GraphScope.ENVIRONMENT,
        ]
    )
    for s in scopes:
        try:
            blob = engine.cirisgraph_get_edges_for_node(node_id, _to_persist_scope(s), "both", None)
            arr = json.loads(blob) if isinstance(blob, str) else blob
            for item in arr or []:
                edges.append(_edge_from_persist_json(item, fallback_scope=s))
        except NotFound:
            continue
        except Exception:
            logger.exception("get_edges_for_node failed for %s/%s", node_id, s.value)
    return edges


def get_edges_for_nodes_batch(node_ids: List[str], scope: Optional[GraphScope] = None) -> List[GraphEdge]:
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
            json.dumps({"scope": _to_persist_scope(scope), "node_type": node_type}), cursor, 500
        )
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
    scopes = (
        [scope]
        if scope is not None
        else [
            GraphScope.LOCAL,
            GraphScope.COMMUNITY,
            GraphScope.IDENTITY,
            GraphScope.ENVIRONMENT,
        ]
    )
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
    return get_all_graph_nodes(scope=scope, node_type=node_type, limit=limit, offset=offset, attributes=attributes)
