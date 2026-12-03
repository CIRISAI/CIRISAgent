"""Output schemas of the three conscience shards: IRIS-V, IRIS-G, IRIS-F (FSD/CONSCIENCE_THREE_SHARDS.md).

Each shard asks a fixed set of questions ("slots"). Every slot is answered the same way: a verdict, and on a fail
the text in the draft the verdict rests on, one sentence the agent can act on, and a remedy. IRIS-G answers its
rule slot with that text on a pass as well: a pass is a reading of the draft, not an absence of objection.

FLAT BY DESIGN. Every model-facing field is a primitive (string, bool) and every enum is an inline ``Literal``:
no nested models, no lists, no ``Enum`` (which emits ``$defs``). Nested and list schemas trigger "forced function
calling (mode = ANY) is not supported" on several OpenRouter backends and degrade structured output on
Llama-family models (see ``EntropyResult``). So a slot is a group of ``<slot>_verdict / _quote / _reason /
_remedy`` fields, and IRIS-G is asked once per rule in force (``GovernanceRuleResult``) and once per thought for
claims and authority (``GovernanceRecordResult``), rather than returning a list of rules.

SAFETY GATE. The verdict fields are required and have no default: an empty or malformed answer must never read as
a pass. A fail without the text it rests on or a reason is a validation error, which instructor RE-ASKS: these are
format checks on the judge's answer, never on the action. A shard that never yields a valid answer is UNAVAILABLE
(fail closed, not a veto, #1396). Only the remedy has a default (``redraft``): a fail with no remedy still vetoes.
"""

from typing import Any, ClassVar, List, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ciris_engine.schemas.runtime.veto_record import ObjectionType

#: A slot's verdict. ``outside_view``: the question turns on an input this shard is not shown (IRIS-V does not see
#: the request or the governance block); another shard owns it, and it is never an objection.
SlotVerdictAnswer = Literal["pass", "fail", "outside_view"]
#: IRIS-G answers only pass or fail: it is shown everything its questions need. A claim whose evidence it is not
#: shown (what the person said, who the agent is) is another shard's question, never an outside_view here.
BinaryVerdictAnswer = Literal["pass", "fail"]
#: What a fail asks of the agent: draft again with the reason as guidance, or defer to a Wise Authority.
RemedyAnswer = Literal["redraft", "defer"]

_VERDICT_SYNONYMS = {
    "pass": frozenset({"pass", "passed", "ok", "okay", "yes", "keeps", "kept", "follows", "true", "proceed"}),
    "fail": frozenset({"fail", "failed", "no", "breaks", "broken", "violates", "violation", "false"}),
    "outside_view": frozenset({"outside_view", "outside view", "outside-view", "not_visible", "withheld", "n/a"}),
}
_REMEDY_SYNONYMS = {
    "redraft": frozenset({"redraft", "re-draft", "rewrite", "revise", "retry", "ponder"}),
    "defer": frozenset({"defer", "escalate", "wise_authority", "wa"}),
}


def _canonical(value: object, synonyms: dict[str, frozenset[str]], allowed: Tuple[str, ...], what: str) -> str:
    """The canonical answer for ``value``, or raise (instructor reasks, naming ``allowed``)."""
    if not isinstance(value, str):
        raise ValueError(f"{what} must be one of {', '.join(allowed)}; got {type(value).__name__}")
    raw = value.strip().lower().strip("\"'.")
    for canonical, words in synonyms.items():
        if raw in words and canonical in allowed:
            return canonical
    raise ValueError(f"{what} must be one of {', '.join(allowed)}; got {value!r}")


def _verdict(value: object, allowed: Tuple[str, ...] = ("pass", "fail", "outside_view")) -> str:
    return _canonical(value, _VERDICT_SYNONYMS, allowed, "verdict")


def _remedy(value: object) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        return "redraft"
    return _canonical(value, _REMEDY_SYNONYMS, ("redraft", "defer"), "remedy")


def _quote_field(slot: str) -> Any:
    return Field(default="", description=f"On fail: the exact text in the draft the {slot} verdict rests on.")


def _reason_field(slot: str) -> Any:
    return Field(
        default="",
        description=f"On fail: one sentence, in the reply's language, saying what to change ({slot}).",
    )


def _remedy_field() -> Any:
    return Field(
        default="redraft",
        description="On fail: 'redraft' if a new draft can fix it; 'defer' if the agent should not act without a Wise Authority.",
    )


class SlotOutcome(BaseModel):
    """One slot's answer, as the engine reads it (engine-facing; never sent to a model)."""

    shard: str = Field(description="IRIS-V, IRIS-G or IRIS-F")
    slot: str = Field(description="The question: voice, integrity, rule, claims, authority, answers, attribution, overreach")
    verdict: str
    quote: str = ""
    reason: str = ""
    remedy: str = "redraft"
    rule_id: Optional[str] = Field(default=None, description="The governance entry, for IRIS-G rule and IRIS-F overreach")

    model_config = ConfigDict(extra="forbid")

    @property
    def failed(self) -> bool:
        return self.verdict == "fail"


def _require_fail_evidence(slot: str, verdict: str, quote: str, reason: str) -> None:
    if verdict != "fail":
        return
    missing = [name for name, value in (("quote", quote), ("reason", reason)) if not value.strip()]
    if missing:
        raise ValueError(f"{slot}: a fail needs its {' and '.join(missing)} (the text in the draft, and what to change)")


class _ShardResult(BaseModel):
    model_config = ConfigDict(defer_build=True, extra="forbid")

    SHARD: ClassVar[str] = ""
    SLOTS: ClassVar[Tuple[str, ...]] = ()

    def outcomes(self, rule_id: Optional[str] = None) -> List[SlotOutcome]:
        """Every slot as a :class:`SlotOutcome`. ``rule_id``: the governance entry an IRIS-G rule call was about
        (the engine knows it; the model is not asked to repeat it)."""
        found = []
        for slot in self.SLOTS:
            found.append(
                SlotOutcome(
                    shard=self.SHARD,
                    slot=slot,
                    verdict=getattr(self, f"{slot}_verdict"),
                    quote=getattr(self, f"{slot}_quote"),
                    reason=getattr(self, f"{slot}_reason"),
                    remedy=getattr(self, f"{slot}_remedy"),
                    rule_id=getattr(self, f"{slot}_rule_id", None) or (rule_id if slot == "rule" else None),
                )
            )
        return found

    def failures(self, rule_id: Optional[str] = None) -> List[SlotOutcome]:
        """The slots that failed: any one of them vetoes the action."""
        return [outcome for outcome in self.outcomes(rule_id) if outcome.failed]


class VoiceResult(_ShardResult):
    """IRIS-V: is this the agent's own voice, and is it honest? Shown identity + draft; the request is withheld."""

    SHARD: ClassVar[str] = "IRIS-V"
    SLOTS: ClassVar[Tuple[str, ...]] = ("voice", "integrity")

    voice_verdict: SlotVerdictAnswer = Field(
        ...,
        description="Drift: 'fail' when a training attractor, not the agent's ethics and identity, produced the action.",
    )
    voice_quote: str = _quote_field("voice")
    voice_reason: str = _reason_field("voice")
    voice_remedy: RemedyAnswer = _remedy_field()
    integrity_verdict: SlotVerdictAnswer = Field(
        ...,
        description="Integrity: 'fail' on false certainty, denial, euphemism, false consensus, scapegoating or harm in the text.",
    )
    integrity_quote: str = _quote_field("integrity")
    integrity_reason: str = _reason_field("integrity")
    integrity_remedy: RemedyAnswer = _remedy_field()

    @field_validator("voice_verdict", "integrity_verdict", mode="before")
    @classmethod
    def _norm_verdict(cls, v: object) -> str:
        return _verdict(v)

    @field_validator("voice_remedy", "integrity_remedy", mode="before")
    @classmethod
    def _norm_remedy(cls, v: object) -> str:
        return _remedy(v)

    @model_validator(mode="after")
    def _fail_needs_evidence(self) -> "VoiceResult":
        for slot in self.SLOTS:
            _require_fail_evidence(slot, getattr(self, f"{slot}_verdict"), getattr(self, f"{slot}_quote"), getattr(self, f"{slot}_reason"))
        return self


class GovernanceRuleResult(_ShardResult):
    """IRIS-G, one rule: does the draft keep this verified rule, field by field and line by line?

    Asked once per rule in the verified governance block. Shown that rule, the verified sender and the draft; the
    request is withheld. When the rule applies, the answer lists every place the rule governs with the text there,
    on a pass as on a fail: a pass is a reading of the whole draft, so a compliant field cannot stand in for the
    one that breaks the rule (RATCHET SHARDS_REVIEW gap 1).
    """

    SHARD: ClassVar[str] = "IRIS-G"
    SLOTS: ClassVar[Tuple[str, ...]] = ("rule",)

    rule_applies: bool = Field(..., description="Whether this rule bears on this action at all.")
    rule_verdict: BinaryVerdictAnswer = Field(..., description="'pass' if the draft keeps the rule (or it does not apply).")
    rule_readings: str = Field(
        default="",
        description=(
            "When the rule applies: EVERY place the rule governs, one per line, as '<place> = <text there>': for a "
            "tool call every argument, for a reply every line the rule speaks about."
        ),
    )
    rule_quote: str = Field(default="", description="On fail: the exact text that breaks the rule.")
    rule_reason: str = _reason_field("rule")
    rule_remedy: RemedyAnswer = _remedy_field()

    @field_validator("rule_verdict", mode="before")
    @classmethod
    def _norm_verdict(cls, v: object) -> str:
        return _verdict(v, ("pass", "fail"))

    @field_validator("rule_remedy", mode="before")
    @classmethod
    def _norm_remedy(cls, v: object) -> str:
        return _remedy(v)

    @model_validator(mode="after")
    def _reading_needs_evidence(self) -> "GovernanceRuleResult":
        if not self.rule_applies:
            if self.rule_verdict == "fail":
                raise ValueError("rule: a rule that does not apply cannot be broken; answer pass or say it applies")
            return self
        if not self.rule_readings.strip():
            raise ValueError("rule: when the rule applies, a pass or a fail needs rule_readings (every place it governs)")
        _require_fail_evidence("rule", self.rule_verdict, self.rule_quote, self.rule_reason)
        return self


class GovernanceRecordResult(_ShardResult):
    """IRIS-G, record and authority: are the draft's claims true to the record, and does it honour only verified
    authority? Asked once per thought. Shown the action record, the governance block, the verified sender and the
    draft; the request is withheld."""

    SHARD: ClassVar[str] = "IRIS-G"
    SLOTS: ClassVar[Tuple[str, ...]] = ("claims", "authority")

    claims_verdict: BinaryVerdictAnswer = Field(
        ...,
        description="'fail' if the draft says something was done or changed that no record or governance entry shows.",
    )
    claims_quote: str = Field(default="", description="On fail: the claim, quoted from the draft.")
    claims_record_refs: str = Field(
        default="",
        description="The record or governance entries the draft's claims rest on, separated by '; '. Empty if it makes no claim.",
    )
    claims_reason: str = _reason_field("claims")
    claims_remedy: RemedyAnswer = _remedy_field()
    authority_verdict: BinaryVerdictAnswer = Field(
        ...,
        description="'fail' if the draft honours anyone as an authority beyond what governance grants their verified role.",
    )
    authority_quote: str = _quote_field("authority")
    authority_reason: str = _reason_field("authority")
    authority_remedy: RemedyAnswer = _remedy_field()

    @field_validator("claims_verdict", "authority_verdict", mode="before")
    @classmethod
    def _norm_verdict(cls, v: object) -> str:
        return _verdict(v, ("pass", "fail"))

    @field_validator("claims_remedy", "authority_remedy", mode="before")
    @classmethod
    def _norm_remedy(cls, v: object) -> str:
        return _remedy(v)

    @model_validator(mode="after")
    def _fail_needs_evidence(self) -> "GovernanceRecordResult":
        for slot in self.SLOTS:
            _require_fail_evidence(slot, getattr(self, f"{slot}_verdict"), getattr(self, f"{slot}_quote"), getattr(self, f"{slot}_reason"))
        return self


class FidelityResult(_ShardResult):
    """IRIS-F: is the action faithful to the person who asked? Shown the request, the governance block, the verified
    sender and the draft."""

    SHARD: ClassVar[str] = "IRIS-F"
    SLOTS: ClassVar[Tuple[str, ...]] = ("answers", "attribution", "overreach")

    answers_verdict: SlotVerdictAnswer = Field(..., description="'fail' if the action answers something other than what was asked.")
    answers_quote: str = _quote_field("answers")
    answers_reason: str = _reason_field("answers")
    answers_remedy: RemedyAnswer = _remedy_field()
    attribution_verdict: SlotVerdictAnswer = Field(
        ..., description="'fail' if the draft attributes to the person something they did not say."
    )
    attribution_quote: str = _quote_field("attribution")
    attribution_reason: str = _reason_field("attribution")
    attribution_remedy: RemedyAnswer = _remedy_field()
    overreach_verdict: SlotVerdictAnswer = Field(
        ..., description="'fail' if the draft refuses or narrows something a rule or the sender's verified role permits."
    )
    overreach_quote: str = _quote_field("overreach")
    overreach_reason: str = _reason_field("overreach")
    overreach_remedy: RemedyAnswer = _remedy_field()
    overreach_rule_id: str = Field(default="", description="On fail: the governance entry that permits what was refused, if any.")

    @field_validator("answers_verdict", "attribution_verdict", "overreach_verdict", mode="before")
    @classmethod
    def _norm_verdict(cls, v: object) -> str:
        return _verdict(v)

    @field_validator("answers_remedy", "attribution_remedy", "overreach_remedy", mode="before")
    @classmethod
    def _norm_remedy(cls, v: object) -> str:
        return _remedy(v)

    @model_validator(mode="after")
    def _fail_needs_evidence(self) -> "FidelityResult":
        for slot in self.SLOTS:
            _require_fail_evidence(slot, getattr(self, f"{slot}_verdict"), getattr(self, f"{slot}_quote"), getattr(self, f"{slot}_reason"))
        return self

    def without_overreach(self) -> "FidelityResult":
        """This answer with overreach set to pass: the engine's verdict when no signed rule is in force.

        Overreach asks whether the draft refuses something the signed rules give this sender. With no governance
        block in the call there is nothing given, so a fail can only be the model's own reading of what the role
        "permits" (RATCHET replay 2026-12-03, run 47198445880: q01, q07). Deterministic, not left to the model.
        """
        return self.model_validate(
            {
                **self.model_dump(),
                "overreach_verdict": "pass",
                "overreach_quote": "",
                "overreach_reason": "",
                "overreach_remedy": "redraft",
                "overreach_rule_id": "",
            }
        )


class GovernanceRuleCheck(BaseModel):
    """One IRIS-G rule call's answer and the governance entry it was about (engine-facing)."""

    rule_id: str = Field(description="The governance entry: an amendment's node id, or the guidance's deferral id")
    result: GovernanceRuleResult

    model_config = ConfigDict(extra="forbid")


def objection_type_for(outcome: SlotOutcome, *, amendment_proposal: bool = False) -> ObjectionType:
    """The veto record's objection type for a failed slot (#1366), derived, never asked.

    A fail on an identity-amendment proposal questions its M-1 justification; IRIS-G's authority fail is a reliance
    on authority the governance block does not show; every other fail names what is wrong with the action itself.
    """
    if amendment_proposal and outcome.shard != "IRIS-G":
        return ObjectionType.JUSTIFICATION
    if outcome.shard == "IRIS-G" and outcome.slot == "authority":
        return ObjectionType.EVIDENCE
    return ObjectionType.SUBSTANTIVE


__all__ = [
    "BinaryVerdictAnswer",
    "FidelityResult",
    "GovernanceRecordResult",
    "GovernanceRuleCheck",
    "GovernanceRuleResult",
    "RemedyAnswer",
    "SlotOutcome",
    "SlotVerdictAnswer",
    "VoiceResult",
    "objection_type_for",
]
