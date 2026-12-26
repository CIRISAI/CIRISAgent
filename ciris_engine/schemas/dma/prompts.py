"""
Prompt-related schemas for DMA system.

Provides typed schemas with properly typed structures for prompt management.
"""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

from ciris_engine.schemas.types import JSONDict


class PromptTemplate(BaseModel):
    """A single prompt template with metadata."""

    name: str = Field(..., description="Template name/identifier")
    content: str = Field(..., description="Template content with {variable} placeholders")
    description: Optional[str] = Field(None, description="What this template is for")

    # Template metadata
    version: str = Field("1.0", description="Template version")
    category: str = Field("general", description="Template category")
    requires_accord: bool = Field(False, description="Whether ACCORD_TEXT should be prepended")

    # Variable requirements
    required_variables: List[str] = Field(default_factory=list, description="Required template variables")
    optional_variables: List[str] = Field(default_factory=list, description="Optional template variables")

    # Usage hints
    usage_context: Optional[str] = Field(None, description="When to use this template")
    example_output: Optional[str] = Field(None, description="Example of filled template")

    model_config = ConfigDict(extra="forbid", defer_build=True)


class PromptCollection(BaseModel):
    """Collection of prompt templates for a DMA component."""

    # Metadata
    component_name: str = Field(..., description="Name of the DMA component")
    description: str = Field(..., description="Description of this prompt collection")
    version: str = Field("1.0", description="Collection version")

    # The locale of the file this collection was read from, after any fallback to English (#1366 locale record).
    # None when unknown (built in code, or a research manifest replaced fields).
    served_language: Optional[str] = Field(None, description="Locale of the template file actually served")

    # Core prompt sections
    system_header: Optional[str] = Field(None, description="System message header")
    # #1366 — engine-owned ASPDMA contract rendered right after `system_header`;
    # a template override of `system_header` cannot replace it.
    stage_contract: Optional[str] = Field(None, description="Engine-owned stage contract (not template-overridable)")
    system_guidance_header: Optional[str] = Field(None, description="System guidance header")
    # #1366 item 12 — where the stage sits and what it cannot see. A STRUCTURAL field: the composer emits it as
    # its own `pipeline_position` segment right after `system_guidance_header` (ASPDMA: right before
    # `stage_contract`), then `system_guidance_header_tail`, the rest of the header. It used to sit inside the
    # header and was found by its English heading, which a translated template does not carry.
    pipeline_position: Optional[str] = Field(None, description="Engine-owned pipeline-position paragraph")
    system_guidance_header_tail: Optional[str] = Field(
        None, description="System guidance header, after the pipeline-position paragraph"
    )

    # Domain-specific prompts
    domain_principles: Optional[str] = Field(None, description="Domain principles template")
    evaluation_steps: Optional[str] = Field(None, description="Evaluation steps template")
    evaluation_criteria: Optional[str] = Field(None, description="Evaluation criteria template")

    # Response formatting
    response_format: Optional[str] = Field(None, description="Response format guidance")
    response_guidance: Optional[str] = Field(None, description="Response guidance template")
    decision_format: Optional[str] = Field(None, description="Decision format template")

    # Action-specific prompts
    action_parameter_schemas: Optional[str] = Field(None, description="Action parameter schemas")

    # Guidance prompts
    ambiguity_guidance: Optional[str] = Field(None, description="Guidance for an ambiguous request")
    action_params_speak_ambiguity_guidance: Optional[str] = Field(None, description="SPEAK action guidance")
    action_params_ponder_guidance: Optional[str] = Field(None, description="PONDER action guidance")
    action_params_observe_guidance: Optional[str] = Field(None, description="OBSERVE action guidance")
    # The DEFER policy — the action-tier outcome doctrine, routed out of the
    # inline Python literal by #974 step 0 (FSD/RESEARCH_PROMPT_OVERRIDES.md §11).
    action_params_defer_guidance: Optional[str] = Field(None, description="DEFER action policy/guidance")
    reasoning_ambiguity_guidance: Optional[str] = Field(
        None, description="Reasoning guidance when the request is ambiguous"
    )

    # Special case prompts
    final_ponder_advisory: Optional[str] = Field(None, description="Final ponder advisory template")
    closing_reminder: Optional[str] = Field(None, description="Closing reminder text")

    # #993 / #995 P1-6 — live YAML fields that were absent from the schema, so
    # the loader parked them in `custom_prompts` and R1 rejected any manifest
    # naming them as "does not reach any LLM prompt". All four reach a model.
    tool_selection_guidance: Optional[str] = Field(None, description="Tool-selection guard for the TOOL action")
    ambiguity_alignment_example: Optional[str] = Field(None, description="Alignment example for an ambiguous request")
    taxonomy_text: Optional[str] = Field(None, description="Rights/needs deferral taxonomy (DSASPDMA)")

    # MSASPDMA's graph-writing guide, split by epistemic class (#1027). Declared
    # so the compose gate's key space — which IS this schema — can address them:
    # a block that is not a field is never counted as an override key, and a
    # regime could vary it while the gate still reported GATE: PASS.
    #
    # Declaring these was impossible until `get_prompt` stopped letting a
    # declared-but-unset field shadow `custom_prompts` (same commit): adding the
    # fields used to blank all five blocks silently.
    memory_model: Optional[str] = Field(None, description="What the graph is: nodes, edges, DREAM (MSASPDMA)")
    addressing_convention: Optional[str] = Field(None, description="Node id conventions (MSASPDMA)")
    attribute_convention: Optional[str] = Field(None, description="Attribute naming (MSASPDMA)")
    scope_convention: Optional[str] = Field(None, description="Graph scope table (MSASPDMA)")
    memory_prohibitions: Optional[str] = Field(None, description="What must not be written (MSASPDMA)")
    tool_correction_section: Optional[str] = Field(None, description="Tool correction-mode guidance (TSASPDMA)")
    context_enrichment_section: Optional[str] = Field(
        None, description="The frame around what the context tools returned (TSASPDMA)"
    )
    m1_statement: Optional[str] = Field(None, description="The sentence that introduces Meta-Goal M-1 (TKASPDMA)")
    m1_text: Optional[str] = Field(
        None, description="Meta-Goal M-1, the shipped ethics text's own line in this locale; not translated (TKASPDMA)"
    )

    # Context integration
    context_integration: Optional[str] = Field(None, description="Context integration template")

    # Agent-specific variations (e.g., "ciris_mode_<prompt_key>")
    agent_variations: Dict[str, str] = Field(default_factory=dict, description="Agent-specific prompt variations")

    # Additional custom prompts
    custom_prompts: Dict[str, str] = Field(default_factory=dict, description="Additional custom prompts")

    # Metadata flags
    # Accord mode: 'full' (default), 'compressed' (for testing/benchmarking), or 'none'
    accord_mode: str = Field("full", description="Accord mode: 'full', 'compressed', or 'none'")
    supports_agent_modes: bool = Field(True, description="Whether agent-specific prompts are supported")

    def get_prompt(self, key: str, agent_name: Optional[str] = None) -> Optional[str]:
        """Get a prompt by key, with agent-specific fallback."""
        # Try agent-specific first
        if agent_name and self.supports_agent_modes:
            agent_key = f"{agent_name.lower()}_mode_{key}"
            if agent_key in self.agent_variations:
                return self.agent_variations[agent_key]

        # Try direct attribute — but only if it actually HOLDS something.
        #
        # `hasattr` is True for every declared field, including one the loader
        # never populated, so an unset field returned its None default and the
        # `custom_prompts` fallback below was never reached. That makes
        # declaring a field for a YAML key actively destructive: the key loads
        # into custom_prompts and works, and the moment someone adds a matching
        # field the block silently becomes empty. Observed while adding the
        # MSASPDMA blocks — declaring the fields blanked five working prompt
        # sections, with no error, because "declared" outranked "present".
        #
        # A field that holds a value still wins, which is what the ordering is
        # for; a field that holds nothing is not an answer.
        value = getattr(self, key, None)
        if value is not None:
            return value  # type: ignore[no-any-return]  # Dynamic attribute lookup

        # Try custom prompts
        if key in self.custom_prompts:
            return self.custom_prompts[key]

        return None

    def to_dict(self) -> JSONDict:
        """Convert to JSON-serializable dictionary for backward compatibility.

        Returns a flattened dictionary containing all prompt strings,
        agent variations, and custom prompts.
        """
        result: JSONDict = {}

        # Add all non-None string fields
        for field_name in self.model_fields:
            value = getattr(self, field_name)
            if isinstance(value, str) and value is not None:
                result[field_name] = value

        # Add agent variations
        result.update(self.agent_variations)

        # Add custom prompts
        result.update(self.custom_prompts)

        return result

    model_config = ConfigDict(extra="forbid", defer_build=True)


class PromptVariable(BaseModel):
    """Definition of a template variable."""

    name: str = Field(..., description="Variable name (without braces)")
    description: str = Field(..., description="What this variable represents")
    type: str = Field("str", description="Variable type: str, int, float, bool, list, dict")
    required: bool = Field(True, description="Whether this variable is required")
    default: Optional[Any] = Field(None, description="Default value if not provided")
    example: Optional[Any] = Field(None, description="Example value")

    # Validation rules
    min_length: Optional[int] = Field(None, description="Minimum length for strings")
    max_length: Optional[int] = Field(None, description="Maximum length for strings")
    allowed_values: Optional[List[Any]] = Field(None, description="Allowed values (enum)")
    pattern: Optional[str] = Field(None, description="Regex pattern for validation")

    model_config = ConfigDict(extra="forbid", defer_build=True)


class PromptMetadata(BaseModel):
    """Metadata about a prompt file or collection."""

    file_path: str = Field(..., description="Path to the prompt file")
    format: str = Field("yaml", description="File format: yaml, json, txt")

    # Versioning
    version: str = Field(..., description="Prompt version")
    last_modified: str = Field(..., description="ISO timestamp of last modification")
    author: Optional[str] = Field(None, description="Author of the prompts")

    # Content summary
    description: str = Field(..., description="What these prompts are for")
    component: str = Field(..., description="Which DMA component uses these")
    prompt_count: int = Field(0, description="Number of prompts in file")

    # Dependencies
    requires: List[str] = Field(default_factory=list, description="Required prompt files")
    imports: List[str] = Field(default_factory=list, description="Imported prompt collections")

    # Usage stats
    usage_count: int = Field(0, description="How many times loaded")
    last_used: Optional[str] = Field(None, description="ISO timestamp of last use")

    model_config = ConfigDict(extra="forbid", defer_build=True)
