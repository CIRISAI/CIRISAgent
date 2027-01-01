"""
Configuration migration utilities for CIRISRuntime.

Handles migration of configuration from bootstrap files to the graph config service,
including adapter configs, tickets config, and cognitive state behaviors.
"""

import logging
from typing import TYPE_CHECKING, Any, Optional

from ciris_engine.schemas.types import JSONDict

if TYPE_CHECKING:
    from ciris_engine.schemas.config.cognitive_state_behaviors import CognitiveStateBehaviors

logger = logging.getLogger(__name__)


def _get_adapter_id(adapter_type: str) -> str:
    """Determine adapter ID from type (handle instance-specific types like 'api:8081')."""
    if ":" in adapter_type:
        base_type, instance_id = adapter_type.split(":", 1)
        return f"{base_type}_{instance_id}"
    return f"{adapter_type}_bootstrap"


def _get_config_dict(adapter_config: Any) -> Any:
    """Extract config dict from adapter config object."""
    return adapter_config.model_dump() if hasattr(adapter_config, "model_dump") else adapter_config


async def _migrate_single_adapter_config(config_service: Any, adapter_type: str, adapter_config: Any) -> None:
    """Migrate a single adapter configuration to graph."""
    adapter_id = _get_adapter_id(adapter_type)
    config_dict = _get_config_dict(adapter_config)

    # Store the full config object
    await config_service.set_config(
        key=f"adapter.{adapter_id}.config",
        value=config_dict,
        updated_by="system_bootstrap",
    )

    # Also store individual config values for easy access
    if isinstance(config_dict, dict):
        for key, value in config_dict.items():
            await config_service.set_config(
                key=f"adapter.{adapter_id}.{key}", value=value, updated_by="system_bootstrap"
            )

    logger.info(f"Migrated adapter config for {adapter_id} to graph")


async def migrate_adapter_configs_to_graph(runtime: Any) -> None:
    """Migrate adapter configurations to graph config service."""
    if not runtime.service_initializer or not runtime.service_initializer.config_service:
        logger.warning("Cannot migrate adapter configs - GraphConfigService not available")
        return

    config_service = runtime.service_initializer.config_service

    for adapter_type, adapter_config in runtime.adapter_configs.items():
        try:
            await _migrate_single_adapter_config(config_service, adapter_type, adapter_config)
        except Exception as e:
            logger.error(f"Failed to migrate adapter config for {adapter_type}: {e}")

    # Migrate tickets config from template (first-run only)
    await migrate_tickets_config_to_graph(runtime)

    # Migrate cognitive state behaviors (pre-1.7 compatibility)
    await migrate_cognitive_state_behaviors_to_graph(runtime)

    # Backfill founding partnerships for pre-existing ROOT users (pre-2.2.9)
    await migrate_founding_partnerships(runtime)


async def migrate_tickets_config_to_graph(runtime: Any) -> None:
    """Migrate tickets config to graph.

    This handles two scenarios:
    1. First-run: Seeds tickets config from template to graph
    2. Pre-1.7.0 upgrade: Adds default DSAR SOPs for existing agents without tickets config

    After migration, tickets.py retrieves config from graph, not template.
    """
    if not runtime.service_initializer or not runtime.service_initializer.config_service:
        logger.warning("Cannot migrate tickets config - GraphConfigService not available")
        return

    config_service = runtime.service_initializer.config_service

    # Check if tickets config already exists in graph
    try:
        existing_config = await config_service.get_config("tickets")
        if existing_config and existing_config.value and existing_config.value.dict_value:
            logger.debug("Tickets config already exists in graph - skipping migration")
            return
    except Exception:
        pass  # Config doesn't exist, proceed with migration

    # Try to get tickets config from template (first-run scenario)
    tickets_config = None
    if runtime.identity_manager and runtime.identity_manager.agent_template:
        tickets_config = runtime.identity_manager.agent_template.tickets

    # If no template available (pre-1.7.0 agent upgrade), create default DSAR SOPs
    if not tickets_config:
        logger.info("No tickets config found - creating default DSAR SOPs for pre-1.7.0 compatibility")
        from ciris_engine.schemas.config.default_dsar_sops import DEFAULT_DSAR_SOPS
        from ciris_engine.schemas.config.tickets import TicketsConfig

        tickets_config = TicketsConfig(enabled=True, sops=DEFAULT_DSAR_SOPS)

    try:
        # Store tickets config as a dict in the graph with IDENTITY scope (WA-protected)
        from ciris_engine.schemas.services.graph_core import GraphScope

        await config_service.set_config(
            key="tickets",
            value=tickets_config.model_dump(),
            updated_by="system_bootstrap",
            scope=GraphScope.IDENTITY,  # Protected - agent cannot modify
        )
        logger.info("Migrated tickets config to graph (IDENTITY scope - WA-protected)")
    except Exception as e:
        logger.error(f"Failed to migrate tickets config to graph: {e}")


def should_skip_cognitive_migration(force_from_template: bool) -> bool:
    """Check if cognitive migration should be skipped (first-run mode without force)."""
    from ciris_engine.logic.setup.first_run import is_first_run

    if is_first_run() and not force_from_template:
        logger.info("[COGNITIVE_MIGRATION] First-run mode: Skipping migration (will seed after setup wizard)")
        return True
    return False


def no_template_cognitive_behaviors() -> "CognitiveStateBehaviors":
    """The stand-in saved when no template could be read: wakeup off, every other state at the schema default.

    Its shutdown mode is the schema's ``always_consent``, which is NOT what Ally's template asks for.
    """
    from ciris_engine.schemas.config.cognitive_state_behaviors import CognitiveStateBehaviors, WakeupBehavior

    return CognitiveStateBehaviors(
        wakeup=WakeupBehavior(enabled=False, rationale="No template loaded - ally-style seamless startup"),
    )


#: Turns the wakeup on for one deployment, whatever its template says. For whoever runs an agent: CIRISManager sets it
#: for the research agents (Eric, 2026-12-31: "The wakeup should be an option turned on by the manager for our research
#: agents"). It only turns on. Leaving a wakeup out is the template's to say, with its reason.
WAKEUP_OPTION = "CIRIS_WAKEUP"


def with_the_wakeup_turned_on(behaviors: Optional["CognitiveStateBehaviors"]) -> Optional["CognitiveStateBehaviors"]:
    """These behaviors, with the wakeup on if the one who runs this agent turned it on. Never stored: without the option
    the next start is as the template says."""
    from ciris_engine.logic.config.env_utils import get_env_var
    from ciris_engine.schemas.config.cognitive_state_behaviors import WakeupBehavior

    asked = (get_env_var(WAKEUP_OPTION) or "").strip().lower() in ("true", "1", "yes", "on")
    if behaviors is None or behaviors.wakeup.enabled or not asked:
        return behaviors
    logger.info(f"[COGNITIVE_LOAD] The wakeup is turned on for this deployment ({WAKEUP_OPTION})")
    turned_on = WakeupBehavior(enabled=True, rationale=f"Turned on for this deployment ({WAKEUP_OPTION})")
    return behaviors.model_copy(update={"wakeup": turned_on})


def is_no_template_stand_in(stored: JSONDict) -> bool:
    """True when the stored config is exactly the stand-in. A config anyone changed differs and is never replaced."""
    from ciris_engine.schemas.config.cognitive_state_behaviors import CognitiveStateBehaviors

    try:
        return CognitiveStateBehaviors.model_validate(stored) == no_template_cognitive_behaviors()
    except ValueError:
        return False


async def check_existing_cognitive_config(config_service: Any) -> bool:
    """Check if cognitive config already exists in graph.

    Returns True if config exists and should skip migration. The no-template stand-in does not count: it is
    replaced once the agent's own template can be read.
    """
    try:
        existing_config = await config_service.get_config("cognitive_state_behaviors")
        if existing_config and existing_config.value and existing_config.value.dict_value:
            stored = existing_config.value.dict_value
            if is_no_template_stand_in(stored):
                logger.info(
                    "[COGNITIVE_MIGRATION] Stored config is the no-template stand-in - looking for the template"
                )
                return False
            existing_wakeup = stored.get("wakeup", {})
            logger.info(
                f"[COGNITIVE_MIGRATION] Config already exists in graph - wakeup.enabled={existing_wakeup.get('enabled', 'MISSING')}"
            )
            logger.info("[COGNITIVE_MIGRATION] Skipping migration (existing config preserved)")
            return True
    except Exception as e:
        logger.info(f"[COGNITIVE_MIGRATION] No existing config in graph (will migrate): {e}")
    return False


async def load_own_template_cognitive_behaviors(runtime: Any) -> Optional["CognitiveStateBehaviors"]:
    """The cognitive behaviors of the template this agent's stored identity was created from, or None.

    An agent with a stored identity loads no template (``IdentityManager.initialize_identity``), so an upgraded
    home without this config used to get the stand-in. The template is used only when its name is the agent's
    id, the same rule as ``IdentityManager._restore_overrides_a_stored_identity_predates``.
    """
    from ciris_engine.logic.utils.path_resolution import find_template_file
    from ciris_engine.logic.utils.profile_loader import load_template

    identity = getattr(runtime, "agent_identity", None)
    if identity is None:
        return None
    template_name = getattr(getattr(runtime, "essential_config", None), "default_template", "default")
    template_path = find_template_file(template_name)
    template = await load_template(template_path) if template_path else None
    if template is None or template.name != identity.agent_id:
        logger.warning(
            f"[COGNITIVE_MIGRATION] Template {template_name!r} is not the one {identity.agent_id!r} was created from"
        )
        return None
    return template.cognitive_state_behaviors


def get_cognitive_behaviors_from_template(runtime: Any) -> Optional[Any]:
    """Get cognitive behaviors from the agent template if available."""
    logger.info(f"[COGNITIVE_MIGRATION] identity_manager={runtime.identity_manager is not None}")
    if not runtime.identity_manager or not runtime.identity_manager.agent_template:
        logger.info("[COGNITIVE_MIGRATION] No template available (identity_manager or agent_template is None)")
        return None

    template = runtime.identity_manager.agent_template
    logger.info(f"[COGNITIVE_MIGRATION] Template loaded: name={getattr(template, 'name', 'UNKNOWN')}")
    cognitive_behaviors = getattr(template, "cognitive_state_behaviors", None)
    if cognitive_behaviors:
        logger.info(
            f"[COGNITIVE_MIGRATION] Template has cognitive_state_behaviors: wakeup.enabled={cognitive_behaviors.wakeup.enabled}"
        )
    else:
        logger.info("[COGNITIVE_MIGRATION] Template has NO cognitive_state_behaviors attribute")
    return cognitive_behaviors


def create_legacy_cognitive_behaviors() -> Any:
    """Create pre-1.7 compatible cognitive behaviors config."""
    from ciris_engine.schemas.config.cognitive_state_behaviors import (
        CognitiveStateBehaviors,
        DreamBehavior,
        StateBehavior,
        StatePreservationBehavior,
    )

    logger.info("No cognitive state behaviors found - creating pre-1.7 compatible config")
    return CognitiveStateBehaviors(
        play=StateBehavior(
            enabled=False,
            rationale="Pre-1.7 agent: PLAY state not available in legacy version",
        ),
        dream=DreamBehavior(
            enabled=False,
            auto_schedule=False,
            rationale="Pre-1.7 agent: DREAM state not available in legacy version",
        ),
        solitude=StateBehavior(
            enabled=False,
            rationale="Pre-1.7 agent: SOLITUDE state not available in legacy version",
        ),
        state_preservation=StatePreservationBehavior(
            enabled=True,
            resume_silently=False,
            rationale="Pre-1.7 agent: preserve state across restarts",
        ),
    )


async def save_cognitive_behaviors_to_graph(config_service: Any, cognitive_behaviors: Any) -> None:
    """Save cognitive behaviors to the graph with IDENTITY scope."""
    from ciris_engine.schemas.services.graph_core import GraphScope

    config_dict = cognitive_behaviors.model_dump()
    logger.info(
        f"[COGNITIVE_MIGRATION] Saving to graph: wakeup.enabled={config_dict.get('wakeup', {}).get('enabled', 'MISSING')}"
    )
    await config_service.set_config(
        key="cognitive_state_behaviors",
        value=config_dict,
        updated_by="system_bootstrap",
        scope=GraphScope.IDENTITY,
    )
    logger.info("[COGNITIVE_MIGRATION] SUCCESS - Migrated cognitive state behaviors to graph (IDENTITY scope)")


async def migrate_cognitive_state_behaviors_to_graph(runtime: Any, force_from_template: bool = False) -> None:
    """Migrate cognitive state behaviors to graph.

    This handles two scenarios:
    1. First-run: Seeds cognitive behaviors from template to graph
    2. Pre-1.7.0 upgrade: Adds legacy-compatible behaviors (PLAY/DREAM/SOLITUDE disabled)

    Pre-1.7 agents get:
    - Wakeup: enabled (full identity ceremony)
    - Shutdown: always_consent (Accord compliance)
    - Play/Dream/Solitude: DISABLED (these states didn't exist pre-1.7)

    After migration, StateManager retrieves config from graph, not template.

    Args:
        runtime: The CIRISRuntime instance
        force_from_template: If True, always seed from template (used during resume_from_first_run
            when template is now available). This overwrites any pre-existing config.
    """
    if should_skip_cognitive_migration(force_from_template):
        return

    if not runtime.service_initializer or not runtime.service_initializer.config_service:
        logger.warning("[COGNITIVE_MIGRATION] Cannot migrate - GraphConfigService not available")
        return

    config_service = runtime.service_initializer.config_service

    logger.info("[COGNITIVE_MIGRATION] Starting cognitive state behaviors migration check...")
    logger.info(f"[COGNITIVE_MIGRATION] force_from_template={force_from_template}")

    if not force_from_template:
        if await check_existing_cognitive_config(config_service):
            return
    else:
        logger.info("[COGNITIVE_MIGRATION] Force mode: Will overwrite existing config with template values")

    # Try to get cognitive behaviors from template
    cognitive_behaviors = get_cognitive_behaviors_from_template(runtime)

    if not cognitive_behaviors:
        cognitive_behaviors = await load_own_template_cognitive_behaviors(runtime)

    # If no template available, use ally-style defaults (wakeup disabled for seamless UX).
    # This applies to non_ciris templates, fresh installs without templates, QA testing, API-only mode.
    # Templates that want full wakeup ceremony (e.g., Echo) must explicitly set wakeup.enabled=True.
    if not cognitive_behaviors:
        logger.info("[COGNITIVE_MIGRATION] No template - using ally defaults (wakeup disabled)")
        cognitive_behaviors = no_template_cognitive_behaviors()

    try:
        await save_cognitive_behaviors_to_graph(config_service, cognitive_behaviors)
    except Exception as e:
        logger.error(f"[COGNITIVE_MIGRATION] FAILED to migrate cognitive state behaviors to graph: {e}")


def _attr(node: Any, key: str) -> Any:
    attrs = node.attributes.model_dump() if hasattr(node.attributes, "model_dump") else node.attributes
    return attrs.get(key) if isinstance(attrs, dict) else None


async def migrate_founding_partnerships(runtime: Any) -> None:
    """Backfill founding PARTNERED consent records for pre-existing ROOT users.

    Agents upgraded from releases before 2.2.9 have ROOT Wise Authorities
    that were created without a consent GraphNode.  This migration creates
    PARTNERED consent for each ROOT WA that lacks one, using the same
    _create_founding_partnership() helper used by the setup wizard.

    Also rekeys a founding record stranded under ``provider:subject`` (OAuth
    owners set up on 2.10.0-2.16.x) onto the owner's wa_id.

    Skips first-run mode (new installs get the record from the setup wizard).
    Idempotent: checks for existing consent node before creating.
    """
    from ciris_engine.logic.setup.first_run import is_first_run

    if is_first_run():
        logger.info("[PARTNERSHIP_MIGRATION] First-run mode: skipping (setup wizard handles this)")
        return

    if not runtime.service_initializer or not runtime.service_initializer.auth_service:
        logger.warning("[PARTNERSHIP_MIGRATION] Cannot migrate - AuthenticationService not available")
        return

    auth_service = runtime.service_initializer.auth_service

    try:
        all_was = await auth_service.list_was(active_only=True)
    except Exception as e:
        logger.error(f"[PARTNERSHIP_MIGRATION] Failed to list WAs: {e}")
        return

    from ciris_engine.logic.persistence.models.graph import delete_graph_node, get_graph_node, get_nodes_by_type
    from ciris_engine.schemas.services.authority_core import WARole
    from ciris_engine.schemas.services.graph_core import GraphScope, NodeType

    roots: list[str] = [wa.wa_id for wa in all_was if getattr(wa, "role", None) == WARole.ROOT]
    node_owners: set[str] = set()

    # AND the node-owner roots, which `list_was()` cannot return.
    #
    # STEWARDSHIP AND PARTNERSHIP ARE CO-ESTABLISHED. Stewardship is over a
    # NODE, partnership is with an AGENT, and claiming a node establishes both
    # at the same moment by the same act. The substrate holds up its half — a
    # claimed install carries `ownership:responsible_party:node:v1` — but the
    # partnership half had no counterpart on that path, so it simply never
    # happened.
    #
    # The cause is a filter that is correct in itself: `list_was()` ends with
    # `if _is_brain_wa_row(r)`, excluding `wa-root-*` rows because they are
    # substrate-owned federation identities rather than brain WACertificates
    # (#922). An owner minted by node self-claim is therefore invisible here,
    # `root_was` comes back empty, and a live install logs exactly this while
    # holding a perfectly good root:
    #
    #     [PARTNERSHIP_MIGRATION] No ROOT WAs found - nothing to backfill
    #
    # That is the same filter behind the 2.9.15 setup-wizard lockout. Third
    # consequence of one correct decision: nothing on the self-claim path does
    # the work the brain's classic path does for a newly-minted owner.
    #
    # Read by ROLE from the substrate store, which persist already filters to
    # active rows — the same primitive the setup probe uses, so the two agree
    # about who the owner is rather than each deciding separately.
    try:
        from ciris_engine.logic.persistence.stores.authentication_store import _list_active_by_role

        known = set(roots)
        for row in _list_active_by_role(WARole.ROOT.value):
            node_wa_id = str(row.get("wa_id") or "")
            if node_wa_id and node_wa_id not in known:
                roots.append(node_wa_id)
                node_owners.add(node_wa_id)
                logger.info(
                    "[PARTNERSHIP_MIGRATION] including node-owner root %s — invisible to "
                    "list_was() by design (#922), but stewardship and partnership are "
                    "established together",
                    node_wa_id,
                )
    except Exception as e:  # pragma: no cover - substrate unreadable
        # Not fatal: the brain-side roots above are still worth backfilling, and
        # asserting "no node owner" from a failed read would be the same mistake
        # in the other direction.
        logger.warning("[PARTNERSHIP_MIGRATION] could not read node-owner roots: %s", e)

    if not roots:
        logger.info("[PARTNERSHIP_MIGRATION] No ROOT WAs found - nothing to backfill")
        return

    # REKEY (one-shot): 2.10.0-2.16.x setup wrote a node owner's founding
    # partnership under provider:subject, which nothing reads; their first
    # interact then minted a TEMPORARY row at the wa_id. Such a record names its
    # owner in `linked_wa_id`, so it is found from the graph, never derived from
    # the owner's credential row. Node owners only: an ingress founding record
    # is correctly keyed by its ingress id and is left alone.
    stranded: dict[str, list[str]] = {}
    for node in get_nodes_by_type(NodeType.CONSENT.value, GraphScope.LOCAL) if node_owners else []:
        owner = _attr(node, "linked_wa_id")
        if owner in node_owners and _attr(node, "founding_partnership") is True and node.id != f"consent/{owner}":
            stranded.setdefault(owner, []).append(node.id)

    backfilled = 0
    for wa_id in roots:
        # consent/{wa_id} is the only key: every node login resolves to the wa_id.
        existing = get_graph_node(f"consent/{wa_id}", GraphScope.LOCAL)
        strays = stranded.get(wa_id, [])
        if existing is None or (strays and _attr(existing, "stream") == "temporary"):
            try:
                from ciris_engine.logic.adapters.api.routes.setup.complete import _create_founding_partnership

                _create_founding_partnership(wa_id)
                backfilled += 1
            except Exception as e:
                logger.error(f"[PARTNERSHIP_MIGRATION] Failed to create partnership for {wa_id}: {e}")
                continue
        for stray in strays:
            delete_graph_node(stray, GraphScope.LOCAL)

    if backfilled:
        logger.info(f"[PARTNERSHIP_MIGRATION] Backfilled founding partnerships for {backfilled} ROOT user(s)")
    else:
        logger.info("[PARTNERSHIP_MIGRATION] All ROOT users already have consent records")
