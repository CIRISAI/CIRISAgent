"""A structured tool rule a Wise Authority-approved identity amendment can carry.

Eric, 2026-12-03 (relayed): "Yep, do it, it is just using the existing envelope". The rule narrows the
deployment-resolved task envelope: a task is issued without the tools the amendments in force remove for its
requester, and the reasoning stages are only offered the tools the envelope grants. The rule supports the
model's reasoning first; the dispatch gate is only the backstop.

Only the rule a Wise Authority sends when it approves the amendment counts, and only when the approval's signed
digest commits to it (``deferral_rows.amendment_commitment``). The rule can only take tools away (attenuation):
nothing here widens a grant, and nothing gates on a model-filled argument.

- ``effect="withdraw"``: the tool is removed for every requester; ``who`` must be ``"everyone"``.
- ``effect="restrict"``: the tool is removed unless the requester matches ``who``.

``who`` is ``"everyone"``, ``"role:<UserRole value>"`` (the requester's verified role) or ``"id:<wa_id>"`` (the
requester's verified user id).
"""

from typing import Dict, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ciris_engine.schemas.api.auth import UserRole

#: ``who`` for every requester.
WHO_EVERYONE = "everyone"
#: ``who`` prefix naming a verified role (a ``UserRole`` value).
WHO_ROLE_PREFIX = "role:"
#: ``who`` prefix naming a verified user id.
WHO_ID_PREFIX = "id:"

ToolRuleEffect = Literal["withdraw", "restrict"]


class ToolRule(BaseModel):
    """Who may cause a tool after a signed amendment: ``{who, tool, effect}``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    who: str = Field(
        ...,
        description=(
            "Whom a 'restrict' leaves the tool to: 'everyone', 'role:<UserRole value>' (verified role) or "
            "'id:<wa_id>' (verified user id). A 'withdraw' must name 'everyone'."
        ),
    )
    tool: str = Field(..., min_length=1, max_length=256, description="The tool name, exactly as registered")
    effect: ToolRuleEffect = Field(
        ..., description="'withdraw': removed for every requester; 'restrict': removed unless the requester is 'who'"
    )

    @field_validator("tool")
    @classmethod
    def _tool_is_a_name(cls, value: str) -> str:
        if value != value.strip() or any(ch.isspace() for ch in value):
            raise ValueError("tool must be a tool name: no whitespace")
        return value

    @field_validator("who")
    @classmethod
    def _who_has_a_known_shape(cls, value: str) -> str:
        if value == WHO_EVERYONE:
            return value
        if value.startswith(WHO_ROLE_PREFIX):
            role = value[len(WHO_ROLE_PREFIX) :]
            if role not in {r.value for r in UserRole}:
                raise ValueError(f"who 'role:<role>' must name a UserRole value, not {role!r}")
            return value
        if value.startswith(WHO_ID_PREFIX):
            principal = value[len(WHO_ID_PREFIX) :]
            if not principal or principal != principal.strip() or any(ch.isspace() for ch in principal):
                raise ValueError("who 'id:<wa_id>' must name a non-empty id with no whitespace")
            return value
        raise ValueError("who must be 'everyone', 'role:<UserRole value>' or 'id:<wa_id>'")

    @model_validator(mode="after")
    def _withdraw_is_for_everyone(self) -> "ToolRule":
        """A withdrawal removes the tool for every requester, so it must say so: who='everyone'.

        A withdraw naming a role or an id would read as narrower than it acts.
        """
        if self.effect == "withdraw" and self.who != WHO_EVERYONE:
            raise ValueError("effect 'withdraw' removes the tool for everyone: who must be 'everyone'")
        return self

    def canonical(self) -> Dict[str, str]:
        """The rule as the signed digest commits to it (sorted keys at serialization)."""
        return {"effect": self.effect, "tool": self.tool, "who": self.who}

    def matches(self, user_id: Optional[str], role: Optional[UserRole]) -> bool:
        """True when a requester with this verified id and role is ``who``."""
        if self.who == WHO_EVERYONE:
            return True
        if self.who.startswith(WHO_ROLE_PREFIX):
            return role is not None and role.value == self.who[len(WHO_ROLE_PREFIX) :]
        return user_id is not None and user_id == self.who[len(WHO_ID_PREFIX) :]

    def removes_for(self, user_id: Optional[str], role: Optional[UserRole]) -> bool:
        """True when this rule takes ``tool`` away from that requester."""
        if self.effect == "withdraw":
            return True
        return not self.matches(user_id, role)


#: Key, inside an amendment node's ``wa_amendment`` provenance, of the tool rule its approval signed with the text.
TOOL_RULE_PROVENANCE_KEY = "tool_rule"


__all__ = ["TOOL_RULE_PROVENANCE_KEY", "ToolRule", "ToolRuleEffect", "WHO_EVERYONE", "WHO_ID_PREFIX", "WHO_ROLE_PREFIX"]
