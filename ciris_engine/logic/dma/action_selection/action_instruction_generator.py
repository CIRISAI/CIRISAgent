"""
Dynamic Action Instruction Generator for CIRIS Agent.

Generates action parameter schemas and instructions dynamically based on
registered action handlers and their parameter schemas.
"""

import json
import logging
from typing import Any, Dict, FrozenSet, List, Optional, Set, Type

from pydantic import BaseModel

from ciris_engine.logic.utils.jsondict_helpers import get_dict, get_str
from ciris_engine.schemas.actions.parameters import (
    DeferParams,
    ForgetParams,
    MemorizeParams,
    ObserveParams,
    PonderParams,
    RecallParams,
    RejectParams,
    SpeakParams,
    TaskCompleteParams,
    ToolParams,
)
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.types import JSONDict

logger = logging.getLogger(__name__)

#: Services registered as tool services that offer no tools, by name. Each is named once in a run: the tools are
#: gathered for every thought, and the Verify service, which is registered so for its licence checks, was named in a
#: warning every time (CIRISAgent#1511).
_NAMED_AS_HAVING_NO_TOOLS: Set[str] = set()


class ActionInstructionGenerator:
    """Generates dynamic action instructions based on registered handlers and schemas."""

    # Map action types to their parameter schemas
    ACTION_PARAM_SCHEMAS: Dict[HandlerActionType, Type[BaseModel]] = {
        HandlerActionType.OBSERVE: ObserveParams,
        HandlerActionType.SPEAK: SpeakParams,
        HandlerActionType.TOOL: ToolParams,
        HandlerActionType.PONDER: PonderParams,
        HandlerActionType.REJECT: RejectParams,
        HandlerActionType.DEFER: DeferParams,
        HandlerActionType.MEMORIZE: MemorizeParams,
        HandlerActionType.RECALL: RecallParams,
        HandlerActionType.FORGET: ForgetParams,
        HandlerActionType.TASK_COMPLETE: TaskCompleteParams,
    }

    def __init__(self, service_registry: Optional[Any] = None, bus_manager: Optional[Any] = None):
        """Initialize with optional service registry and multi-service sink for tool discovery."""
        self.service_registry = service_registry
        self.bus_manager = bus_manager
        self._cached_instructions: Optional[str] = None
        #: The task's effective tool grant, set by the context builder per prompt; None shows every cached tool.
        #: A tool outside it is simply absent from the TOOL schema.
        self.granted_tools: Optional[FrozenSet[str]] = None

    def generate_action_instructions(self, available_actions: Optional[List[HandlerActionType]] = None) -> str:
        """Generate complete action parameter instructions dynamically."""

        if available_actions is None:
            available_actions = list(HandlerActionType)

        instructions = []
        instructions.append("FLAT field schemas per action (DO NOT use nested 'action_parameters'):")

        for action_type in available_actions:
            if action_type in self.ACTION_PARAM_SCHEMAS:
                schema_text = self._generate_schema_for_action(action_type)
                if schema_text:
                    instructions.append(schema_text)

        return "\n".join(instructions)

    def _generate_schema_for_action(self, action_type: HandlerActionType) -> str:
        """Generate schema text for a specific action type."""

        param_class = self.ACTION_PARAM_SCHEMAS.get(action_type)
        if not param_class:
            return ""

        # Add action-specific guidance with flat field names matching ASPDMALLMResult
        if action_type == HandlerActionType.SPEAK:
            return "SPEAK: speak_content (string, required) - the response text to speak"

        elif action_type == HandlerActionType.PONDER:
            return "PONDER: ponder_questions (list of strings, required) - 2-3 clarifying questions"

        elif action_type == HandlerActionType.MEMORIZE:
            return self._format_memory_action_schema("MEMORIZE")

        elif action_type == HandlerActionType.RECALL:
            return self._format_memory_action_schema("RECALL")

        elif action_type == HandlerActionType.FORGET:
            # No fields: FSASPDMA names the node, with the graph in front of it (#1027).
            return (
                "FORGET: no additional fields.\n"
                "Say in your reasoning what should be forgotten and why. "
                "A follow-up step shows you the nodes that exist and identifies the one to remove."
            )

        elif action_type == HandlerActionType.DEFER:
            # Routed (#974 step 0, FSD/RESEARCH_PROMPT_OVERRIDES.md §11): the
            # DEFER policy is the outcome variable's own doctrine [M-4] and
            # lives in prompts/action_selection_pdma.yml, not in Python.
            # (class: axiotic per FSD §10.2 — value doctrine in a schema site.)
            return self._defer_policy_text()

        elif action_type == HandlerActionType.REJECT:
            # Use flat field names matching ASPDMALLMResult
            return "REJECT: reject_reason (string, required), reject_create_filter (boolean, optional)\nSet reject_create_filter=true to prevent similar future requests."

        elif action_type == HandlerActionType.TOOL:
            return self._generate_tool_schema()

        elif action_type == HandlerActionType.TASK_COMPLETE:
            # Use flat field names matching ASPDMALLMResult
            return (
                "TASK_COMPLETE: completion_reason (string, optional, default: 'Task completed successfully')\n"
                "Use when task is done, impossible, unnecessary, or cannot be actioned."
            )

        elif action_type == HandlerActionType.OBSERVE:
            # Use flat field names matching ASPDMALLMResult
            return "OBSERVE: observe_active (boolean, default: true)\nSet observe_active=true to actively observe."

        else:
            # For all other actions, use the dynamically generated schema. Only
            # here: model_json_schema() was computed for every action of every
            # thought and discarded by all the branches above (~7% of the
            # event loop under a burst).
            schema_str = self._simplify_schema(param_class.model_json_schema())
            return f"{action_type.value.upper()}: {schema_str}"

    def _defer_policy_text(self) -> str:
        """The DEFER policy — one routed source, no inline copy (#974 step 0).

        Single source of truth: the ``action_params_defer_guidance`` field of
        ``prompts/action_selection_pdma.yml``, loaded through ``DMAPromptLoader``
        so localized templates and the research-override ``dma_prompt``
        namespace both intercept it
        (key: ``action_selection_pdma.action_params_defer_guidance``).

        A localized template that predates the key serves the base-locale
        doctrine — exactly what the inline English literal did for every
        locale before the routing, so composed bytes are unchanged.
        """
        from ciris_engine.logic.dma.prompt_loader import DEFAULT_LANGUAGE, get_prompt_loader
        from ciris_engine.logic.utils.localization import current_thought_language

        loader = get_prompt_loader(language=current_thought_language())
        text = loader.load_prompt_template("action_selection_pdma").action_params_defer_guidance
        if text:
            return text
        if loader.language != DEFAULT_LANGUAGE:
            base_text = (
                get_prompt_loader(DEFAULT_LANGUAGE)
                .load_prompt_template("action_selection_pdma")
                .action_params_defer_guidance
            )
            if base_text:
                return base_text
        raise ValueError(
            "action_selection_pdma.yml no longer defines action_params_defer_guidance — "
            "the DEFER policy has no source. #974 routed it out of Python; it must live in the YAML."
        )

    def _format_memory_action_schema(self, action_name: str) -> str:
        """What ASPDMA is told about MEMORIZE and RECALL: when to pick them, not how to fill them.

        The node, its attributes and the query are settled by the verb's second
        pass (MSASPDMA / RSASPDMA), which has the graph's addressing conventions
        and the nodes that already exist. ASPDMA had neither, and the fields it
        used to fill here were discarded (#1027).
        """
        if action_name == "MEMORIZE":
            return (
                "MEMORIZE: memorize_scope (string: local|identity|environment|community)\n"
                "For memorize_scope: use 'local' for user/channel data, 'identity' for personal "
                "facts/beliefs, 'environment' for external/internet data.\n"
                "Do not choose a node or attributes here. "
                "A follow-up step shows you the graph's conventions and the nodes that already exist."
            )

        elif action_name == "RECALL":
            return (
                "RECALL: no additional fields.\n"
                "Say in your reasoning what you are looking for. "
                "A follow-up step builds the query against the nodes that exist."
            )

        # Should not reach here
        return f"{action_name}: {{}}"

    def _generate_tool_schema(self) -> str:
        """Generate dynamic tool schema based on available tools.

        CRITICAL: This method MUST use pre-cached tools. No fallbacks, no hardcoded tools.
        If tools aren't available, we fail loudly so the issue is obvious.
        """
        base_schema = (
            'TOOL: {"name": string (tool name), "parameters": Dict[str, str|int|float|bool|List[str]|Dict[str,str]]}'
        )

        # Check for pre-cached tools first (set by async caller before prompt building)
        if hasattr(self, "_cached_tools") and self._cached_tools:
            granted = getattr(self, "granted_tools", None)
            shown: JSONDict = (
                self._cached_tools
                if granted is None
                else {
                    k: t
                    for k, t in self._cached_tools.items()
                    if (t.get("name", k) if isinstance(t, dict) else k) in granted
                }
            )
            if not shown:
                return base_schema
            logger.info(f"[TOOL_SCHEMA] Using {len(shown)} pre-cached tools")
            tools_text = self._format_tools_for_prompt(shown)
            # Log the exact tool names being presented to the LLM
            tool_names = [t.get("name", k) if isinstance(t, dict) else k for k, t in shown.items()]
            logger.info(f"[TOOL_SCHEMA] Tool names for LLM prompt: {tool_names}")
            return base_schema + tools_text

        # No service registry = no tools
        if not self.service_registry:
            logger.error("[TOOL_SCHEMA] FAIL: No service_registry available - cannot discover tools!")
            return base_schema + "\n\n⚠️ ERROR: No tool service registry available. Tools cannot be discovered."

        # Service registry exists but no cached tools - this is a bug in the caller
        logger.error(
            "[TOOL_SCHEMA] FAIL: service_registry exists but _cached_tools not set! "
            "Caller must call await pre_cache_tools() before generating schema. "
            "This is a bug - tools should be fetched asynchronously before prompt building."
        )
        return base_schema + "\n\n⚠️ ERROR: Tools not pre-cached. Call pre_cache_tools() before schema generation."

    async def pre_cache_tools(self) -> int:
        """Pre-cache tools from all registered tool services.

        MUST be called before generate_action_instructions() to populate _cached_tools.
        Returns the number of tools cached.
        """
        if not self.service_registry:
            logger.warning("[TOOL_CACHE] No service_registry - cannot cache tools")
            self._cached_tools: JSONDict = {}
            return 0

        all_tools: JSONDict = {}
        tool_services = self.service_registry.get_services_by_type("tool")

        logger.info(f"[TOOL_CACHE] Discovering tools from {len(tool_services)} tool service(s)...")

        for tool_service in tool_services:
            service_name = getattr(tool_service, "adapter_name", type(tool_service).__name__)
            try:
                await self._cache_tools_from_service(tool_service, service_name, all_tools)
            except Exception as e:
                logger.error(f"[TOOL_CACHE] {service_name}: FAILED to get tools: {e}")

        self._cached_tools = all_tools
        logger.info(f"[TOOL_CACHE] [OK] Cached {len(all_tools)} total tools: {list(all_tools.keys())}")
        # Log individual tool names for debugging LLM tool selection
        for tool_key, tool_info in all_tools.items():
            tool_name = tool_info.get("name", tool_key) if isinstance(tool_info, dict) else tool_key
            service = tool_info.get("service", "unknown") if isinstance(tool_info, dict) else "unknown"
            logger.debug(f"[TOOL_CACHE] Tool available: '{tool_name}' (service={service}, key={tool_key})")
        return len(all_tools)

    async def _cache_tools_from_service(self, tool_service: Any, service_name: str, all_tools: JSONDict) -> None:
        """Cache tools from a single tool service into all_tools dict."""
        if hasattr(tool_service, "get_all_tool_info"):
            await self._cache_from_tool_info_api(tool_service, service_name, all_tools)
        elif hasattr(tool_service, "get_available_tools"):
            await self._cache_from_available_tools_api(tool_service, service_name, all_tools)
        elif service_name not in _NAMED_AS_HAVING_NO_TOOLS:
            _NAMED_AS_HAVING_NO_TOOLS.add(service_name)
            logger.warning(
                f"[TOOL_CACHE] {service_name}: No get_all_tool_info or get_available_tools method! "
                "It offers no tools. This is said once in a run."
            )

    async def _cache_from_tool_info_api(self, tool_service: Any, service_name: str, all_tools: JSONDict) -> None:
        """Cache tools using the get_all_tool_info() API."""
        tool_infos = await tool_service.get_all_tool_info()
        logger.info(f"[TOOL_CACHE] {service_name}: Found {len(tool_infos)} tools via get_all_tool_info()")

        for tool_info in tool_infos:
            tool_name = tool_info.name
            tool_key = f"{tool_name}_{service_name}" if tool_name in all_tools else tool_name

            enhanced_info: JSONDict = {
                "name": tool_name,
                "service": service_name,
                "description": tool_info.description,
                "parameters": (tool_info.parameters.model_dump() if tool_info.parameters else {}),
            }
            if hasattr(tool_info, "when_to_use") and tool_info.when_to_use:
                enhanced_info["when_to_use"] = tool_info.when_to_use

            all_tools[tool_key] = enhanced_info
            logger.debug(f"[TOOL_CACHE]   - {tool_name}: {tool_info.description[:50]}...")

    async def _cache_from_available_tools_api(self, tool_service: Any, service_name: str, all_tools: JSONDict) -> None:
        """Cache tools using the get_available_tools() API."""
        service_tools = await tool_service.get_available_tools()
        logger.info(f"[TOOL_CACHE] {service_name}: Found {len(service_tools)} tools via get_available_tools()")

        if isinstance(service_tools, list):
            self._cache_tools_from_list(service_tools, service_name, all_tools)
        elif isinstance(service_tools, dict):
            self._cache_tools_from_dict(service_tools, service_name, all_tools)

    def _cache_tools_from_list(self, service_tools: List[str], service_name: str, all_tools: JSONDict) -> None:
        """Cache tools from a list of tool names."""
        for tool_name in service_tools:
            tool_key = f"{tool_name}_{service_name}" if tool_name in all_tools else tool_name
            all_tools[tool_key] = {
                "name": tool_name,
                "description": "No description available",
                "service": service_name,
            }

    def _cache_tools_from_dict(self, service_tools: Dict[str, Any], service_name: str, all_tools: JSONDict) -> None:
        """Cache tools from a dict of tool name to tool info."""
        for tool_name, tool_info in service_tools.items():
            tool_key = f"{tool_name}_{service_name}" if tool_name in all_tools else tool_name
            enhanced_info: JSONDict = {
                "name": tool_name,
                "service": service_name,
                "description": (
                    tool_info.get("description", "No description") if isinstance(tool_info, dict) else "No description"
                ),
            }
            if isinstance(tool_info, dict):
                if "parameters" in tool_info:
                    enhanced_info["parameters"] = tool_info["parameters"]
                if "when_to_use" in tool_info:
                    enhanced_info["when_to_use"] = tool_info["when_to_use"]
            all_tools[tool_key] = enhanced_info

    def _format_tools_for_prompt(self, all_tools: JSONDict) -> str:
        """Format cached tools into concise prompt text.

        ASPDMA gets concise tool summaries - full documentation is provided
        by TSASPDMA when a TOOL action is selected. This keeps the ASPDMA
        prompt focused on action selection, not tool details.

        IMPORTANT: Tool names are formatted to emphasize exact matching.
        ASPDMA must use the exact tool_name shown here.
        """
        if not all_tools:
            return "\n\n⚠️ No tools registered. TOOL action is not available."

        tools_info = []
        tools_info.append("\nAvailable tools (use EXACT tool_name shown, TSASPDMA will handle parameters):")

        logger.info(f"[TOOL_PROMPT] Formatting {len(all_tools)} tools for ASPDMA prompt")

        for tool_key, tool_info_raw in all_tools.items():
            tool_info = get_dict({"info": tool_info_raw}, "info", {})
            tool_name = get_str(tool_info, "name", "")
            tool_service = get_str(tool_info, "service", "")

            # Use when_to_use for concise guidance, fall back to truncated description
            when_to_use = get_str(tool_info, "when_to_use", "")
            if not when_to_use:
                desc = get_str(tool_info, "description", "")
                when_to_use = desc[:80] + "..." if len(desc) > 80 else desc

            # Format: tool_name (exact): concise guidance (from service)
            # Emphasize exact name matching by quoting the tool name
            tool_line = f'  - tool_name="{tool_name}": {when_to_use}'
            if tool_service and tool_service != tool_name:
                tool_line += f" (from {tool_service})"
            tools_info.append(tool_line)

            # Log each tool being added to help debug tool selection issues
            logger.debug(f'[TOOL_PROMPT] Added to prompt: tool_name="{tool_name}" when_to_use="{when_to_use[:60]}..."')

        final_tools_str = "\n".join(tools_info)
        logger.info(f"[TOOL_PROMPT] Final tools section length: {len(final_tools_str)} chars")
        return final_tools_str

    def _simplify_schema(self, schema: JSONDict) -> str:
        """Simplify a JSON schema to a readable format."""
        from ciris_engine.logic.utils.jsondict_helpers import get_list

        properties = get_dict(schema, "properties", {})
        required_raw = schema.get("required", [])
        required = list(required_raw) if isinstance(required_raw, list) else []

        params = []
        for prop_name, prop_schema_raw in properties.items():
            # Convert prop_schema to dict
            prop_schema = get_dict({"s": prop_schema_raw}, "s", {})

            # Handle complex types (anyOf, oneOf, allOf)
            prop_type = self._extract_type(prop_schema)

            if prop_name in required:
                params.append(f'"{prop_name}": {prop_type} (required)')
            else:
                default = prop_schema.get("default")
                if default is not None:
                    params.append(f'"{prop_name}"?: {prop_type} (default: {default})')
                else:
                    params.append(f'"{prop_name}"?: {prop_type}')

        return "{" + ", ".join(params) + "}"

    def _extract_type(self, prop_schema: JSONDict) -> str:
        """Extract type information from a property schema, handling complex types."""
        # Direct type
        if "type" in prop_schema:
            base_type = get_str(prop_schema, "type", "any")

            # Handle object types with additionalProperties
            if base_type == "object" and "additionalProperties" in prop_schema:
                add_props = get_dict(prop_schema, "additionalProperties", {})
                if get_str(add_props, "type", "") == "string":
                    return "Dict[str, str]"

            return str(base_type)

        # Handle anyOf (nullable types)
        if "anyOf" in prop_schema:
            types = []
            anyof_raw = prop_schema.get("anyOf", [])
            anyof_list = list(anyof_raw) if isinstance(anyof_raw, list) else []

            for option_raw in anyof_list:
                option = get_dict({"o": option_raw}, "o", {})
                opt_type = get_str(option, "type", "")

                if opt_type == "null":
                    continue  # Skip null option
                elif opt_type == "object":
                    # Check if it's a Dict[str, str]
                    if "additionalProperties" in option:
                        add_props = get_dict(option, "additionalProperties", {})
                        if get_str(add_props, "type", "") == "string":
                            types.append("Dict[str, str]")
                        else:
                            types.append("object")
                    else:
                        types.append("object")
                else:
                    types.append(opt_type if opt_type else "any")

            return types[0] if len(types) == 1 else " | ".join(types)

        # Handle oneOf, allOf similarly if needed
        return "any"

    def get_action_guidance(self, action_type: HandlerActionType) -> str:
        """Get specific guidance for an action type."""

        if action_type == HandlerActionType.DEFER:
            # De-duplicated (#974 step 0): this method used to carry a SECOND,
            # divergent statement of the DEFER policy. Two copies of a value
            # doctrine is its own defect — every caller now serves the one
            # routed source (action_selection_pdma.action_params_defer_guidance).
            return self._defer_policy_text()

        guidance_map = {
            HandlerActionType.SPEAK: ("If 'SPEAK' is chosen, set 'speak_content' to the substantive response string."),
            HandlerActionType.PONDER: (
                "If 'PONDER' is chosen, 'ponder_questions' MUST list 2-3 distinct, NEW questions "
                "to resolve ambiguity, building upon any previous ponder_notes."
            ),
            HandlerActionType.OBSERVE: ("If 'OBSERVE' is chosen to gather more context, set 'observe_active' to true."),
            HandlerActionType.REJECT: (
                "Use 'REJECT' only for requests that are fundamentally unserviceable. "
                "Set 'reject_create_filter' to true to prevent similar requests."
            ),
            HandlerActionType.TASK_COMPLETE: (
                "Use 'TASK_COMPLETE' when: task is done, impossible, unnecessary, or unclear. "
                "Set 'completion_reason' to explain why the task is complete."
            ),
        }

        return guidance_map.get(action_type, "")
