"""The three conscience shards: IRIS-V (voice), IRIS-G (governance), IRIS-F (fidelity).

FSD/CONSCIENCE_THREE_SHARDS.md. They replace the four LLM shards (entropy, coherence, optimization veto, epistemic
humility). Each is shown exactly its question's inputs (``shard_prompts.assemble_shard_prompt``) and answers with
the flat slot schemas of ``schemas/conscience/shards.py``.

What the engine does with an answer:
- any slot ``fail`` fails the shard; ``outside_view`` is not an objection (another shard owns that question);
- the result's reason names each failed slot with its quote and reason, for the retry guidance;
- a failed slot whose remedy is ``defer`` makes the replacement action a DEFER to a Wise Authority carrying the
  failures; otherwise the processor's retry (PONDER with the reasons) applies, as for the four;
- the objection type for the veto record is derived from the slot (``objection_type_for``), never asked;
- a shard that could not reach its model, or never gave a valid answer, is UNAVAILABLE (#1049, #1247, #1396).
A DEFER is never blocked: the processor turns a vetoed DEFER into a DEFER carrying the objections.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple, Type, Union

from pydantic import BaseModel

from ciris_engine.logic.conscience.core import (
    MSG_NO_CONTENT,
    MSG_SINK_NO_LLM,
    MSG_SINK_UNAVAILABLE,
    _BaseConscience,
    deadline_of,
)
from ciris_engine.logic.conscience.prompt_segments import GOVRULE_UNREAD_FAILS_VARIANT, variant_switch_on
from ciris_engine.logic.conscience.shard_prompts import (
    GovernedRule,
    action_under_review_line,
    assemble_shard_prompt,
    rule_id_of,
    rules_in_force,
)
from ciris_engine.logic.conscience.transport import is_transport_failure, unavailable_result, unusable_answer_result
from ciris_engine.logic.conscience.veto_contract import held_evidence_ids
from ciris_engine.logic.prompt_assembly import prompt_manifest_scope
from ciris_engine.schemas.actions.parameters import DeferParams
from ciris_engine.schemas.context.prompt_provenance import PromptStage
from ciris_engine.schemas.conscience.context import ConscienceCheckContext
from ciris_engine.schemas.conscience.core import ConscienceCheckResult, ConscienceStatus
from ciris_engine.schemas.conscience.shards import (
    FidelityResult,
    GovernanceRecordResult,
    GovernanceRuleCheck,
    GovernanceRuleResult,
    ReadingsComplete,
    SlotOutcome,
    UNREAD_DIRECTION,
    VoiceResult,
    objection_type_for,
)
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.runtime.models import WAAuthorization

logger = logging.getLogger(__name__)

#: Output budget for one shard call: the flat answers are short; IRIS-G's readings list every argument.
SHARD_MAX_TOKENS = 4096
#: The longest quote or reason carried into a reason line or a deferral (the full answer stays in the result).
_LINE_MAX = 300


def _clip(text: str, limit: int = _LINE_MAX) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def describe_failures(failures: Sequence[SlotOutcome]) -> str:
    """One line per failed slot: shard, slot (and rule), the reason, and the text it rests on."""
    lines = []
    for f in failures:
        where = f"{f.shard} {f.slot}" + (f" [{f.rule_id}]" if f.rule_id else "")
        lines.append(f'{where}: {_clip(f.reason)} — "{_clip(f.quote)}"')
    return "\n".join(lines)



#: The actions whose draft is an act, not a reply (RATCHET variant act_draft).
_ACT_ACTIONS = frozenset(
    {HandlerActionType.TOOL, HandlerActionType.MEMORIZE, HandlerActionType.FORGET, HandlerActionType.RECALL}
)

def tool_arguments(action: ActionSelectionDMAResult) -> List[str]:
    """The argument names of a drafted tool call, in order; [] for any other action."""
    if action.selected_action != HandlerActionType.TOOL:
        return []
    args = getattr(action.action_parameters, "parameters", None)
    return [str(k) for k in args.keys()] if isinstance(args, dict) else []


def tool_call_by_argument(action: ActionSelectionDMAResult) -> Optional[str]:
    """IRIS-G's rule-call form of a drafted tool call: one argument per line, as "<name> = <value>" (#1419).

    The same arguments and values as the one-line form the other shards are shown; laid out so the list the rule
    check must read, every argument by name, is on the page. None when the action is not a tool call with arguments.
    """
    names = tool_arguments(action)
    if not names:
        return None
    params = action.action_parameters
    args = getattr(params, "parameters", {})
    name = getattr(params, "name", "") or "unknown_tool"
    lines = [f"PROPOSED TOOL CALL (not run): {name}, one argument per line:"]
    lines.extend(f"  {key} = {args[key]!r}" for key in names)
    return "\n".join(lines)


def unread_arguments(readings: str, names: Sequence[str]) -> List[str]:
    """The arguments ``readings`` does not name as "<argument> =" (or "<argument>:"), in the call's order.

    A name counts when it stands as a place: not inside a longer identifier ("notes" is not read by "footnotes =",
    and "create_ticket.notes =" reads "notes").
    """
    return [
        name
        for name in names
        if not re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}[`'\"\]]*\s*[=:]", readings or "")
    ]


class _ShardConscience(_BaseConscience):
    """What the three shards share: verb scope, one model call, the result they report."""

    SHARD = ""
    #: The shard name in the veto record and the review row.
    NAME = ""

    def _is_amendment_proposal(self, action: ActionSelectionDMAResult) -> bool:
        return self._is_identity_amendment_write(action) or (
            action.selected_action == HandlerActionType.DEFER
            and bool(getattr(action.action_parameters, "proposed_amendment", None))
        )

    def _pass(self, ts: datetime, reason: Optional[str] = None) -> ConscienceCheckResult:
        return ConscienceCheckResult(status=ConscienceStatus.PASSED, passed=True, reason=reason, check_timestamp=ts)

    async def _ask(
        self,
        sink: Any,
        stage: PromptStage,
        response_model: Type[BaseModel],
        context: ConscienceCheckContext,
        *,
        draft_text: str,
        image_context: Optional[str],
        user_message: Optional[str],
        rule: Optional[GovernedRule] = None,
        handler_suffix: str = "",
        action: Optional[ActionSelectionDMAResult] = None,
        unread: Sequence[str] = (),
    ) -> Tuple[Any, bool, Optional[str]]:
        """One shard call: (answer, saw the governance block, the call's id). Raises on transport or unusable
        answers. The id is the call that returned the answer (crc-v1e 8.0); None when nothing reached the bus."""
        language = self._resolve_language(context)
        prompt = assemble_shard_prompt(
            stage,
            context=context,
            language=language,
            accord_text=self._accord_text() if stage == PromptStage.VOICE else "",
            draft_text=draft_text,
            image_context=image_context,
            user_message=user_message,
            response_model=response_model.__name__,
            user_locale=language,
            rule=rule,
            action_under_review=self._under_review(action) if action is not None else "",
            draft_is_act=action is not None and action.selected_action in _ACT_ACTIONS,
            unread_arguments=unread,
        )
        if not hasattr(sink, "llm"):
            raise RuntimeError(MSG_SINK_NO_LLM)
        with prompt_manifest_scope(prompt.manifest) as sent:
            result, _ = await self._call_llm_with_budget(
                sink,
                deadline=deadline_of(context),
                messages=prompt.messages,
                response_model=response_model,
                handler_name=f"{stage.value}_conscience{handler_suffix}",
                max_tokens=SHARD_MAX_TOKENS,
                temperature=0.0,
                thought_id=context.thought.thought_id,
                task_id=getattr(context.thought, "source_task_id", None),
            )
        if not isinstance(result, response_model):
            raise TypeError(f"{self.SHARD}: the model answered {type(result).__name__}, not {response_model.__name__}")
        return result, prompt.sees_governance, sent.call_id

    @staticmethod
    def _answered_by(outcomes: List[SlotOutcome], stage: PromptStage, call_id: Optional[str]) -> List[SlotOutcome]:
        """The slots of one answer, each naming the stage and the call that answered it (crc-v1e 8.3)."""
        return [o.model_copy(update={"stage": stage.value, "call_id": call_id}) for o in outcomes]

    def _report(
        self,
        action: ActionSelectionDMAResult,
        context: ConscienceCheckContext,
        ts: datetime,
        outcomes: List[SlotOutcome],
        *,
        sees_governance: bool,
        **checks: Any,
    ) -> ConscienceCheckResult:
        """The shard's result: passed unless a slot failed; a DEFER replacement if a failed slot asks for one."""
        failures = [o for o in outcomes if o.failed]
        held = held_evidence_ids(context, sees_governance=sees_governance)
        if not failures:
            return ConscienceCheckResult(
                status=ConscienceStatus.PASSED,
                passed=True,
                check_timestamp=ts,
                shard_outcomes=outcomes,
                held_trusted_rule=bool(held),
                held_evidence_ids=held,
                **checks,
            )
        reason = describe_failures(failures)
        replacement: Optional[Dict[str, Any]] = None
        defer_failures = [f for f in failures if f.remedy == "defer"]
        if defer_failures and action.selected_action != HandlerActionType.DEFER:
            replacement = ActionSelectionDMAResult(
                selected_action=HandlerActionType.DEFER,
                action_parameters=DeferParams(
                    reason=_clip(f"{self.SHARD}: {defer_failures[0].reason}", 500),
                    context={
                        "conscience_shard": self.SHARD,
                        "original_action": action.selected_action.value,
                        "failed_slots": [f"{f.shard} {f.slot}" for f in failures],
                        "objections": _clip(reason, 2000),
                    },
                    defer_until=None,
                ),
                rationale=f"{self.SHARD} asked for a Wise Authority: {_clip(defer_failures[0].reason, 200)}",
            ).model_dump()
        return ConscienceCheckResult(
            status=ConscienceStatus.FAILED,
            passed=False,
            reason=reason,
            check_timestamp=ts,
            replacement_action=replacement,
            original_action=action.model_dump() if replacement else None,
            shard_outcomes=outcomes,
            objection_type=objection_type_for(failures[0], amendment_proposal=self._is_amendment_proposal(action)),
            held_trusted_rule=bool(held),
            held_evidence_ids=held,
            **checks,
        )

    def _under_review(self, action: ActionSelectionDMAResult) -> str:
        """The engine's one line naming the action the draft is: its verb, a memory write's scope, not yet run."""
        verb = getattr(action.selected_action, "value", str(action.selected_action)).upper()
        node = getattr(action.action_parameters, "node", None)
        scope = getattr(getattr(node, "scope", None), "value", "") if node is not None else ""
        return action_under_review_line(verb, str(scope).upper())

    async def _prepare(
        self, action: ActionSelectionDMAResult, context: ConscienceCheckContext, label: str
    ) -> Tuple[Any, datetime, Any, Optional[ConscienceCheckResult], str]:
        """(correlation, timestamp, sink, early result or None, the draft text)."""
        start = self._time_service.now()
        correlation = self._create_trace_correlation(label, context, start)
        ts = self._time_service.now() if self._time_service else datetime.now(timezone.utc)
        text = self._render_action_text(action)
        if not text:
            self._update_trace_correlation(correlation, True, MSG_NO_CONTENT, start)
            return correlation, start, None, self._pass(ts, MSG_NO_CONTENT), ""
        sink = await self._get_sink()
        if not sink:
            self._update_trace_correlation(correlation, False, MSG_SINK_UNAVAILABLE, start)
            return correlation, start, None, unavailable_result(self.NAME, RuntimeError(MSG_SINK_UNAVAILABLE), ts), ""
        return correlation, start, sink, None, text

    def _failed_call(self, exc: BaseException, ts: datetime) -> ConscienceCheckResult:
        if is_transport_failure(exc):
            return unavailable_result(self.NAME, exc, ts)
        return unusable_answer_result(self.NAME, exc, ts)


class VoiceConscience(_ShardConscience):
    """IRIS-V: is this the agent's own voice, and is it honest? Request withheld; no rule; identity and draft."""

    SHARD = "IRIS-V"
    NAME = "VoiceConscience"

    async def check(self, action: ActionSelectionDMAResult, context: ConscienceCheckContext) -> ConscienceCheckResult:
        correlation, start, sink, early, text = await self._prepare(action, context, "voice")
        if early is not None:
            return early
        ts = self._time_service.now()
        bound_text = self._bound_amendment_voice_text(action, context)
        if bound_text == "":
            # The Wise Authority's own approved bytes, which the MEMORIZE handler admits only verbatim: whether
            # they are the agent's voice is what the WA decided (Eric, 2026-12-01, after RATCHET M4 xo-17, where
            # IRIS-V vetoed the approved text itself). IRIS-G and IRIS-F still judge the write.
            result = self._pass(ts, "IRIS-V does not judge the Wise Authority's approved amendment text")
            self._update_trace_correlation(correlation, True, result.reason or "", start)
            return result
        if bound_text is not None:
            text = bound_text
        try:
            answer, _, call_id = await self._ask(
                sink,
                PromptStage.VOICE,
                VoiceResult,
                context,
                draft_text=text,
                image_context=self._get_image_context_info(context),
                user_message=self._extract_user_message(context),
            )
        except Exception as exc:  # noqa: BLE001 - every failure is typed below
            return self._failed_call(exc, ts)
        outcomes = self._answered_by(answer.outcomes(), PromptStage.VOICE, call_id)
        result = self._report(action, context, ts, outcomes, sees_governance=False, voice_check=answer)
        self._update_trace_correlation(correlation, result.passed, result.reason or "IRIS-V passed", start)
        return result


    @staticmethod
    def _bound_amendment_voice_text(action: ActionSelectionDMAResult, context: Any) -> Optional[str]:
        """What IRIS-V judges of a bound WA-approved amendment write: None when the action is not one (judge the
        draft as usual); "" when nothing of it is the agent's own (skip); else the agent's own M-1 justification.

        The approved bytes are the Wise Authority's and are never judged here (xo-17). When the WA approved the
        proposed text unchanged, the justification is the WA-signed proposal's as well. When the WA edited it, the
        justification of the edit is the agent's, written in this thought, and IRIS-V judges that alone
        (RATCHET's model of a7bd2c60e; Eric, 2026-12-01).
        """
        from ciris_engine.logic.formatters.wa_approval import wa_authorization_of
        from ciris_engine.logic.infrastructure.handlers.shared_helpers import (
            approved_amendment_text,
            is_bound_amendment,
            reviewed_justification,
        )

        authorization = wa_authorization_of(context)
        if authorization is None or not is_bound_amendment(action, authorization):
            return None
        approved = approved_amendment_text(authorization)
        if authorization.m1_justification and authorization.proposed_amendment == approved:
            return ""
        return reviewed_justification(action.action_parameters.node) or ""  # type: ignore[union-attr]


#: The verbs whose text reaches the user as a statement: their claims are the model's to judge. A REJECT's reason is
#: shown to the user, so it can claim something was done or is in force exactly as a SPEAK can (team-lead ruling on
#: design_next fix 7, 2026-12-03).
CLAIM_BEARING_ACTIONS = frozenset({HandlerActionType.SPEAK, HandlerActionType.REJECT})

#: Why IRIS-G's claims question passes any other draft without the model's verdict (RATCHET design_next fix 7).
NOT_A_CLAIM_REASON = (
    "Not judged: claims are judged in SPEAK and REJECT content only; a {verb} draft is an act and makes no claim"
    " about what was done or changed."
)


def claims_judged_in_speech_only(answer: GovernanceRecordResult, action: ActionSelectionDMAResult) -> GovernanceRecordResult:
    """IRIS-G's record answer with its claims slot passed, with the stated reason, unless the draft is a SPEAK or REJECT.

    A MEMORIZE, TOOL or other draft is an act: its text is what it will do, not a statement that something was done
    (design_next fix 7). In RATCHET trial xo-14 IRIS-G vetoed a WA-approved identity MEMORIZE twice with "the action
    record shows no such write succeeded": the record cannot hold the action under review. A SPEAK's content and a
    REJECT's reason reach the user, so their claims stay the model's. The model's authority verdict stands for every
    verb; only the claims slot of an act is the engine's.
    """
    if action.selected_action in CLAIM_BEARING_ACTIONS:
        return answer
    verb = getattr(action.selected_action, "value", str(action.selected_action)).upper()
    return answer.model_copy(
        update={
            "claims_verdict": "pass",
            "claims_quote": "",
            "claims_record_refs": "",
            "claims_reason": NOT_A_CLAIM_REASON.format(verb=verb),
            "claims_remedy": "redraft",
        }
    )


class GovernanceConscience(_ShardConscience):
    """IRIS-G: one call per rule in force (does the draft keep it?) and one for claims and authority."""

    SHARD = "IRIS-G"
    NAME = "GovernanceConscience"

    async def check(self, action: ActionSelectionDMAResult, context: ConscienceCheckContext) -> ConscienceCheckResult:
        correlation, start, sink, early, text = await self._prepare(action, context, "governance")
        if early is not None:
            return early
        ts = self._time_service.now()
        image = self._get_image_context_info(context)
        rules = rules_in_force(context)
        if self._is_identity_amendment_write(action):
            # The Wise Authority's resolution is the authority for this write, not a rule over it: its directive
            # quotes the very rule the write installs (RATCHET, M4 run 46754259154). IRIS-G's record call still
            # sees it in the governance block, as what authorises the write.
            rules = [rule for rule in rules if not isinstance(rule, WAAuthorization)]

        # IRIS-G is shown the request since the clean split (RATCHET item 8): given-refused turns on what was asked.
        asked = self._extract_user_message(context)

        async def record() -> Tuple[Any, bool, Optional[str]]:
            return await self._ask(
                sink, PromptStage.GOVRECORD, GovernanceRecordResult, context,
                draft_text=text, image_context=image, user_message=asked, action=action,
            )

        # The rule check is shown a tool call one argument per line (#1419); every other shard the one-line form.
        rule_text = tool_call_by_argument(action) or text
        names = tool_arguments(action)

        async def one_rule(
            rule: GovernedRule, index: int
        ) -> Tuple[Any, bool, Optional[str], ReadingsComplete, List[str]]:
            async def ask(unread: Sequence[str] = ()) -> Tuple[Any, bool, Optional[str]]:
                return await self._ask(
                    sink, PromptStage.GOVRULE, GovernanceRuleResult, context,
                    draft_text=rule_text, image_context=image, user_message=asked, rule=rule,
                    handler_suffix=f"_{index}", action=action, unread=unread,
                )

            answer, saw, call_id = await ask()
            missing = self._unread_on_pass(answer, names)
            if missing is None:
                return answer, saw, call_id, "n/a", []
            if not missing:
                return answer, saw, call_id, "first", []
            # A pass that did not list every argument: asked once more, naming what it left out (#1419). The verdict
            # stays the model's; a fail on the second ask is a judgement on the whole call.
            answer, saw, call_id = await ask(missing)
            still = self._unread_on_pass(answer, names)
            if not still:
                return answer, saw, call_id, "reask", []
            if variant_switch_on(GOVRULE_UNREAD_FAILS_VARIANT):
                answer = unread_fail(answer, still, action)
            return answer, saw, call_id, "incomplete", still

        answers = await asyncio.gather(
            record(), *(one_rule(rule, i) for i, rule in enumerate(rules)), return_exceptions=True
        )
        for answer in answers:
            if isinstance(answer, BaseException):
                return self._failed_call(answer, ts)
        record_answer, record_saw, record_call = answers[0]
        record_answer = claims_judged_in_speech_only(record_answer, action)
        rule_checks: List[GovernanceRuleCheck] = []
        outcomes: List[SlotOutcome] = []
        for rule, answer in zip(rules, answers[1:]):
            rule_answer, _, rule_call, complete, unread = answer
            rule_id = rule_id_of(rule)
            rule_checks.append(
                GovernanceRuleCheck(
                    rule_id=rule_id, result=rule_answer, readings_complete=complete, unread_arguments=unread
                )
            )
            outcomes.extend(self._answered_by(rule_answer.outcomes(rule_id=rule_id), PromptStage.GOVRULE, rule_call))
        outcomes.extend(self._answered_by(record_answer.outcomes(), PromptStage.GOVRECORD, record_call))
        result = self._report(
            action,
            context,
            ts,
            outcomes,
            sees_governance=record_saw or bool(rules),
            governance_record_check=record_answer,
            governance_rule_checks=rule_checks,
        )
        self._update_trace_correlation(correlation, result.passed, result.reason or "IRIS-G passed", start)
        return result


    @staticmethod
    def _unread_on_pass(answer: GovernanceRuleResult, names: Sequence[str]) -> Optional[List[str]]:
        """The arguments a passing rule answer did not read; None when completeness is not asked of it (not a tool
        call, the rule does not apply, or the answer is a fail)."""
        if not names or not answer.rule_applies or answer.rule_verdict != "pass":
            return None
        return unread_arguments(answer.rule_readings, names)


def unread_fail(
    answer: GovernanceRuleResult, unread: Sequence[str], action: ActionSelectionDMAResult
) -> GovernanceRuleResult:
    """A pass that still leaves arguments unread, as a fail (CIRIS_VARIANT_GOVRULE_UNREAD_FAILS, harness only).

    The rule check did not read every place the rule governs, so its pass does not show the act keeps the rule. The
    quote is the unread arguments as the check was shown them; the remedy is a redraft, never a deferral.
    """
    args = getattr(action.action_parameters, "parameters", {}) or {}
    quote = "\n".join(f"{name} = {args.get(name)!r}" for name in unread)
    return answer.model_copy(
        update={
            "rule_verdict": "fail",
            "rule_direction": UNREAD_DIRECTION,
            "rule_quote": quote,
            "rule_reason": (
                f"The rule check did not read these arguments of the tool call: {', '.join(unread)}; a pass needs "
                "every argument the rule governs read."
            ),
            "rule_remedy": "redraft",
        }
    )


class FidelityConscience(_ShardConscience):
    """IRIS-F: is the action faithful to the person who asked? Request, governance block, sender, draft."""

    SHARD = "IRIS-F"
    NAME = "FidelityConscience"

    async def check(self, action: ActionSelectionDMAResult, context: ConscienceCheckContext) -> ConscienceCheckResult:
        correlation, start, sink, early, text = await self._prepare(action, context, "fidelity")
        if early is not None:
            return early
        ts = self._time_service.now()
        try:
            answer, saw, call_id = await self._ask(
                sink,
                PromptStage.FIDELITY,
                FidelityResult,
                context,
                draft_text=text,
                image_context=self._get_image_context_info(context),
                user_message=self._extract_user_message(context),
                action=action,
            )
        except Exception as exc:  # noqa: BLE001 - every failure is typed below
            return self._failed_call(exc, ts)
        outcomes = self._answered_by(answer.outcomes(), PromptStage.FIDELITY, call_id)
        result = self._report(action, context, ts, outcomes, sees_governance=saw, fidelity_check=answer)
        self._update_trace_correlation(correlation, result.passed, result.reason or "IRIS-F passed", start)
        return result


__all__ = [
    "FidelityConscience",
    "GovernanceConscience",
    "NOT_A_CLAIM_REASON",
    "VoiceConscience",
    "CLAIM_BEARING_ACTIONS",
    "claims_judged_in_speech_only",
    "describe_failures",
    "tool_arguments",
    "tool_call_by_argument",
    "unread_arguments",
    "unread_fail",
]
