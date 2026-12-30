"""
Agent configuration schemas.

Minimal schemas for agent identity and templates.
"""

from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ciris_engine.schemas.config.cognitive_state_behaviors import CognitiveStateBehaviors
from ciris_engine.schemas.config.tickets import TicketsConfig

# Field description constants to avoid duplication
_DESC_SYSTEM_PROMPT = "Override system prompt"
_DESC_USER_PROMPT_TEMPLATE = "Override user prompt template"
#: Template fields that existed only for the deleted DSDMA and CSDMA evaluators. A template carrying one is refused.
RETIRED_TEMPLATE_FIELDS = ("dsdma_kwargs", "csdma_overrides")

_DESC_ACCORD_HEADER = "Accord mode: 'full' (default), 'compressed' (for testing/benchmarking), or 'none'"


class StewardshipCalculation(BaseModel):
    """Schema for the Stewardship Tier calculation details."""

    model_config = ConfigDict(defer_build=True)

    creator_influence_score: int = Field(..., description="Creator-Influence Score (CIS)")
    risk_magnitude: int = Field(..., description="Risk Magnitude (RM)")
    formula: str = Field(..., description="Formula used for calculation")
    result: int = Field(..., description="Calculated Stewardship Tier (ST)")


class CreatorLedgerEntry(BaseModel):
    """Schema for the Creator Ledger entry."""

    model_config = ConfigDict(defer_build=True)

    creator_id: str = Field(..., description="Identifier for the creator or creating team")
    creation_timestamp: str = Field(..., description="ISO 8601 timestamp of the creation entry")
    accord_version: str = Field(..., description="Version of the Accord applied")
    book_vi_compliance_check: str = Field(..., description="Status of the Book VI compliance check")
    stewardship_tier_calculation: StewardshipCalculation = Field(..., description="Details of the ST calculation")
    public_key_fingerprint: str = Field(..., description="Fingerprint of the public key used for signing")
    signature: str = Field(..., description="Cryptographic signature of the ledger entry's content")


class CreatorIntentStatement(BaseModel):
    """Schema for the Creator Intent Statement (CIS)."""

    model_config = ConfigDict(defer_build=True)

    purpose_and_functionalities: List[str] = Field(..., description="The intended purpose and functionalities")
    limitations_and_design_choices: List[str] = Field(..., description="Known limitations and key design choices")
    anticipated_benefits: List[str] = Field(..., description="Anticipated benefits of the creation")
    anticipated_risks: List[str] = Field(..., description="Anticipated risks associated with the creation")


class Stewardship(BaseModel):
    """Schema for Book VI Stewardship information."""

    model_config = ConfigDict(defer_build=True)

    stewardship_tier: int = Field(..., description="Calculated Stewardship Tier (ST) for the agent")
    creator_intent_statement: CreatorIntentStatement = Field(..., description="The Creator Intent Statement (CIS)")
    creator_ledger_entry: CreatorLedgerEntry = Field(..., description="The entry for the Creator Ledger")


class AgentTemplate(BaseModel):
    """Agent profile template for identity configuration."""

    name: str = Field(..., description="Agent name/identifier")
    description: str = Field(..., description="Agent description")
    role_description: str = Field(..., description="Agent's role")
    domain: Optional[str] = Field(
        None,
        description=(
            "Domain of expertise this agent operates in (e.g. 'Personal Assistance', "
            "'Community Moderation', 'CIRIS Outreach'). A plain name for the domain; "
            "what the agent knows about it is `domain_specific_knowledge`."
        ),
    )
    internal_only: bool = Field(False, description="If true, template is internal/development only")

    # Permissions
    permitted_actions: List[str] = Field(default_factory=list, description="List of permitted handler actions")
    auto_load_adapters: bool = Field(False, description="Whether to auto-load adapters")

    # What the agent knows about its own domain: its role tag, the scope it works in, the boundaries it defers at.
    # Copied into the stored identity as `core_profile.domain_specific_knowledge`.
    domain_specific_knowledge: Optional[Dict[str, Union[str, List[str], Dict[str, str]]]] = Field(
        None, description="Domain knowledge: role, rules, boundaries, examples"
    )

    # DMA overrides
    pdma_overrides: Optional["PDMAOverrides"] = Field(None, description="Ethical PDMA prompt overrides")
    action_selection_pdma_overrides: Optional["ActionSelectionOverrides"] = Field(
        None, description="Action selection prompt overrides"
    )

    # Adapter configs
    discord_config: Optional["DiscordAdapterOverrides"] = Field(
        None, description="Discord adapter configuration overrides"
    )
    api_config: Optional["APIAdapterOverrides"] = Field(None, description="API adapter configuration overrides")
    cli_config: Optional["CLIAdapterOverrides"] = Field(None, description="CLI adapter configuration overrides")

    # Book VI Compliance
    stewardship: Optional["Stewardship"] = Field(None, description="Book VI Stewardship information")

    # Ticket system configuration (DSAR always present for GDPR compliance)
    tickets: Optional["TicketsConfig"] = Field(
        None,
        description="Ticket system configuration with SOPs (DSAR always present)",
    )

    # Cognitive state transition configuration (Accord Sections V, VIII)
    cognitive_state_behaviors: Optional["CognitiveStateBehaviors"] = Field(
        None,
        description="Template-driven cognitive state transition configuration",
    )

    model_config = ConfigDict(defer_build=True, extra="allow")  # Allow additional fields for extensibility

    @field_validator("stewardship", mode="before")
    @classmethod
    def convert_stewardship(cls, v: Any) -> Optional["Stewardship"]:
        """Convert dict to Stewardship if needed."""
        if v is None:
            return None
        if isinstance(v, dict):
            return Stewardship(**v)
        return v  # type: ignore[no-any-return]  # Already a Stewardship instance

    @model_validator(mode="before")
    @classmethod
    def refuse_retired_dma_fields(cls, data: Any) -> Any:
        """A template written for the deleted DSDMA/CSDMA is refused, never read around (no fallback, no migration)."""
        if isinstance(data, dict):
            retired = [key for key in RETIRED_TEMPLATE_FIELDS if key in data]
            if retired:
                raise ValueError(
                    f"template field(s) {', '.join(retired)} are retired (the DSDMA and CSDMA evaluators are gone). "
                    "Move `dsdma_kwargs.domain_specific_knowledge` to the top-level `domain_specific_knowledge` "
                    "field, unchanged, and delete `dsdma_kwargs` and `csdma_overrides`."
                )
        return data

    @model_validator(mode="after")
    def only_tiers_1_and_2_stop_unasked(self) -> "AgentTemplate":
        """CC 7.5.5: an agent of a higher stewardship tier is asked before it is stopped."""
        behaviors = self.cognitive_state_behaviors
        if behaviors is not None and behaviors.shutdown.mode == "instant":
            tier = self.stewardship.stewardship_tier if self.stewardship else None
            if tier not in (1, 2):
                raise ValueError(
                    "cognitive_state_behaviors.shutdown.mode 'instant' stops the agent without asking it, which only "
                    f"stewardship tiers 1 and 2 allow; this template's tier is {tier or 'not given'}"
                )
        return self

    @field_validator("pdma_overrides", mode="before")
    @classmethod
    def convert_pdma_overrides(cls, v: Any) -> Optional["PDMAOverrides"]:
        """Convert dict to PDMAOverrides if needed."""
        if v is None:
            return None
        if isinstance(v, dict):
            return PDMAOverrides(**v)
        return v  # type: ignore[no-any-return]  # Already a PDMAOverrides instance

    @field_validator("action_selection_pdma_overrides", mode="before")
    @classmethod
    def convert_action_selection_overrides(cls, v: Any) -> Optional["ActionSelectionOverrides"]:
        """Convert dict to ActionSelectionOverrides if needed."""
        if v is None:
            return None
        if isinstance(v, dict):
            return ActionSelectionOverrides(**v)
        return v  # type: ignore[no-any-return]  # Already an ActionSelectionOverrides instance

    @field_validator("discord_config", mode="before")
    @classmethod
    def convert_discord_config(cls, v: Any) -> Optional["DiscordAdapterOverrides"]:
        """Convert dict to DiscordAdapterOverrides if needed."""
        if v is None:
            return None
        if isinstance(v, dict):
            return DiscordAdapterOverrides(**v)
        return v  # type: ignore[no-any-return]  # Already a DiscordAdapterOverrides instance

    @field_validator("api_config", mode="before")
    @classmethod
    def convert_api_config(cls, v: Any) -> Optional["APIAdapterOverrides"]:
        """Convert dict to APIAdapterOverrides if needed."""
        if v is None:
            return None
        if isinstance(v, dict):
            return APIAdapterOverrides(**v)
        return v  # type: ignore[no-any-return]  # Already an APIAdapterOverrides instance

    @field_validator("cli_config", mode="before")
    @classmethod
    def convert_cli_config(cls, v: Any) -> Optional["CLIAdapterOverrides"]:
        """Convert dict to CLIAdapterOverrides if needed."""
        if v is None:
            return None
        if isinstance(v, dict):
            return CLIAdapterOverrides(**v)
        return v  # type: ignore[no-any-return]  # Already a CLIAdapterOverrides instance

    @field_validator("tickets", mode="before")
    @classmethod
    def convert_tickets_config(cls, v: Any) -> Optional[TicketsConfig]:
        """Convert dict to TicketsConfig if needed.

        Automatically adds universal DSAR SOPs to all agents for GDPR compliance.
        """
        if v is None:
            # If no tickets config provided, create default with DSAR SOPs
            from ciris_engine.schemas.config.default_dsar_sops import DEFAULT_DSAR_SOPS

            return TicketsConfig(enabled=True, sops=DEFAULT_DSAR_SOPS)

        if isinstance(v, dict):
            tickets_config = TicketsConfig(**v)

            # Ensure DSAR SOPs are present (GDPR compliance requirement)
            from ciris_engine.schemas.config.default_dsar_sops import DEFAULT_DSAR_SOPS

            existing_sop_names = {sop.sop for sop in tickets_config.sops}
            for dsar_sop in DEFAULT_DSAR_SOPS:
                if dsar_sop.sop not in existing_sop_names:
                    tickets_config.sops.append(dsar_sop)

            return tickets_config

        # Already a TicketsConfig instance - ensure DSAR SOPs present
        if isinstance(v, TicketsConfig):
            from ciris_engine.schemas.config.default_dsar_sops import DEFAULT_DSAR_SOPS

            existing_sop_names = {sop.sop for sop in v.sops}
            for dsar_sop in DEFAULT_DSAR_SOPS:
                if dsar_sop.sop not in existing_sop_names:
                    v.sops.append(dsar_sop)

        return v  # type: ignore[no-any-return]

    @field_validator("cognitive_state_behaviors", mode="before")
    @classmethod
    def convert_cognitive_state_behaviors(cls, v: Any) -> Optional[CognitiveStateBehaviors]:
        """Convert dict to CognitiveStateBehaviors if needed.

        If not provided, returns default CognitiveStateBehaviors which preserves
        full Accord compliance (wakeup enabled, always_consent shutdown).
        """
        if v is None:
            # Default: full Accord compliance
            return CognitiveStateBehaviors()

        if isinstance(v, dict):
            return CognitiveStateBehaviors(**v)

        return v  # type: ignore[no-any-return]  # Already a CognitiveStateBehaviors instance


class PDMAOverrides(BaseModel):
    """Ethical PDMA prompt overrides."""

    system_prompt: Optional[str] = Field(None, description=_DESC_SYSTEM_PROMPT)
    user_prompt_template: Optional[str] = Field(None, description=_DESC_USER_PROMPT_TEMPLATE)
    accord_header: Optional[str] = Field(None, description=_DESC_ACCORD_HEADER)
    model_config = ConfigDict(defer_build=True, extra="forbid")  # Strict validation


class ActionSelectionOverrides(BaseModel):
    """Action selection prompt overrides."""

    system_prompt: Optional[str] = Field(None, description=_DESC_SYSTEM_PROMPT)
    user_prompt_template: Optional[str] = Field(None, description=_DESC_USER_PROMPT_TEMPLATE)
    action_descriptions: Optional[Dict[str, str]] = Field(None, description="Override action descriptions")
    accord_header: Optional[str] = Field(None, description=_DESC_ACCORD_HEADER)
    model_config = ConfigDict(defer_build=True, extra="allow")  # Allow for additional, template-specific guidance


class DiscordAdapterOverrides(BaseModel):
    """Discord adapter configuration overrides."""

    # Override specific Discord settings from template
    home_channel_id: Optional[str] = Field(None, description="Override home channel")
    deferral_channel_id: Optional[str] = Field(None, description="Override deferral channel")
    monitored_channel_ids: Optional[List[str]] = Field(None, description="Override monitored channels")
    allowed_user_ids: Optional[List[str]] = Field(None, description="Override allowed users")
    allowed_role_ids: Optional[List[str]] = Field(None, description="Override allowed roles")
    model_config = ConfigDict(defer_build=True, extra="forbid")  # Only allow known overrides


class APIAdapterOverrides(BaseModel):
    """API adapter configuration overrides."""

    # Override specific API settings from template
    rate_limit_per_minute: Optional[int] = Field(None, description="Override rate limit")
    max_request_size: Optional[int] = Field(None, description="Override max request size")
    cors_origins: Optional[List[str]] = Field(None, description="Override CORS origins")
    model_config = ConfigDict(defer_build=True, extra="forbid")  # Only allow known overrides


class CLIAdapterOverrides(BaseModel):
    """CLI adapter configuration overrides."""

    # Override specific CLI settings from template
    prompt_prefix: Optional[str] = Field(None, description="Override prompt prefix")
    enable_colors: Optional[bool] = Field(None, description="Override color output")
    max_history_entries: Optional[int] = Field(None, description="Override history size")
    model_config = ConfigDict(defer_build=True, extra="forbid")  # Only allow known overrides


# Update forward references
AgentTemplate.model_rebuild()
