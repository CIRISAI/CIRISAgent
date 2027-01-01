"""Which nodes of its graph the agent keeps in every place it runs in (CIRISAgent#840).

One agent can run on several devices of its owner's, each with a store of its own. What it knows and has decided is the
same in all of them: each such node has a record, a row signed by the agent and sealed to it and its owner, and
ciris-server carries those rows between the devices the way it carries a person's own content between theirs.

What one running process notes about itself stays on its device: measurements, errors, when it started,
where its adapters listen, which models it calls and with which keys. That is most of what is written, about forty nodes
for each thought, and no other place has a use for it.

A node is kept unless this module knows it as a place's own, so that nothing the agent memorizes is missing in its other
places without a sign of it. Every writer of notes has therefore to be named here, and
``tests/ciris_engine/logic/persistence/models/test_kept_nodes.py`` reads the code for one that is not.
"""

import re
from typing import Dict, FrozenSet, Pattern

from ciris_engine.schemas.config.essential import EssentialConfig
from ciris_engine.schemas.services.graph_core import NodeType

#: Types whose nodes are measurements, or say when something happened here.
_NOTES: FrozenSet[NodeType] = frozenset(
    {
        NodeType.TSDB_DATA,
        NodeType.AUDIT_ENTRY,
        NodeType.IDENTITY_SNAPSHOT,
    }
)

_SECONDS = r"\d{10,}"

#: The services' notes among the types the agent writes itself as well. Each is told by the whole form of the id its
#: writer makes, the time in it included: a memory the agent calls ``pattern_language`` is no note.
_NOTE_IDS: Dict[NodeType, Pattern[str]] = {
    # When this process came up and went down (runtime/shutdown_continuity.py).
    NodeType.AGENT: re.compile(r"(startup|shutdown)_\d{4}-\d{2}-\d{2}T.+"),
    # The check of the memory service at the start (runtime/service_initializer.py).
    NodeType.OBSERVATION: re.compile(r"_verification_test"),
    # One of each for every thought (graph/telemetry_service/storage.py).
    NodeType.BEHAVIORAL: re.compile(r"behavioral_th_.+_(task|thought)"),
    NodeType.SOCIAL: re.compile(r"social_th_.+"),
    NodeType.IDENTITY: re.compile(r"identity_th_.+"),
    NodeType.CONCEPT: re.compile(
        "|".join(
            (
                # sub_services/pattern_analysis_loop.py. The dream's insights are named for a thought and are kept.
                rf"pattern_.+_{_SECONDS}",
                rf"insight_(?!th_).+_{_SECONDS}",
                rf"learning_state_{_SECONDS}",
                # processors/core/main_processor.py
                rf"dream_schedule_{_SECONDS}",
                # graph/incident_service/service.py
                r"incident_insight_\d{8}_\d{6}",
                r"problem_(recurring_error|component_issues|error_spike)_.+_\d+",
                # governance/self_observation/service.py
                rf"self_observation_init_{_SECONDS}",
                rf"cycle_event_.+_{_SECONDS}",
                rf"cycle_summary_variance_check_{_SECONDS}",
                rf"wa_review_outcome_{_SECONDS}",
                rf"emergency_stop_{_SECONDS}",
                # sub_services/identity_variance_monitor.py
                r"identity_baseline_current",
                rf"variance_report_{_SECONDS}",
            )
        )
    ),
    # How far this place has come with forgetting somebody, and what it still owes them: each has tasks, an archive, keys
    # and a filter of its own (governance/consent/forgetting.py). The agreements themselves are kept.
    NodeType.CONSENT: re.compile(
        r"consent_forgetting(@[^/]+)?/.+|consent_forgetting_(began|took_over)|consent_owed/.+"
    ),
    # Peers this device knows, what it has sent, what of the agent's it has put into records, the timers that run in it,
    # which would go off in every place, adapters somebody is building on it, and the stop or pause of this process (runtime/bootstrap_peers.py, the accord
    # metrics adapter, persistence/models/agent_graph.py, lifecycle/scheduler/service.py, skill_import/builder.py).
    NodeType.CONFIG: re.compile(
        r"(canonical_peer|organic_peer|accord_metrics|agent_records|planned_tasks|skill_draft|standing)/.+"
    ),
}

_SETTING = "config:"

#: Settings of a device and of the process on it, by the first part of their key: whatever each start writes from its own
#: ``EssentialConfig``, and its adapters.
_PLACE_SECTIONS: FrozenSet[str] = frozenset(EssentialConfig.model_fields) | {"adapter"}

#: The others, by their whole key: client or server, the models it calls and their order, where it sends its telemetry.
_PLACE_SETTINGS: FrozenSet[str] = frozenset(
    {"agent.mode", "runtime_llm_providers", "llm_provider_order", "telemetry_export:destinations"}
)

#: And by how it begins: the servers its MCP adapter starts or connects to, what older installs kept of an adapter, and
#: a backup of the settings, which has all of these in it.
_PLACE_PREFIXES = ("mcp.servers.", "adapter_config:", "backup_")


def _is_place_setting(key: str) -> bool:
    return key.split(".", 1)[0] in _PLACE_SECTIONS or key in _PLACE_SETTINGS or key.startswith(_PLACE_PREFIXES)


def is_kept(node_type: NodeType, node_id: str) -> bool:
    """Whether a node is the agent's, in every place it runs in, and not a note of this place's."""
    if node_type in _NOTES:
        return False
    notes = _NOTE_IDS.get(node_type)
    if notes is not None and notes.fullmatch(node_id):
        return False
    if node_type is NodeType.CONFIG and node_id.startswith(_SETTING):
        return not _is_place_setting(node_id[len(_SETTING) :])
    return True


def looks_like_a_note(node_id: str) -> bool:
    """Whether an id alone has the form of a note's, for a node whose type is not known because it is not there."""
    return any(notes.fullmatch(node_id) for notes in _NOTE_IDS.values())


#: The types that can have a node the agent keeps.
KEPT_TYPES: FrozenSet[NodeType] = frozenset(NodeType) - _NOTES

__all__ = ["KEPT_TYPES", "is_kept", "looks_like_a_note"]
