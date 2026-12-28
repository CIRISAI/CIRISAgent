from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union
from uuid import uuid4

from ciris_engine.constants import UTC_TIMEZONE_SUFFIX
from ciris_engine.logic.config import get_sqlite_db_full_path
from ciris_engine.logic.persistence import initialize_database
from ciris_engine.logic.persistence.models.graph import AttributeValues
from ciris_engine.logic.secrets.in_chat import hide_keys, replace_texts, texts_with_keys
from ciris_engine.logic.secrets.service import SecretsService
from ciris_engine.logic.services.base_graph_service import BaseGraphService, GraphNodeConvertible
from ciris_engine.logic.services.graph.agent_graph_watch import AgentGraphWatch
from ciris_engine.logic.utils.jsondict_helpers import get_dict, get_list, get_str
from ciris_engine.protocols.services import GraphMemoryServiceProtocol, MemoryService
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.runtime.memory import TimeSeriesDataPoint
from ciris_engine.schemas.secrets.service import DecapsulationContext
from ciris_engine.schemas.services.graph.attributes import AnyNodeAttributes, LogNodeAttributes, TelemetryNodeAttributes
from ciris_engine.schemas.services.graph.memory import MemorySearchFilter
from ciris_engine.schemas.services.graph_core import GraphEdge, GraphNode, GraphNodeAttributes, GraphScope, NodeType
from ciris_engine.schemas.services.operations import REASON_NOTHING_STORED, MemoryOpResult, MemoryOpStatus, MemoryQuery
from ciris_engine.schemas.types import JSONDict, JSONList, JSONValue

# No longer using psutil - resource_monitor handles process metrics


logger = logging.getLogger(__name__)


class DateTimeEncoder(json.JSONEncoder):
    """Custom JSON encoder that handles datetime objects and Pydantic models."""

    def default(self, obj: object) -> Union[str, JSONDict, JSONList, int, float, bool, None]:
        if isinstance(obj, datetime):
            return obj.isoformat()
        # Handle Pydantic models
        if hasattr(obj, "model_dump"):
            return obj.model_dump()  # type: ignore[no-any-return]
        # Handle any object with to_dict method
        if hasattr(obj, "to_dict"):
            return obj.to_dict()  # type: ignore[no-any-return]
        return super().default(obj)  # type: ignore[no-any-return]


class LocalGraphMemoryService(BaseGraphService, MemoryService, GraphMemoryServiceProtocol):
    """Graph memory backed by the persistence database."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        secrets_service: Optional[SecretsService] = None,
        time_service: Optional[TimeServiceProtocol] = None,
    ) -> None:
        # Initialize BaseGraphService - LocalGraphMemoryService doesn't use memory_bus
        super().__init__(memory_bus=None, time_service=time_service)

        import logging

        logger_temp = logging.getLogger(__name__)
        logger_temp.debug(f"LocalGraphMemoryService.__init__ - received db_path: {db_path!r}")

        self.db_path = db_path or get_sqlite_db_full_path()
        logger_temp.debug(f"LocalGraphMemoryService.__init__ - self.db_path set to: {self.db_path!r}")

        initialize_database(db_path=self.db_path)
        self.secrets_service = secrets_service  # Must be provided, not created here
        self._start_time: Optional[datetime] = None
        #: Says what the agent wrote in the other places it runs in, to whoever holds a copy of what it read here.
        self.agent_graph = AgentGraphWatch()

    async def memorize(self, node: GraphNode) -> "MemoryOpResult[GraphNode]":
        """Store a node with automatic secrets detection and processing."""
        self._track_request()
        try:
            # Process secrets in node attributes before storing
            processed_node = await self._process_secrets_for_memorize(node)

            from ciris_engine.logic.persistence.models import graph as persistence

            if self._time_service:
                # On a worker: the write signs the node and persists it, and
                # every LLM call memorizes several metric nodes -- about forty
                # writes per thought, which on the loop stalled everything else.
                await asyncio.to_thread(persistence.add_graph_node, processed_node, time_service=self._time_service)
            else:
                raise RuntimeError("TimeService is required for adding graph nodes")
            return MemoryOpResult[GraphNode](status=MemoryOpStatus.OK, data=processed_node)
        except Exception as e:
            logger.exception("Error storing node %s: %s", node.id, e)
            return MemoryOpResult[GraphNode](status=MemoryOpStatus.DENIED, error=str(e))

    async def recall(self, recall_query: MemoryQuery) -> List[GraphNode]:
        """Recall nodes from memory based on query."""
        self._track_request()
        try:
            from ciris_engine.logic.persistence import get_all_graph_nodes
            from ciris_engine.logic.persistence.models import graph as persistence

            logger.debug(
                f"Memory recall called with node_id='{recall_query.node_id}', scope={recall_query.scope}, type={recall_query.type}"
            )

            # Check if this is a wildcard query
            if recall_query.node_id in ["*", "%", "all"]:
                return await self._recall_wildcard(recall_query)
            else:
                return await self._recall_single_node(recall_query)

        except Exception as e:
            logger.exception("Error recalling nodes for query %s: %s", recall_query.node_id, e)
            return []

    async def _recall_wildcard(self, recall_query: MemoryQuery) -> List[GraphNode]:
        """Handle wildcard recall queries."""
        from ciris_engine.logic.persistence import get_all_graph_nodes

        logger.debug(f"Memory recall: wildcard query with scope {recall_query.scope}, type {recall_query.type}")

        # Use the new get_all_graph_nodes function
        nodes = get_all_graph_nodes(
            scope=recall_query.scope,
            node_type=recall_query.type.value if recall_query.type else None,
            limit=100,  # Reasonable default limit for wildcard queries
        )
        logger.debug(f"Wildcard query returned {len(nodes)} nodes")

        # Process secrets and edges for all nodes
        processed_nodes = []
        for node in nodes:
            processed_node = await self._process_node_for_recall(node, recall_query.include_edges)
            processed_nodes.append(processed_node)

        return processed_nodes

    async def _recall_single_node(self, recall_query: MemoryQuery) -> List[GraphNode]:
        """Handle single node recall queries."""
        from ciris_engine.logic.persistence.models import graph as persistence

        logger.debug(f"Memory recall: getting node {recall_query.node_id} scope {recall_query.scope}")
        stored = persistence.get_graph_node(recall_query.node_id, recall_query.scope)
        if not stored:
            return []

        # Process secrets in the node's attributes
        if stored.attributes:
            processed_attrs = await self._process_secrets_for_recall(stored.attributes, "recall")
            stored = GraphNode(
                id=stored.id,
                type=stored.type,
                scope=stored.scope,
                attributes=processed_attrs,
                version=stored.version,
                updated_by=stored.updated_by,
                updated_at=stored.updated_at,
            )

        # Handle edges if requested
        if recall_query.include_edges and recall_query.depth > 0:
            stored = await self._process_node_with_edges(stored, include_edges=True)

            # If depth > 1, fetch connected nodes recursively
            if recall_query.depth > 1:
                return await self._fetch_connected_nodes(stored, recall_query.depth)

        return [stored]

    async def _process_node_for_recall(self, node: GraphNode, include_edges: bool) -> GraphNode:
        """Process a single node for recall, handling secrets and edges."""
        # Process attributes - always returns dict for compatibility
        processed_attrs: JSONDict = {}
        if node.attributes:
            processed_attrs = await self._process_secrets_for_recall(node.attributes, "recall")

        # Create node with processed attributes
        processed_node = GraphNode(
            id=node.id,
            type=node.type,
            scope=node.scope,
            attributes=processed_attrs,
            version=node.version,
            updated_by=node.updated_by,
            updated_at=node.updated_at,
        )

        # Include edges if requested
        if include_edges:
            processed_node = await self._process_node_with_edges(processed_node, include_edges=True)

        return processed_node

    async def get_edges(self, node_id: str, scope: Optional[GraphScope] = None) -> List[GraphEdge]:
        """Get all edges connected to a node.

        Args:
            node_id: The node ID to get edges for
            scope: Optional scope filter. If None, returns edges from all scopes.

        Returns:
            List of GraphEdge objects
        """
        self._track_request()
        from ciris_engine.logic.persistence.models.graph import get_edges_for_node

        logger.debug(f"get_edges: node_id={node_id}, scope={scope}")
        edges = get_edges_for_node(node_id, scope=scope)
        logger.debug(f"get_edges: found {len(edges)} edges for node {node_id}")
        return edges

    async def forget(self, node: GraphNode) -> "MemoryOpResult[GraphNode]":
        """Forget a node and clean up any associated secrets."""
        self._track_request()
        try:
            # First retrieve the node to check for secrets
            from ciris_engine.logic.persistence.models import graph as persistence

            stored = persistence.get_graph_node(node.id, node.scope)
            if stored:
                self._process_secrets_for_forget(stored.attributes)

            from ciris_engine.logic.persistence.models import graph as persistence

            # A1 completion + corruption fix: persist's cirisgraph_delete_node
            # with hard=True cascades to remove all connected edges, so the
            # legacy raw-sqlite3 delete_edges_for_node call is redundant.
            # Dropping it closes the last raw-sqlite3 writer on persist's
            # cirisgraph_edges table — which was the root cause of CI's
            # "Invalid column type Text" / "database disk image is malformed"
            # corruption (concurrent raw-sqlite3 writes from this path
            # racing persist's sqlx writes across the same WAL).
            # On a worker, as memorize: what the agent keeps is signed away from every place it runs in.
            if await asyncio.to_thread(persistence.delete_graph_node, node.id, node.scope):
                return MemoryOpResult[GraphNode](status=MemoryOpStatus.OK, data=node)
            # Nothing was deleted, and this said OK: the agent told people it had forgotten what it had only looked
            # for under another id or in another scope.
            if persistence.get_graph_node(node.id, node.scope) is None:
                return MemoryOpResult[GraphNode](status=MemoryOpStatus.ERROR, reason=REASON_NOTHING_STORED)
            return MemoryOpResult[GraphNode](status=MemoryOpStatus.ERROR, error="the store did not delete the node")
        except Exception as e:
            logger.exception("Error forgetting node %s: %s", node.id, e)
            return MemoryOpResult[GraphNode](status=MemoryOpStatus.DENIED, error=str(e))

    async def export_identity_context(self) -> str:
        """
        Export agent identity context as formatted text.

        The core is ``agent/identity``, with every Wise Authority-approved
        amendment beside it in the description. This used to format whichever
        IDENTITY-scope node was newest, which is usually a telemetry snapshot
        (one is written per thought), and present it as the identity.
        """
        import asyncio

        from ciris_engine.logic.context.identity_amendments import amendment_from_node
        from ciris_engine.logic.formatters.identity import (
            amendment_texts,
            describe_with_amendments,
            format_agent_identity,
        )
        from ciris_engine.logic.persistence.models.graph import get_all_graph_nodes, get_graph_node

        def _query_identity() -> str:
            core = get_graph_node("agent/identity", GraphScope.IDENTITY)
            if core is None or not core.attributes:
                return ""
            attributes = core.attributes
            attrs = dict(attributes.model_dump() if hasattr(attributes, "model_dump") else attributes)
            nodes = get_all_graph_nodes(
                scope=GraphScope.IDENTITY, node_type=NodeType.IDENTITY_AMENDMENT.value, limit=100
            )
            amendments = [a for a in (amendment_from_node(n) for n in nodes) if a is not None]
            amendments.sort(key=lambda a: (a.granted_at, a.node_id))
            if amendments:
                # Read synchronously, so none is checked against its signed rows or
                # the profile: each renders labelled unverified (#1366, rc21 profile).
                attrs["description"] = describe_with_amendments(
                    str(attrs.get("description", "")), amendment_texts({"approved_amendments": amendments})
                )
            return format_agent_identity(attrs)

        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, _query_identity)

    async def _process_secrets_for_memorize(self, node: GraphNode) -> GraphNode:
        """A key in what is memorized goes to the secrets service, and the node holds its reference.

        Each text is looked at on its own: across the quotes of a JSON dump, a found key would take a piece of the
        structure with it. Settings are left alone, because an adapter keeps its access token there and reads it back.
        """
        if not node.attributes or node.type == NodeType.CONFIG:
            return node

        # Handle both dict and Pydantic model attributes
        if hasattr(node.attributes, "model_dump"):
            attributes_dict = node.attributes.model_dump()
        else:
            attributes_dict = node.attributes
        with_keys = texts_with_keys(attributes_dict)
        if not with_keys:
            return node
        if not self.secrets_service:
            logger.warning(
                f"Secrets service unavailable for memorize operation on node {node.id}. "
                f"A key in it is left out, and nobody can use it later."
            )

        without: Dict[str, str] = {}
        uuids: List[str] = []
        for text in with_keys:
            hidden = text
            if self.secrets_service:
                hidden, refs = await self.secrets_service.process_incoming_text(
                    text, source_message_id=f"memorize_{node.id}"
                )
                uuids.extend(ref.uuid for ref in refs)
            without[text] = hide_keys(hidden)  # also where the store can't lock it, or isn't there
        processed_attributes = replace_texts(attributes_dict, without)
        if uuids and isinstance(processed_attributes, dict):
            processed_attributes["secret_refs"] = [*get_list(processed_attributes, "secret_refs", []), *uuids]
            logger.info(f"Stored {len(uuids)} secret references in memory node {node.id}")

        return GraphNode(
            id=node.id,
            type=node.type,
            scope=node.scope,
            attributes=processed_attributes,
            version=node.version,
            updated_by=node.updated_by,
            updated_at=node.updated_at,
        )

    async def _process_secrets_for_recall(
        self, attributes: AnyNodeAttributes | GraphNodeAttributes | JSONDict, action_type: str
    ) -> JSONDict:
        """Process secrets in recalled attributes for potential decryption."""
        if not attributes:
            return {}

        # Convert GraphNodeAttributes to dict if needed
        attributes_dict: JSONDict
        if hasattr(attributes, "model_dump"):
            attributes_dict = attributes.model_dump()
        else:  # isinstance(attributes, dict)
            attributes_dict = attributes

        secret_refs = attributes_dict.get("secret_refs", [])
        if not secret_refs:
            return attributes_dict

        # Auto-decrypt policy: the Python filter (and its per-config
        # auto_decrypt_for_actions) is substrate-owned now; the agent keeps the
        # long-standing default — decapsulate only for outward-facing actions.
        should_decrypt = self.secrets_service is not None and action_type in ("speak", "tool")

        if should_decrypt:
            _attributes_str = json.dumps(attributes_dict, cls=DateTimeEncoder)

            if not self.secrets_service:
                logger.warning(
                    f"Secrets service unavailable for recall operation. "
                    f"Secrets will NOT be decrypted for action_type={action_type}. "
                    f"This may prevent proper secret handling."
                )
                return attributes_dict
            decapsulated_attributes = await self.secrets_service.decapsulate_secrets_in_parameters(
                action_type=action_type,
                action_params=attributes_dict,
                context=DecapsulationContext(action_type=action_type, thought_id="memory_recall", user_id="system"),
            )

            if decapsulated_attributes != attributes_dict:
                logger.info(f"Auto-decrypted secrets in recalled data for {action_type}")
                # Type assertion: decapsulate_secrets_in_parameters should return dict
                assert isinstance(decapsulated_attributes, dict)
                return decapsulated_attributes

        return attributes_dict

    def _process_secrets_for_forget(self, attributes: AnyNodeAttributes | GraphNodeAttributes | JSONDict) -> None:
        """Clean up secrets when forgetting a node."""
        if not attributes:
            return

        # Convert GraphNodeAttributes to dict if needed
        attributes_dict: JSONDict
        if hasattr(attributes, "model_dump"):
            attributes_dict = attributes.model_dump()
        else:  # isinstance(attributes, dict)
            attributes_dict = attributes

        # Check for secret references
        secret_refs = attributes_dict.get("secret_refs", [])
        if secret_refs:
            # Note: We don't automatically delete secrets on FORGET since they might be
            # referenced elsewhere. This would need to be a conscious decision by the agent.
            if isinstance(secret_refs, list):
                logger.info(f"Node being forgotten contained {len(secret_refs)} secret references")
            else:
                logger.info("Node being forgotten contained secret references")

            # Could implement reference counting here in the future if needed

    async def recall_timeseries(
        self,
        scope: str = "default",
        hours: int = 24,
        correlation_types: Optional[List[str]] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
    ) -> List[TimeSeriesDataPoint]:
        """
        Recall time-series data from TSDB graph nodes.

        Args:
            scope: The memory scope to search (mapped to TSDB tags)
            hours: Number of hours to look back (ignored if start_time/end_time provided)
            correlation_types: Optional filter by correlation types (for compatibility)
            start_time: Specific start time for the query (overrides hours)
            end_time: Specific end time for the query (defaults to now if not provided)

        Returns:
            List of time-series data points from graph nodes
        """
        self._track_request()
        try:
            # Calculate time window
            if not self._time_service:
                raise RuntimeError("TimeService is required for recall_timeseries")

            # Handle time range parameters
            if start_time and end_time:
                # Use explicit time range
                pass
            elif start_time and not end_time:
                # Start time provided, use now as end
                end_time = self._time_service.now()
            else:
                # Fall back to hours-based calculation (backward compatible)
                end_time = end_time or self._time_service.now()
                start_time = end_time - timedelta(hours=hours)

            # Query TSDB_DATA nodes directly from graph_nodes table
            # Run database query in thread pool to avoid blocking event loop

            loop = asyncio.get_event_loop()

            def _query_tsdb_nodes() -> List[Any]:
                # A1 completion: route through persist Engine instead of
                # raw sqlite3 on cirisgraph_nodes. The persist NodeFilter
                # honors scope + node_type but ignores time-range fields
                # (silently accepted but unfiltered), so we paginate by
                # cursor (DESC by recorded_at) and stop when we cross
                # start_time. Limit-1000 mirrors the legacy bound.
                from ciris_engine.logic.persistence.models.graph import get_persist_engine

                engine = get_persist_engine()
                if engine is None:
                    logger.warning("persist engine not wired — recall_timeseries returning empty")
                    return []

                persist_scope = scope.upper() if isinstance(scope, str) else scope
                filter_json = json.dumps({"scope": persist_scope, "node_type": "tsdb_data"})
                # last_ts at "future infinity" + empty last_id anchors at head;
                # persist returns DESC by recorded_at so newest matches first.
                last_ts = "9999-12-31T23:59:59Z"
                last_id = ""
                collected: List[Any] = []
                page_size = 200
                max_total = 1000  # parity with legacy LIMIT 1000

                while len(collected) < max_total:
                    cursor_json = json.dumps({"version": "v1", "last_ts": last_ts, "last_id": last_id})
                    raw = engine.cirisgraph_query_nodes(filter_json, cursor_json, page_size)
                    parsed = json.loads(raw) if isinstance(raw, str) else raw
                    items = (parsed.get("items") if isinstance(parsed, dict) else None) or []
                    if not items:
                        break

                    crossed_start = False
                    for row in items:
                        if not isinstance(row, dict):
                            continue
                        created_at_str = str(row.get("created_at", ""))
                        try:
                            created_dt = datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
                        except ValueError:
                            continue
                        if created_dt > end_time:
                            # Newer than our window — page hasn't reached us yet.
                            last_ts = created_at_str
                            last_id = str(row.get("node_id", ""))
                            continue
                        if created_dt < start_time:
                            # Crossed the window's lower bound — done.
                            crossed_start = True
                            break
                        collected.append(row)
                        last_ts = created_at_str
                        last_id = str(row.get("node_id", ""))

                    if crossed_start or len(items) < page_size:
                        break

                return collected

            def _query_and_parse() -> List[TimeSeriesDataPoint]:
                # Parsing runs on the worker with the query: up to 1000 rows of
                # JSON + one pydantic model each, which on the event loop froze
                # it (HTTP intake included) for seconds at a time.
                rows = _query_tsdb_nodes()
                points: List[TimeSeriesDataPoint] = []

                for row in rows:
                    try:
                        # Parse attributes - handle PostgreSQL JSONB vs SQLite TEXT
                        attrs_json = row["attributes"]
                        if attrs_json:
                            attrs = attrs_json if isinstance(attrs_json, dict) else json.loads(attrs_json)
                        else:
                            attrs = {}

                        # Extract metric data
                        metric_name = attrs.get("metric_name")
                        metric_value = attrs.get("value")

                        if not metric_name or metric_value is None:
                            continue

                        # Get timestamp from created_at or attributes
                        timestamp_str = attrs.get("created_at", row["created_at"])
                        timestamp: datetime
                        if isinstance(timestamp_str, str):
                            # Handle both timezone-aware and naive timestamps
                            if "Z" in timestamp_str:
                                timestamp = datetime.fromisoformat(timestamp_str.replace("Z", UTC_TIMEZONE_SUFFIX))
                            elif "+" in timestamp_str or "-" in timestamp_str[-6:]:
                                timestamp = datetime.fromisoformat(timestamp_str)
                            else:
                                # Naive timestamp - assume UTC
                                timestamp = datetime.fromisoformat(timestamp_str)
                                if timestamp.tzinfo is None:
                                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                        else:
                            timestamp = (
                                timestamp_str if isinstance(timestamp_str, datetime) else datetime.now(timezone.utc)
                            )
                            # Ensure timezone awareness
                            if timestamp.tzinfo is None:
                                timestamp = timestamp.replace(tzinfo=timezone.utc)

                        # Get tags - check both 'labels' and 'metric_tags' for backward compatibility
                        # Database stores in 'labels', but some older code may use 'metric_tags'
                        metric_tags = attrs.get("labels", attrs.get("metric_tags", {}))
                        if not isinstance(metric_tags, dict):
                            metric_tags = {}

                        # Create data point
                        data_point = TimeSeriesDataPoint(
                            timestamp=timestamp,
                            metric_name=metric_name,
                            value=float(metric_value),
                            correlation_type="METRIC_DATAPOINT",  # Default for metrics
                            tags=metric_tags,
                            source=attrs.get("created_by", "memory_service"),
                        )

                        points.append(data_point)

                    except Exception as e:
                        logger.warning(f"Error parsing TSDB node {row['node_id']}: {e}")
                        continue
                return points

            data_points = await loop.run_in_executor(None, _query_and_parse)

            # Sort by timestamp
            data_points.sort(key=lambda x: x.timestamp)

            logger.debug(f"Recalled {len(data_points)} time series data points from graph nodes")
            return data_points

        except Exception as e:
            logger.exception(f"Error recalling timeseries data: {e}")
            return []

    async def memorize_metric(
        self, metric_name: str, value: float, tags: Optional[Dict[str, str]] = None, scope: str = "local"
    ) -> "MemoryOpResult[GraphNode]":
        """
        Convenience method to memorize a metric as a graph node.

        Metrics are stored only as TSDB_DATA nodes in the graph, not as correlations,
        to prevent double storage and aggregation issues.
        """
        self._track_request()
        try:
            # Create a graph node for the metric
            if not self._time_service:
                raise RuntimeError("TimeService is required for memorize_metric")
            now = self._time_service.now()
            # The time alone is no unique id: Windows' clock moves in steps, and calls that end together share one.
            node_id = f"metric_{metric_name}_{int(now.timestamp() * 1000000)}_{uuid4().hex[:8]}"

            # Create typed attributes with metric-specific data
            telemetry_attrs = TelemetryNodeAttributes(
                created_at=now,
                updated_at=now,
                created_by="memory_service",
                tags=["metric", metric_name],
                metric_name=metric_name,
                metric_type="gauge",  # Default metric type
                value=value,
                start_time=now,
                end_time=now,
                duration_seconds=0.0,
                sample_count=1,
                labels=tags or {},
                service_name="memory_service",
            )

            node = GraphNode(
                id=node_id,
                type=NodeType.TSDB_DATA,
                scope=GraphScope(scope),
                attributes=telemetry_attrs,  # Pass typed Pydantic model directly
                updated_by="memory_service",
                updated_at=now,
            )

            # Store in graph memory
            memory_result = await self.memorize(node)

            # No longer storing metrics as correlations - only as graph nodes
            # This prevents double storage and inflated aggregation issues

            return memory_result

        except Exception as e:
            logger.exception(f"Error memorizing metric {metric_name}: {e}")
            return MemoryOpResult[GraphNode](status=MemoryOpStatus.DENIED, error=str(e))

    async def create_edge(self, edge: GraphEdge) -> "MemoryOpResult[GraphEdge]":
        """Create an edge between two nodes in the memory graph."""
        self._track_request()
        try:
            from ciris_engine.logic.persistence.models.graph import add_graph_edge

            edge_id = await asyncio.to_thread(add_graph_edge, edge)
            logger.info(f"Created edge {edge_id}: {edge.source} -{edge.relationship}-> {edge.target}")

            return MemoryOpResult[GraphEdge](status=MemoryOpStatus.OK, data=edge)
        except Exception as e:
            logger.exception(f"Error creating edge: {e}")
            return MemoryOpResult[GraphEdge](status=MemoryOpStatus.DENIED, error=str(e))

    async def get_node_edges(self, node_id: str, scope: GraphScope) -> List[GraphEdge]:
        """Get all edges connected to a node."""
        try:
            from ciris_engine.logic.persistence.models.graph import get_edges_for_node

            edges = get_edges_for_node(node_id, scope)
            return edges
        except Exception as e:
            logger.exception(f"Error getting edges for node {node_id}: {e}")
            return []

    async def memorize_log(
        self, log_message: str, log_level: str = "INFO", tags: Optional[Dict[str, str]] = None, scope: str = "local"
    ) -> "MemoryOpResult[GraphNode]":
        """
        Convenience method to memorize a log entry as both a graph node and TSDB correlation.
        """
        self._track_request()
        try:
            # Import correlation models here to avoid circular imports
            from ciris_engine.logic.persistence.models.correlations import add_correlation
            from ciris_engine.schemas.telemetry.core import (
                CorrelationType,
                ServiceCorrelation,
                ServiceCorrelationStatus,
            )

            # Create a graph node for the log entry
            if not self._time_service:
                raise RuntimeError("TimeService is required for memorize_log")
            now = self._time_service.now()
            node_id = f"log_{log_level}_{int(now.timestamp())}"

            # Create typed attributes with log-specific data
            log_attrs = LogNodeAttributes(
                created_at=now,
                updated_at=now,
                created_by="memory_service",
                tags=["log", log_level.lower()],
                log_message=log_message,
                log_level=log_level,
                log_tags=tags or {},
                retention_policy="raw",
            )

            node = GraphNode(
                id=node_id,
                type=NodeType.TSDB_DATA,
                scope=GraphScope(scope),
                attributes=log_attrs,  # Pass typed Pydantic model directly
                updated_by="memory_service",
                updated_at=now,
            )

            # Store in graph memory
            memory_result = await self.memorize(node)

            # Also store as TSDB correlation
            correlation = ServiceCorrelation(
                correlation_id=str(uuid4()),
                service_type="memory",
                handler_name="memory_service",
                action_type="memorize_log",
                correlation_type=CorrelationType.LOG_ENTRY,
                timestamp=now,
                created_at=now,
                updated_at=now,
                tags=(
                    {**tags, "scope": scope, "message": log_message}
                    if tags
                    else {"scope": scope, "message": log_message}
                ),
                status=ServiceCorrelationStatus.COMPLETED,
                retention_policy="raw",
                request_data=None,
                response_data=None,
                metric_data=None,
                log_data=None,
                trace_context=None,
                ttl_seconds=None,
                parent_correlation_id=None,
            )

            if self._time_service:
                add_correlation(correlation, time_service=self._time_service)
            else:
                raise RuntimeError("TimeService is required for add_correlation")

            return memory_result

        except Exception as e:
            logger.exception(f"Error memorizing log entry: {e}")
            return MemoryOpResult[GraphNode](status=MemoryOpStatus.DENIED, error=str(e))

    # ============================================================================
    # GRAPH PROTOCOL METHODS
    # ============================================================================

    async def search(self, query: str, filters: Optional[MemorySearchFilter] = None) -> List[GraphNode]:
        """Search memories in the graph."""
        self._track_request()
        logger.debug(f"Memory search START: query='{query}', filters={filters}")
        try:
            # Parse query for search terms and filters
            search_terms, query_node_type, query_scope = self._parse_search_query(query)

            # Extract filters, preferring query string values
            # Convert filter scope string to GraphScope enum
            filter_scope: Optional[GraphScope] = None
            if filters and hasattr(filters, "scope") and filters.scope:
                try:
                    filter_scope = GraphScope(filters.scope)
                except ValueError:
                    filter_scope = None
            scope = query_scope or filter_scope or GraphScope.LOCAL
            node_type = query_node_type or (filters.node_type if filters and hasattr(filters, "node_type") else None)
            limit = filters.limit if filters and hasattr(filters, "limit") and filters.limit else 100
            attributes = getattr(filters, "attribute_values", None)  # the incident service gives a time, not a filter

            # Fetch nodes based on type
            nodes = await self._fetch_nodes_for_search(scope, node_type, limit, attributes)

            # Filter by content if search terms exist
            if search_terms:
                nodes = self._filter_nodes_by_content(nodes, search_terms)

            # Process secrets for all nodes
            return await self._process_nodes_for_search(nodes)

        except Exception as e:
            logger.exception(f"Error searching graph: {e}")
            return []

    async def _fetch_nodes_for_search(
        self,
        scope: GraphScope,
        node_type: Optional[str],
        limit: int,
        attributes: Optional[AttributeValues] = None,
    ) -> List[GraphNode]:
        """Fetch nodes for search based on scope, type and attributes.

        The store picks by the attributes, so ``limit`` counts nodes that have them.
        """
        from ciris_engine.logic.persistence import get_all_graph_nodes, get_nodes_by_type

        # Off the event loop, like the writes: the store can hold a read for seconds
        # (its maintenance pass at start does), and a read on the loop stops the whole
        # agent for that long. On an upgraded phone the start-up config migration's
        # searches held it 6.0 s (2026-12-21).
        if node_type:
            return await asyncio.to_thread(
                get_nodes_by_type,
                node_type=node_type,
                scope=scope if isinstance(scope, GraphScope) else GraphScope.LOCAL,
                limit=limit,
                attributes=attributes,
            )
        else:
            return await asyncio.to_thread(
                get_all_graph_nodes,
                scope=scope if isinstance(scope, GraphScope) else GraphScope.LOCAL,
                limit=limit,
                attributes=attributes,
            )

    async def _process_nodes_for_search(self, nodes: List[GraphNode]) -> List[GraphNode]:
        """Process nodes for search, handling secrets."""
        processed_nodes = []
        for node in nodes:
            if node.attributes:
                processed_attrs = await self._process_secrets_for_recall(node.attributes, "search")
                processed_node = GraphNode(
                    id=node.id,
                    type=node.type,
                    scope=node.scope,
                    attributes=processed_attrs,
                    version=node.version,
                    updated_by=node.updated_by,
                    updated_at=node.updated_at,
                )
                processed_nodes.append(processed_node)
            else:
                processed_nodes.append(node)

        return processed_nodes

    # ============================================================================
    # SERVICE PROTOCOL METHODS
    # ============================================================================

    async def start(self) -> None:
        """Start the memory service."""
        await super().start()
        self._initialized = True
        if self._time_service:
            self._start_time = self._time_service.now()
        self.agent_graph.start()
        logger.info("LocalGraphMemoryService started")

    async def stop(self) -> None:
        """Stop the memory service."""
        await self.agent_graph.stop()
        logger.info("LocalGraphMemoryService stopped")
        await super().stop()

    def _collect_custom_metrics(self) -> Dict[str, float]:
        """Collect memory-specific metrics from v1.4.3 set."""
        metrics = super()._collect_custom_metrics()

        # Count graph nodes and edges
        node_count = 0
        edge_count = 0
        storage_size_mb = 0.0

        try:
            # A1 completion: query through persist Engine instead of raw
            # sqlite3 on cirisgraph_nodes/edges. persist doesn't expose a
            # cheap count helper, so we paginate per scope and sum. The
            # LOCAL scope dominates in practice; checking the others is
            # cheap (typically 0-few rows each) so we cover them all for
            # an honest total.
            from ciris_engine.logic.persistence.models.graph import get_persist_engine

            engine = get_persist_engine()
            if engine is not None:
                # Persist caps limit at 10000 per call, so paginate by
                # cursor (DESC by recorded_at) and accumulate. For very
                # large graphs this is O(n / page_size) calls; in practice
                # 1-5 pages per scope.
                PAGE = 10000
                MAX_PAGES = 50  # safety cap = 500k nodes per scope
                for sc in ("LOCAL", "COMMUNITY", "IDENTITY", "ENVIRONMENT"):
                    last_ts = "9999-12-31T23:59:59Z"
                    last_id = ""
                    for _ in range(MAX_PAGES):
                        cursor_json = json.dumps({"version": "v1", "last_ts": last_ts, "last_id": last_id})
                        raw = engine.cirisgraph_query_nodes(json.dumps({"scope": sc}), cursor_json, PAGE)
                        parsed = json.loads(raw) if isinstance(raw, str) else raw
                        items = (parsed.get("items") if isinstance(parsed, dict) else None) or []
                        if not items:
                            break
                        node_count += len(items)
                        if len(items) < PAGE:
                            break
                        tail = items[-1]
                        last_ts = str(tail.get("created_at", last_ts)) if isinstance(tail, dict) else last_ts
                        last_id = str(tail.get("node_id", "")) if isinstance(tail, dict) else ""
                # Edges: no per-scope filter needed. cirisgraph_get_edges_for_node
                # is per-node; for a count we'd need to enumerate all nodes,
                # which is expensive. Leave edge_count=0 for now; a follow-up
                # can land a cheaper helper from persist if this metric
                # becomes load-bearing.
                edge_count = 0
        except Exception:
            pass

        # Get database file size
        try:
            import os

            if os.path.exists(self.db_path):
                storage_size_mb = os.path.getsize(self.db_path) / (1024 * 1024)
        except (OSError, IOError, ImportError):
            # Ignore file system and import errors when checking storage size
            pass

        # Calculate uptime in seconds
        uptime_seconds = 0.0
        if self._start_time and self._time_service:
            uptime_delta = self._time_service.now() - self._start_time
            uptime_seconds = uptime_delta.total_seconds()

        # Return EXACTLY the 5 metrics from v1.4.3 set - no other metrics
        memory_metrics = {
            "memory_nodes_total": float(node_count),
            "memory_edges_total": float(edge_count),
            "memory_operations_total": float(self._request_count),
            "memory_db_size_mb": storage_size_mb,
            "memory_uptime_seconds": uptime_seconds,
            # Add secrets_enabled metric for test compatibility
            "secrets_enabled": 1.0 if self.secrets_service else 0.0,
        }

        # Update with the exact v1.4.3 memory metrics
        metrics.update(memory_metrics)

        return metrics

    async def is_healthy(self) -> bool:
        """Check if service is healthy."""
        import asyncio

        # Check if service is started
        if not hasattr(self, "_started") or not self._started:
            return False

        def _check_database() -> bool:
            # A1 completion: probe through persist Engine rather than raw
            # sqlite3 on cirisgraph_nodes. A 1-row query against the LOCAL
            # scope is the cheapest possible reachability check.
            try:
                from ciris_engine.logic.persistence.models.graph import get_persist_engine

                engine = get_persist_engine()
                if engine is None:
                    return False
                cursor_json = json.dumps({"version": "v1", "last_ts": "9999-12-31T23:59:59Z", "last_id": ""})
                engine.cirisgraph_query_nodes(json.dumps({"scope": "LOCAL"}), cursor_json, 1)
                return True
            except Exception:
                return False

        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, _check_database)

    async def store_in_graph(self, node: Union[GraphNode, GraphNodeConvertible]) -> str:
        """Store a node in the graph."""
        # Convert to GraphNode if needed
        if hasattr(node, "to_graph_node"):
            graph_node = node.to_graph_node()
        else:
            graph_node = node

        result = await self.memorize(graph_node)
        return graph_node.id if result.status == MemoryOpStatus.OK else ""

    async def query_graph(self, query: MemoryQuery) -> List[GraphNode]:
        """Query the graph."""
        return await self.recall(query)

    def get_node_type(self) -> str:
        """Get the type of nodes this service manages."""
        return "ALL"  # Memory service manages all node types

    # Required methods for BaseGraphService

    def get_service_type(self) -> ServiceType:
        """Get the service type."""
        return ServiceType.MEMORY

    def _get_actions(self) -> List[str]:
        """Get the list of actions this service supports."""
        return [
            "memorize",
            "recall",
            "forget",
            "memorize_metric",
            "memorize_log",
            "recall_timeseries",
            "export_identity_context",
            "search",
            "create_edge",
            "get_node_edges",
        ]

    def _check_dependencies(self) -> bool:
        """Check if all dependencies are satisfied."""
        # Memory service doesn't use memory bus (it IS what memory bus uses)
        # Check for optional dependencies
        return True  # Base memory service has no hard dependencies

    # ============================================================================
    # REFACTORED HELPER METHODS TO REDUCE COMPLEXITY
    # ============================================================================

    async def _process_node_with_edges(self, node: GraphNode, include_edges: bool = False) -> GraphNode:
        """Process a node and optionally attach its edges."""
        if not include_edges:
            return node

        from ciris_engine.logic.persistence.models.graph import get_edges_for_node

        edges = get_edges_for_node(node.id, node.scope)
        if not edges:
            return node

        # Convert edges to dict format
        edges_data = [
            {
                "source": edge.source,
                "target": edge.target,
                "relationship": edge.relationship,
                "weight": edge.weight,
                "attributes": (
                    edge.attributes.model_dump() if hasattr(edge.attributes, "model_dump") else edge.attributes
                ),
            }
            for edge in edges
        ]

        # Add edges to node attributes
        if isinstance(node.attributes, dict):
            node.attributes["_edges"] = edges_data
        else:
            attrs_dict = self._get_attributes_dict(node.attributes)
            attrs_dict["_edges"] = edges_data
            node = GraphNode(
                id=node.id,
                type=node.type,
                scope=node.scope,
                attributes=attrs_dict,
                version=node.version,
                updated_by=node.updated_by,
                updated_at=node.updated_at,
            )

        return node

    async def _fetch_connected_nodes(self, start_node: GraphNode, depth: int) -> List[GraphNode]:
        """Fetch nodes connected to start_node up to specified depth."""
        if depth <= 0:
            return [start_node]

        from ciris_engine.logic.persistence.models.graph import get_edges_for_node

        visited_nodes = {start_node.id}
        nodes_to_process = [(start_node, 0)]
        all_nodes = [start_node]

        while nodes_to_process:
            current_node, current_depth = nodes_to_process.pop(0)

            if current_depth >= depth - 1:
                continue

            # Get edges for current node
            current_edges = get_edges_for_node(current_node.id, current_node.scope)

            for edge in current_edges:
                # Process this edge's connected node
                result = await self._process_edge_connection(edge, current_node, visited_nodes, current_depth)
                if result:
                    connected_node, should_continue = result
                    all_nodes.append(connected_node)
                    nodes_to_process.append((connected_node, current_depth + 1))

        return all_nodes

    async def _process_edge_connection(
        self, edge: Any, current_node: GraphNode, visited_nodes: set[str], current_depth: int
    ) -> Optional[Tuple[GraphNode, bool]]:
        """Process a single edge connection and return the connected node if valid."""
        from ciris_engine.logic.persistence.models import graph as persistence

        # Determine the connected node ID
        connected_id = edge.target if edge.source == current_node.id else edge.source

        if connected_id in visited_nodes:
            return None

        # Fetch the connected node
        connected_node = persistence.get_graph_node(connected_id, edge.scope)

        if not connected_node:
            return None

        visited_nodes.add(connected_id)

        # Process secrets if needed
        if connected_node.attributes:
            processed_attrs = await self._process_secrets_for_recall(connected_node.attributes, "recall")
            connected_node = GraphNode(
                id=connected_node.id,
                type=connected_node.type,
                scope=connected_node.scope,
                attributes=processed_attrs,
                version=connected_node.version,
                updated_by=connected_node.updated_by,
                updated_at=connected_node.updated_at,
            )

        # Process edges for the connected node
        connected_node = await self._process_node_with_edges(connected_node, include_edges=True)

        return connected_node, True

    def _apply_time_filters(self, nodes: List[GraphNode], filters: Optional[JSONDict]) -> List[GraphNode]:
        """Apply time-based filters to a list of nodes."""
        if not filters:
            return nodes

        filtered = nodes

        since_val = filters.get("since")
        if since_val:
            since_dt: datetime
            if isinstance(since_val, str):
                since_dt = datetime.fromisoformat(since_val)
            elif isinstance(since_val, datetime):
                since_dt = since_val
            else:
                # Skip invalid type
                return filtered
            filtered = [n for n in filtered if n.updated_at and n.updated_at >= since_dt]

        until_val = filters.get("until")
        if until_val:
            until_dt: datetime
            if isinstance(until_val, str):
                until_dt = datetime.fromisoformat(until_val)
            elif isinstance(until_val, datetime):
                until_dt = until_val
            else:
                # Skip invalid type
                return filtered
            filtered = [n for n in filtered if n.updated_at and n.updated_at <= until_dt]

        return filtered

    def _apply_tag_filters(self, nodes: List[GraphNode], filters: Optional[JSONDict]) -> List[GraphNode]:
        """Apply tag-based filters to a list of nodes."""
        if not filters or "tags" not in filters:
            return nodes

        tags_val = filters.get("tags", [])
        if not isinstance(tags_val, list):
            return nodes

        filtered = []
        for n in nodes:
            if not n.attributes:
                continue

            # Handle both dict and object attributes
            node_tags = None
            if isinstance(n.attributes, dict):
                node_tags = get_list(n.attributes, "tags", [])
            elif hasattr(n.attributes, "tags"):
                node_tags = n.attributes.tags

            if node_tags and any(tag in node_tags for tag in tags_val):
                filtered.append(n)

        return filtered

    def _parse_search_query(self, query: str) -> Tuple[List[str], Optional[str], Optional[GraphScope]]:
        """Parse search query string for terms and filters."""
        if not query:
            return [], None, None

        query_parts = query.split()
        search_terms = []
        node_type = None
        scope = None

        for part in query_parts:
            if part.startswith("type:"):
                node_type = part.split(":")[1]
            elif part.startswith("scope:"):
                scope = GraphScope(part.split(":")[1].lower())
            else:
                search_terms.append(part.lower())

        return search_terms, node_type, scope

    def _filter_nodes_by_content(self, nodes: List[GraphNode], search_terms: List[str]) -> List[GraphNode]:
        """Filter nodes by search terms in content."""
        if not search_terms:
            return nodes

        filtered = []
        for node in nodes:
            # Search in node ID
            if any(term in node.id.lower() for term in search_terms):
                filtered.append(node)
                continue

            # Search in attributes
            if node.attributes:
                attrs_str = json.dumps(node.attributes, cls=DateTimeEncoder).lower()
                if any(term in attrs_str for term in search_terms):
                    filtered.append(node)

        return filtered

    def _get_attributes_dict(self, attributes: Any) -> JSONDict:
        """Extract attributes as dictionary from various formats."""
        if hasattr(attributes, "model_dump"):
            return attributes.model_dump()  # type: ignore[no-any-return]
        elif attributes:
            return dict(attributes)
        else:
            return {}
