"""Every writer of the agent's graph is known, and so is which of its nodes the agent keeps (CIRISAgent#840).

A node the agent keeps is signed, sealed and carried to every place the agent runs in; one that is a place's own is not.
``kept_nodes`` keeps whatever it does not know, so a writer of notes it has not heard of costs every place of the agent
a row for each. These tests read the code for the writers. One that is new has to be entered below, and that is where
somebody decides which of the two its nodes are.
"""

import ast
from pathlib import Path
from typing import Dict, Iterator, Optional, Tuple

from ciris_adapters.mcp_client.config import MCPAdapterConfig
from ciris_engine.logic.adapters.api.routes.telemetry_export import EXPORT_DESTINATIONS_KEY
from ciris_engine.logic.persistence.llm_providers import RUNTIME_PROVIDERS_CONFIG_KEY
from ciris_engine.logic.persistence.models.kept_nodes import KEPT_TYPES, is_kept, looks_like_a_note
from ciris_engine.logic.runtime.llm_order import ORDER_CONFIG_KEY
from ciris_engine.logic.utils.agent_mode_broker import AGENT_MODE_CONFIG_KEY
from ciris_engine.schemas.config.essential import EssentialConfig
from ciris_engine.schemas.services.graph_core import NodeType

ROOT = Path(__file__).resolve().parents[5]

#: What a writer names is not its own: a node read from the store or handed to it by the caller, whose writer is another.
PASSED_ON = None

KEPT, NOTE = True, False

# (file, the id as it is written there) -> (type, an id it makes, whether the agent keeps it)
Known = Optional[Tuple[NodeType, str, bool]]

ENGINE = "ciris_engine/logic/"

NODES: Dict[Tuple[str, str], Known] = {
    # What the agent knows and has agreed to.
    (ENGINE + "adapters/api/routes/setup/complete.py", "node_id"): (NodeType.CONSENT, "consent/wa-1", KEPT),
    (ENGINE + "adapters/api/routes/setup/complete.py", "f'preferences/{user_id}'"): (
        NodeType.CONCEPT,
        "preferences/wa-1",
        KEPT,
    ),
    (ENGINE + "adapters/api/routes/setup/location.py", "f'preferences/{person}'"): (
        NodeType.CONCEPT,
        "preferences/wa-1",
        KEPT,
    ),
    (ENGINE + "adapters/api/routes/setup/location.py", "f'user/{person}'"): (NodeType.USER, "user/wa-1", KEPT),
    (ENGINE + "adapters/api/routes/users.py", "f'user/{auth.user_id}'"): (NodeType.USER, "user/wa-1", KEPT),
    (ENGINE + "context/system_snapshot_helpers.py", "f'user/{user_id}'"): (NodeType.USER, "user/42", KEPT),
    (ENGINE + "handlers/memory/dream_memorize_handler.py", "insight_node_id"): (
        NodeType.CONCEPT,
        "insight_th_followup_1f2e_1766700000",
        KEPT,
    ),
    (ENGINE + "handlers/memory/dream_memorize_handler.py", "aspiration_node_id"): (
        NodeType.CONCEPT,
        "aspiration_growth_th_follo",
        KEPT,
    ),
    (ENGINE + "handlers/terminal/task_complete_handler.py", "f'positive_vibe_{int(self.time_service.timestamp())}'"): (
        NodeType.CONCEPT,
        "positive_vibe_1766700000",
        KEPT,
    ),
    (
        ENGINE + "infrastructure/handlers/shared_helpers.py",
        "f'{CORE_IDENTITY_NODE_ID}/amendment/{authorization.deferral_id}/{text_digest[:8]}'",
    ): (NodeType.IDENTITY_AMENDMENT, "agent/identity/amendment/defer_1/0a1b2c3d", KEPT),
    (
        ENGINE + "processors/states/minimal_dream_processor.py",
        "f'dream_journal_{self.current_session.session_id}'",
    ): (NodeType.CONCEPT, "dream_journal_dream_20261226_010203", KEPT),
    (ENGINE + "services/governance/consent/decay.py", "f'consent_decay/{user_id}'"): (
        NodeType.DECAY,
        "consent_decay/42",
        KEPT,
    ),
    (ENGINE + "services/governance/consent/decay.py", "f'consent/{user_id}'"): (NodeType.CONSENT, "consent/42", KEPT),
    (ENGINE + "services/governance/consent/service.py", "f'consent/{user_id}'"): (NodeType.CONSENT, "consent/42", KEPT),
    (ENGINE + "services/governance/consent/service.py", "f'consent/{new_status.user_id}'"): (
        NodeType.CONSENT,
        "consent/42",
        KEPT,
    ),
    (
        ENGINE + "services/governance/wise_authority/service.py",
        "f'agent/identity/base_link/{digest[:16]}/{deferral_id}'",
    ): (NodeType.IDENTITY_AMENDMENT, "agent/identity/base_link/0123456789abcdef/defer_1", KEPT),
    (ENGINE + "utils/identity_resolution.py", "node_id"): (NodeType.IDENTITY, "user_identity:discord:42", KEPT),
    # Notes of the place it runs in.
    (ENGINE + "infrastructure/sub_services/identity_variance_monitor.py", "'identity_baseline_current'"): (
        NodeType.CONCEPT,
        "identity_baseline_current",
        NOTE,
    ),
    (
        ENGINE + "infrastructure/sub_services/identity_variance_monitor.py",
        "f'variance_report_{int(report.timestamp.timestamp())}'",
    ): (NodeType.CONCEPT, "variance_report_1766700000", NOTE),
    (
        ENGINE + "infrastructure/sub_services/pattern_analysis_loop.py",
        "f'pattern_{pattern.pattern_id}_{int(pattern.detected_at.timestamp())}'",
    ): (NodeType.CONCEPT, "pattern_tool_usage_2_1766700000", NOTE),
    (ENGINE + "infrastructure/sub_services/pattern_analysis_loop.py", "f'insight_{pattern.pattern_id}_{…}'"): (
        NodeType.CONCEPT,
        "insight_tool_usage_2_1766700000",
        NOTE,
    ),
    (ENGINE + "infrastructure/sub_services/pattern_analysis_loop.py", "f'learning_state_{…}'"): (
        NodeType.CONCEPT,
        "learning_state_1766700000",
        NOTE,
    ),
    (ENGINE + "processors/core/main_processor.py", "f'dream_schedule_{int(dream_time.timestamp())}'"): (
        NodeType.CONCEPT,
        "dream_schedule_1766700000",
        NOTE,
    ),
    (ENGINE + "runtime/bootstrap_peers.py", "_node_id_for(state.key_id, canonical=state.canonical)"): (
        NodeType.CONFIG,
        "canonical_peer/abc",
        NOTE,
    ),
    (ENGINE + "runtime/service_initializer.py", "'_verification_test'"): (
        NodeType.OBSERVATION,
        "_verification_test",
        NOTE,
    ),
    (ENGINE + "runtime/shutdown_continuity.py", "f'shutdown_{now.isoformat()}'"): (
        NodeType.AGENT,
        "shutdown_2026-12-26T01:02:03.000004+00:00",
        NOTE,
    ),
    (ENGINE + "runtime/shutdown_continuity.py", "f'startup_{…}'"): (
        NodeType.AGENT,
        "startup_2026-12-26T01:02:03+00:00",
        NOTE,
    ),
    (ENGINE + "services/governance/consent/decay.py", "f'consent_audit/{audit.entry_id}'"): (
        NodeType.AUDIT_ENTRY,
        "consent_audit/1",
        NOTE,
    ),
    (ENGINE + "services/governance/consent/service.py", "f'consent_audit/{audit.entry_id}'"): (
        NodeType.AUDIT_ENTRY,
        "consent_audit/1",
        NOTE,
    ),
    # What of the agent's this place has put into records, and for whom the agent keeps all of it.
    (ENGINE + "persistence/models/agent_graph.py", "_PUT"): (NodeType.CONFIG, "agent_records/put", NOTE),
    (ENGINE + "services/governance/consent/former_owner.py", "_NOTE"): (NodeType.CONFIG, "agent_records/owner", NOTE),
    (ENGINE + "services/governance/consent/former_owner.py", "_FOR_THEM"): (NodeType.CONFIG, "agent/owned", KEPT),
    # An adapter somebody is building here.
    (ENGINE + "services/skill_import/builder.py", "node_id"): (NodeType.CONFIG, "skill_draft/3f0c", NOTE),
    # The timers that run in this place.
    (ENGINE + "persistence/standing.py", "self.node_id"): (NodeType.CONFIG, "standing/emergency_stop", NOTE),
    (ENGINE + "services/lifecycle/scheduler/service.py", "self._node_id"): (
        NodeType.CONFIG,
        "planned_tasks/default",
        NOTE,
    ),
    # How far this place has come with forgetting somebody. The agreements go the same way, and are kept (below).
    (ENGINE + "persistence/models/agreements.py", "node_id"): (NodeType.CONSENT, "consent_forgetting/42", NOTE),
    (ENGINE + "services/governance/consent/forgetting.py", "node_id"): (
        NodeType.CONSENT,
        "consent_forgetting_began",
        NOTE,
    ),
    (ENGINE + "services/governance/consent/forgetting.py", "f'{_OWED_PREFIX}{person}/{name}'"): (
        NodeType.CONSENT,
        "consent_owed/42/0a1b2c3d",
        NOTE,
    ),
    (ENGINE + "services/governance/self_observation/service.py", "f'self_observation_init_{…}'"): (
        NodeType.CONCEPT,
        "self_observation_init_1766700000",
        NOTE,
    ),
    (ENGINE + "services/governance/self_observation/service.py", "f'cycle_event_{cycle_id}_{event_type}_{…}'"): (
        NodeType.CONCEPT,
        "cycle_event_variance_check_1766700000_started_1766700001",
        NOTE,
    ),
    (ENGINE + "services/governance/self_observation/service.py", "f'cycle_summary_{cycle.cycle_id}'"): (
        NodeType.CONCEPT,
        "cycle_summary_variance_check_1766700000",
        NOTE,
    ),
    (ENGINE + "services/governance/self_observation/service.py", "f'wa_review_outcome_{…}'"): (
        NodeType.CONCEPT,
        "wa_review_outcome_1766700000",
        NOTE,
    ),
    (ENGINE + "services/governance/self_observation/service.py", "f'emergency_stop_{…}'"): (
        NodeType.CONCEPT,
        "emergency_stop_1766700000",
        NOTE,
    ),
    (ENGINE + "services/graph/telemetry_service/storage.py", "f'behavioral_{thought_id}_{data_type}'"): (
        NodeType.BEHAVIORAL,
        "behavioral_th_followup_1f2e_thought",
        NOTE,
    ),
    (ENGINE + "services/graph/telemetry_service/storage.py", "f'social_{thought_id}'"): (
        NodeType.SOCIAL,
        "social_th_seed_1f2e",
        NOTE,
    ),
    (ENGINE + "services/graph/telemetry_service/storage.py", "f'identity_{thought_id}'"): (
        NodeType.IDENTITY,
        "identity_th_seed_1f2e",
        NOTE,
    ),
    ("ciris_adapters/ciris_accord_metrics/services.py", "self._EVENTS_TOTAL_NODE_ID"): (
        NodeType.CONFIG,
        "accord_metrics/trace_events_total",
        NOTE,
    ),
    # Measurements: their type alone says it.
    (ENGINE + "services/graph/memory_service.py", "node_id"): (NodeType.TSDB_DATA, "metric_cpu_1", NOTE),
    # What somebody else made: the caller of the API, the model, a node that was read.
    (ENGINE + "adapters/api/routes/memory.py", "node_id"): PASSED_ON,
    (ENGINE + "adapters/api/routes/memory_query_helpers.py", "node_id"): PASSED_ON,
    (ENGINE + "adapters/base_observer.py", "rid"): PASSED_ON,
    (ENGINE + "dma/fsaspdma.py", "llm_result.node_id"): PASSED_ON,
    (ENGINE + "dma/msaspdma.py", "llm_result.node_id"): PASSED_ON,
    (ENGINE + "persistence/models/graph.py", "d['node_id']"): PASSED_ON,
    (ENGINE + "services/graph/memory_service.py", "node.id"): PASSED_ON,
    (ENGINE + "services/graph/memory_service.py", "stored.id"): PASSED_ON,
    (ENGINE + "services/graph/memory_service.py", "connected_node.id"): PASSED_ON,
}

# (file, the key as it is written there) -> (a key it makes, whether the agent keeps it)
SETTINGS: Dict[Tuple[str, str], Optional[Tuple[str, bool]]] = {
    (ENGINE + "runtime/config_migration.py", "'cognitive_state_behaviors'"): ("cognitive_state_behaviors", KEPT),
    (ENGINE + "runtime/config_migration.py", "'tickets'"): ("tickets", KEPT),
    (ENGINE + "services/governance/adaptive_filter/service.py", "self._config_key"): ("adaptive_filter.config", KEPT),
    (ENGINE + "services/governance/adaptive_filter/service.py", "self._profiles_key"): (
        "adaptive_filter.profiles",
        KEPT,
    ),
    # Of the device, or of the process on it.
    (ENGINE + "adapters/api/routes/telemetry_export.py", "EXPORT_DESTINATIONS_KEY"): (EXPORT_DESTINATIONS_KEY, NOTE),
    (ENGINE + "persistence/llm_providers.py", "RUNTIME_PROVIDERS_CONFIG_KEY"): (RUNTIME_PROVIDERS_CONFIG_KEY, NOTE),
    (ENGINE + "runtime/llm_order.py", "ORDER_CONFIG_KEY"): (ORDER_CONFIG_KEY, NOTE),
    (ENGINE + "utils/agent_mode_broker.py", "AGENT_MODE_CONFIG_KEY"): (AGENT_MODE_CONFIG_KEY, NOTE),
    (ENGINE + "runtime/service_initializer.py", "section_name"): ("log_level", NOTE),
    (ENGINE + "runtime/service_initializer.py", "full_key"): ("security.secrets_encryption_key_env", NOTE),
    (ENGINE + "runtime/config_migration.py", "f'adapter.{adapter_id}.config'"): ("adapter.api.config", NOTE),
    (ENGINE + "runtime/config_migration.py", "f'adapter.{adapter_id}.{key}'"): ("adapter.api.port", NOTE),
    (ENGINE + "runtime/initialization_steps.py", "config_key"): ("adapter.sync.type", NOTE),
    (ENGINE + "runtime/adapter_manager.py", "config_key"): ("adapter.discord_1.type", NOTE),
    **{
        (ENGINE + "runtime/adapter_manager.py", f"f'adapter.{{adapter_id}}.{what}'"): (
            f"adapter.discord_1.{what}",
            NOTE,
        )
        for what in ("config", "type", "occurrence_id", "persist", "env_vars")
    },
    (ENGINE + "services/runtime/adapter_configuration/service.py", "key"): ("adapter_config:discord:discord_1", NOTE),
    (ENGINE + "services/runtime/control_service/service.py", "backup_key"): ("backup_20261226_010203", NOTE),
    ("ciris_adapters/mcp_client/adapter.py", "key"): (
        f"{MCPAdapterConfig().config_key_prefix}.filesystem",
        NOTE,
    ),
    # What the owner or the agent names.
    (ENGINE + "adapters/api/routes/config.py", "key"): PASSED_ON,
    (ENGINE + "services/runtime/control_service/service.py", "path"): PASSED_ON,
    (ENGINE + "services/runtime/control_service/service.py", "key"): PASSED_ON,
}


def _written(expression: ast.expr) -> str:
    """An id as the code writes it. What a f-string computes in more than a few words is left out."""
    if not isinstance(expression, ast.JoinedStr):
        return ast.unparse(expression)
    parts = []
    for value in expression.values:
        if isinstance(value, ast.Constant):
            parts.append(str(value.value))
        elif isinstance(value, ast.FormattedValue):
            computed = ast.unparse(value.value)
            parts.append("{" + (computed if len(computed) <= 45 else "…") + "}")
    return "f'" + "".join(parts) + "'"


def _writers() -> Iterator[Tuple[str, str, str, int]]:
    """Each place that makes a node or sets a setting: which of the two, its file, the id or key as written, the line.

    The schemas are left out: ``to_graph_node`` there gives a typed node the type and the id its maker gave it. So is
    the mock model, whose nodes are the agent's own answers.
    """
    for top in ("ciris_engine/logic", "ciris_adapters"):
        for path in sorted((ROOT / top).rglob("*.py")):
            name = path.relative_to(ROOT).as_posix()
            text = path.read_text(encoding="utf-8")
            if name.startswith("ciris_adapters/mock_llm/") or not ("GraphNode(" in text or "set_config(" in text):
                continue
            for call in ast.walk(ast.parse(text)):
                if not isinstance(call, ast.Call):
                    continue
                called = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")
                named = {k.arg: k.value for k in call.keywords}
                if called == "GraphNode" and "id" in named:
                    yield "node", name, _written(named["id"]), call.lineno
                elif called == "set_config" and (call.args or "key" in named):
                    yield "setting", name, _written(named["key"] if "key" in named else call.args[0]), call.lineno


def test_every_writer_is_known() -> None:
    found = {("node", *key) for key in NODES} | {("setting", *key) for key in SETTINGS}
    written = {(what, file, how): line for what, file, how, line in _writers()}
    new = [f"{key[1]}:{line} writes a {key[0]} {key[2]}" for key, line in written.items() if key not in found]
    assert not new, "does the agent keep it in every place? Say so here and in kept_nodes.py: " + "; ".join(new)
    gone = [f"{file}: {what} {how}" for what, file, how in found if (what, file, how) not in written]
    assert not gone, "no longer in the code: " + "; ".join(gone)


def test_which_of_them_the_agent_keeps() -> None:
    nodes = [known for known in NODES.values() if known is not None]
    settings = [(NodeType.CONFIG, f"config:{known[0]}", known[1]) for known in SETTINGS.values() if known is not None]
    wrong = [(t.value, node_id) for t, node_id, kept in nodes + settings if is_kept(t, node_id) is not kept]
    assert not wrong, f"kept_nodes.py says otherwise of {wrong}"


def test_settings_of_the_process_are_the_places_own() -> None:
    """Each start writes them from its own environment: kept, two places would overwrite each other's for ever."""
    for section in EssentialConfig.model_fields:
        assert not is_kept(NodeType.CONFIG, f"config:{section}")
        assert not is_kept(NodeType.CONFIG, f"config:{section}.anything")


def test_a_setting_the_owner_makes_is_kept_whatever_it_is_called() -> None:
    assert is_kept(NodeType.CONFIG, "config:resources.token_budget.limit")
    assert is_kept(NodeType.CONFIG, "config:my.own.setting")
    # It only begins like a section.
    assert is_kept(NodeType.CONFIG, "config:databases")


def test_a_memory_that_sounds_like_a_note_is_kept() -> None:
    for node_type, node_id in (
        (NodeType.CONCEPT, "pattern_language"),
        (NodeType.CONCEPT, "insight_into_grief"),
        (NodeType.CONCEPT, "problem_solving"),
        (NodeType.CONCEPT, "emergency_stop"),
        (NodeType.CONCEPT, "pattern_of_life_2026"),
        (NodeType.AGENT, "startup_culture"),
        (NodeType.OBSERVATION, "observation_1"),
        (NodeType.BEHAVIORAL, "behavioral_notes"),
        (NodeType.SOCIAL, "social_contract"),
        (NodeType.IDENTITY, "identity_politics"),
    ):
        assert is_kept(node_type, node_id), node_id
        assert not looks_like_a_note(node_id), node_id


def test_measurements_and_the_audit_trail_are_never_kept() -> None:
    for node_type in frozenset(NodeType) - KEPT_TYPES:
        assert not is_kept(node_type, "anything at all")
    assert {NodeType.AUDIT_ENTRY, NodeType.TSDB_DATA} <= frozenset(NodeType) - KEPT_TYPES


def test_an_end_that_is_no_node_is_told_by_its_id() -> None:
    assert looks_like_a_note("pattern_tool_usage_2_1766700000")
    assert looks_like_a_note("startup_2026-12-26T01:02:03+00:00")
    assert not looks_like_a_note("agent_identity")
    assert not looks_like_a_note("insight_th_followup_1f2e_1766700000")
