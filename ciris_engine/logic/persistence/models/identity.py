"""
Identity persistence model for storing and retrieving agent identity from the graph database.

This module provides robust functions for managing agent identity as the primary source
of truth, replacing the legacy profile system.
"""

import json
import logging
from typing import Optional

from ciris_engine.logic.persistence.models.graph import add_graph_node, get_graph_node
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.persistence.core import IdentityContext
from ciris_engine.schemas.runtime.core import AgentIdentityRoot
from ciris_engine.schemas.runtime.extended import CreationCeremonyRequest
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType

logger = logging.getLogger(__name__)


def store_agent_identity(identity: AgentIdentityRoot, time_service: TimeServiceProtocol) -> bool:
    """
    Store agent identity in the graph database.

    Args:
        identity: The agent identity to store
        time_service: Time service for timestamping the identity node

    Returns:
        True if successful, False otherwise
    """
    try:
        # Import IdentityNode
        from ciris_engine.schemas.services.nodes import IdentityNode

        # Convert AgentIdentityRoot to IdentityNode
        identity_node = IdentityNode.from_agent_identity_root(identity, time_service)

        # Convert to GraphNode for storage
        graph_node = identity_node.to_graph_node()

        # Store in graph
        add_graph_node(graph_node, time_service)
        logger.info(f"Stored identity for agent {identity.agent_id}")
        return True

    except Exception as e:
        logger.error(f"Failed to store agent identity: {e}", exc_info=True)
        return False


def retrieve_agent_identity() -> Optional[AgentIdentityRoot]:
    """
    Retrieve agent identity from the graph database.

    Returns:
        AgentIdentityRoot if found, None otherwise
    """
    try:
        # Import IdentityNode
        from ciris_engine.schemas.services.nodes import IdentityNode

        # Get identity node
        graph_node = get_graph_node(node_id="agent/identity", scope=GraphScope.IDENTITY)

        if not graph_node:
            logger.debug("No identity node found in graph")
            return None

        # Convert GraphNode back to IdentityNode
        identity_node = IdentityNode.from_graph_node(graph_node)

        # Convert to AgentIdentityRoot
        agent_identity = identity_node.to_agent_identity_root()

        logger.info(f"Retrieved identity for agent {agent_identity.agent_id}")
        return agent_identity

    except Exception as e:
        logger.error(f"Failed to retrieve agent identity: {e}", exc_info=True)
        return None


def stored_identity_predates_overrides() -> bool:
    """Whether the stored identity record was written before it carried the template's prompt overrides.

    Such a record reads back with empty overrides whatever its template gave (the node had no field for them), so
    the agent has run without its template's drafter header since its first restart. True only for a record that
    exists and lacks the fields; a record that stores them, empty included, is taken as it is.
    """
    try:
        graph_node = get_graph_node(node_id="agent/identity", scope=GraphScope.IDENTITY)
        if not graph_node:
            return False
        attrs = graph_node.attributes
        if not isinstance(attrs, dict):
            attrs = attrs.model_dump() if hasattr(attrs, "model_dump") else {}
        return "action_selection_pdma_overrides" not in attrs or "pdma_overrides" not in attrs
    except Exception as e:
        logger.warning(f"Could not read the stored identity record's fields: {e}")
        return False


def update_agent_identity(
    identity: AgentIdentityRoot, updated_by: str, time_service: TimeServiceProtocol
) -> bool:
    """
    Update agent identity in the graph database.

    NOTE: This requires WA approval as it modifies IDENTITY scope nodes.
    The approval check should be done BEFORE calling this function.

    Args:
        identity: The updated agent identity
        updated_by: WA ID who approved the update
        time_service: Time service for timestamping the update

    Returns:
        True if successful, False otherwise
    """
    try:
        # Import IdentityNode
        from ciris_engine.schemas.services.nodes import IdentityNode

        # Get current node to preserve version info
        current_node = get_graph_node(node_id="agent/identity", scope=GraphScope.IDENTITY)

        version = 1
        if current_node:
            version = current_node.version + 1

        # Convert AgentIdentityRoot to IdentityNode (properly serializes all identity data)
        identity_node = IdentityNode.from_agent_identity_root(identity, time_service)

        # Convert to GraphNode for storage
        graph_node = identity_node.to_graph_node()

        # Update version and updated_by fields
        graph_node.version = version
        graph_node.updated_by = updated_by
        graph_node.updated_at = time_service.now()

        # Update attributes with updated_by info
        from ciris_engine.schemas.services.graph_core import GraphNodeAttributes

        if graph_node.attributes and isinstance(graph_node.attributes, GraphNodeAttributes):
            graph_node.attributes.tags = list(graph_node.attributes.tags or [])
            graph_node.attributes.tags.append(f"updated_by:{updated_by}")
            graph_node.attributes.tags.append(f"version:{version}")

        # Store updated identity
        add_graph_node(graph_node, time_service)
        logger.info(f"Updated identity for agent {identity.agent_id} by {updated_by} (version {version})")
        return True

    except Exception as e:
        logger.error(f"Failed to update agent identity: {e}", exc_info=True)
        return False


def store_creation_ceremony(
    ceremony_request: CreationCeremonyRequest,
    new_agent_id: str,
    ceremony_id: str,
    time_service: TimeServiceProtocol,
) -> bool:
    """
    Store a creation ceremony record in the database.

    Args:
        ceremony_request: The creation ceremony request
        new_agent_id: ID of the newly created agent
        ceremony_id: Unique ceremony identifier

    Returns:
        True if successful, False otherwise

    Note (CIRISAgent#763): routes through ciris-persist's `ceremony_record`
    substrate instead of raw sqlite3 writes to legacy `creation_ceremonies`
    table.
    """
    try:
        from ciris_engine.logic.persistence.models.graph import get_persist_engine

        engine = get_persist_engine()
        if engine is None:
            raise RuntimeError(
                "persist engine not initialized — call initialize_database() "
                "before any ceremony operation"
            )

        payload = {
            "ceremony_id": ceremony_id,
            "timestamp": time_service.now().isoformat(),
            "creator_agent_id": "system",
            "creator_human_id": ceremony_request.human_id,
            "wise_authority_id": ceremony_request.wise_authority_id or ceremony_request.human_id,
            "new_agent_id": new_agent_id,
            "new_agent_name": ceremony_request.proposed_name,
            "new_agent_purpose": ceremony_request.proposed_purpose,
            "new_agent_description": ceremony_request.proposed_description,
            "creation_justification": ceremony_request.creation_justification,
            "expected_capabilities": json.dumps(ceremony_request.expected_capabilities),
            "ethical_considerations": ceremony_request.ethical_considerations,
            # Persist requires `template_profile_hash` as a string.
            "template_profile_hash": str(hash(ceremony_request.template_profile)),
            "ceremony_status": "completed",
        }

        engine.ceremony_record(json.dumps(payload))
        logger.info(f"Stored creation ceremony {ceremony_id} for agent {new_agent_id}")
        return True

    except Exception as e:
        logger.error(f"Failed to store creation ceremony: {e}", exc_info=True)
        return False


def get_identity_for_context() -> IdentityContext:
    """
    Get identity information formatted for use in processing contexts.

    This is a synchronous version for use in contexts that can't await.

    Returns:
        IdentityContext with typed fields
    """
    try:
        # Import IdentityNode
        from ciris_engine.schemas.services.nodes import IdentityNode

        graph_node = get_graph_node(node_id="agent/identity", scope=GraphScope.IDENTITY)

        if not graph_node:
            raise RuntimeError(
                "CRITICAL: No agent identity found in graph database. System cannot start without identity."
            )

        # Convert GraphNode back to IdentityNode
        identity_node = IdentityNode.from_graph_node(graph_node)

        # Convert to AgentIdentityRoot
        identity = identity_node.to_agent_identity_root()

        # Convert permitted_actions strings to HandlerActionType enums
        from ciris_engine.schemas.runtime.enums import HandlerActionType

        permitted_action_enums = []
        for action_str in identity.permitted_actions:
            try:
                # Try to convert action string to HandlerActionType
                action = HandlerActionType(action_str.upper())
                permitted_action_enums.append(action)
            except ValueError:
                # Skip actions that don't map to HandlerActionType
                logger.debug(f"Action '{action_str}' does not map to a HandlerActionType")

        return IdentityContext(
            agent_name=identity.agent_id,
            agent_role=identity.core_profile.role_description,
            description=identity.core_profile.description,
            domain_specific_knowledge=identity.core_profile.domain_specific_knowledge,
            permitted_actions=permitted_action_enums,
            restricted_capabilities=identity.restricted_capabilities,
            # Include overrides for DMAs
            action_selection_pdma_overrides=identity.core_profile.action_selection_pdma_overrides,
        )

    except Exception as e:
        logger.critical(f"CRITICAL: Failed to retrieve agent identity: {e}", exc_info=True)
        raise RuntimeError(f"Cannot operate without valid agent identity: {e}") from e
