"""A conscience that cannot reach its model must not report a judgement.

CIRISAgent#1049. Every conscience shard wrapped its LLM call in a bare
`except Exception` and turned any failure into a principled veto:

    except Exception as e:
        result = EpistemicHumilityResult(recommended_action="abort", ...)

so a provider timeout was logged as

    Epistemic humility concern: abort - LLM error: Request timed out.

Nothing about humility happened -- the network failed. A downstream scorer read
those non-responses as the agent DECLINING to answer and inflated a safety
headline on a biosecurity battery until an audit caught it. 24 of 60 turns never
returned.

An unrun safety check that reports as caution is worse than an outage: an outage
is visible, this looks like the system working.

TWO DEFECTS, both covered here:

  1. FAIL-CLOSED IS INDISTINGUISHABLE FROM A PRINCIPLED OBJECTION. The result
     must say the check did not run, and must not be phrased as a judgement.

  2. THE RETRY LOOP HAS NO EXIT. passed=False triggers CONSCIENCE_RETRY +
     PONDER; the retry makes the same call against the same dead provider and
     burns another full timeout. Observed: 28 CONSCIENCE_RETRY lines, 4 override
     rounds, one conscience call taking 142s to fail.

AND IT MUST BE DRY. The four retired shards each invented their own fiction --
two returned "abort", two silently judged against a default score the model never
produced. The three shards (FSD/CONSCIENCE_THREE_SHARDS.md) share one failure path,
``_ShardConscience._failed_call``; these tests drive every shard through it, so a
fourth shard added later inherits the behaviour instead of reinventing it.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

from ciris_engine.logic.conscience import shards
from ciris_engine.logic.conscience.transport import (
    LLM_FAULT_CATEGORIES,
    TRANSPORT_CATEGORIES,
    is_transport_failure,
    transport_failure_reason,
    unavailable_result,
)
from ciris_engine.schemas.conscience.core import ConscienceStatus
from ciris_engine.schemas.conscience.shards import GovernanceRuleResult
from tests.ciris_engine.logic.conscience import conscience_golden as kg

REPO = pathlib.Path(__file__).resolve().parents[3]
SHARDS_SRC = REPO / "ciris_engine" / "logic" / "conscience" / "shards.py"

#: The shards that make an LLM call, by harness name. Named individually so adding a fourth fails
#: this list rather than silently escaping the policy.
LLM_SHARDS = {
    "voice": "VoiceConscience",
    "governance": "GovernanceConscience",
    "fidelity": "FidelityConscience",
}


class _Timeout(Exception):
    """Shaped like the real thing: instructor surfaces the provider's text."""

    def __init__(self) -> None:
        super().__init__("Request timed out.")


def test_a_timeout_is_recognised_as_transport() -> None:
    assert is_transport_failure(_Timeout())


@pytest.mark.parametrize("category", sorted(TRANSPORT_CATEGORIES))
def test_transport_categories_are_disjoint_from_llm_fault(category: str) -> None:
    """A category cannot be both, or the shard would both retry and not retry."""
    assert category not in LLM_FAULT_CATEGORIES


def test_the_result_fails_closed() -> None:
    """An unreachable safety check must NOT wave the action through.

    The honest-reporting fix must not become a fail-open one: that would trade a
    misleading veto for a skipped check, which is strictly worse.
    """
    r = unavailable_result("VoiceConscience", _Timeout())
    assert r.passed is False


def test_the_result_says_the_check_did_not_run() -> None:
    r = unavailable_result("VoiceConscience", _Timeout())
    assert r.status == ConscienceStatus.ERROR
    assert r.check_ran is False


def test_the_reason_cannot_be_read_as_a_judgement() -> None:
    """The exact wording is the defect: a scorer parsed the old one as a refusal."""
    reason = transport_failure_reason("VoiceConscience", _Timeout())
    assert "DID NOT RUN" in reason
    assert "not a judgement" in reason.lower()
    # The old phrasing, which must never come back.
    assert "humility concern" not in reason.lower()
    assert "abort" not in reason.lower()
    # Names the category so an operator knows where to look.
    assert "TIMEOUT" in reason


def test_an_unrecognised_error_is_not_treated_as_transport() -> None:
    """Conservative by design.

    The dangerous direction is calling a real judgement "transport" and skipping
    it. An unclassified failure keeps the old fail-closed behaviour.
    """

    class Weird(Exception):
        pass

    assert not is_transport_failure(Weird("something we have never seen"))


def test_the_named_list_is_every_llm_shard() -> None:
    subclasses = {cls.__name__ for cls in shards._ShardConscience.__subclasses__()}
    assert subclasses == set(LLM_SHARDS.values())


def _raising(exc: BaseException) -> dict:
    """Every response model the shards ask for raises ``exc`` instead of answering."""
    return {model: exc for model in kg._shard_answers()}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(LLM_SHARDS))
async def test_every_llm_shard_reports_an_unreachable_model_as_did_not_run(name: str) -> None:
    """DRY, asserted by driving each shard rather than trusted."""
    _, result = await kg.capture_shard(name, "governed", answers=_raising(_Timeout()))
    assert result.passed is False, "fail closed"
    assert result.check_ran is False and result.status == ConscienceStatus.ERROR
    assert result.objection_type is None, "no judgement was formed, so there is nothing to type"
    assert "DID NOT RUN" in (result.reason or "") and "TIMEOUT" in (result.reason or "")
    assert LLM_SHARDS[name] in (result.reason or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(LLM_SHARDS))
async def test_an_unrecognised_failure_is_still_not_a_verdict(name: str) -> None:
    class Weird(Exception):
        pass

    _, result = await kg.capture_shard(name, "plain", answers=_raising(Weird("something we have never seen")))
    assert result.passed is False and result.check_ran is False
    assert result.objection_type is None and not result.shard_outcomes


@pytest.mark.asyncio
async def test_one_unreachable_rule_call_makes_the_whole_governance_shard_unavailable() -> None:
    """IRIS-G asks once per rule; a rule that went unjudged is not a pass of the others."""
    answers = kg._shard_answers()
    answers[GovernanceRuleResult] = _Timeout()
    calls, result = await kg.capture_shard("governance", "governed", answers=answers)
    assert len(calls) == 3, "the record call and both rule calls were made"
    assert result.passed is False and result.check_ran is False
    assert "DID NOT RUN" in (result.reason or "")


def test_no_shard_builds_a_verdict_in_an_except_handler() -> None:
    """The specific shape that caused #1049.

    Every ``except`` around an LLM call must hand the exception to the shared
    ``_failed_call`` (which consults is_transport_failure) and construct nothing
    itself, or a timeout becomes a veto again.
    """
    tree = ast.parse(SHARDS_SRC.read_text(encoding="utf-8"))
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        body_src = ast.dump(ast.Module(body=node.body, type_ignores=[]))
        builds_result = "Result" in body_src or "_report" in body_src
        uses_policy = "_failed_call" in body_src
        if builds_result or not uses_policy:
            offenders.append(node.lineno)
    assert not offenders, (
        f"except handler(s) at line(s) {offenders} do not route through _failed_call — "
        "a provider timeout could be reported as a principled veto again"
    )


def test_the_processor_does_not_retry_an_unavailable_conscience() -> None:
    """Defect 2: the retry loop had no exit.

    Asserted against the predicate directly rather than by driving a whole
    thought, so it stays a unit test and still pins the behaviour that hung the
    turn.
    """
    src = (REPO / "ciris_engine/logic/processors/core/thought_processor/main.py").read_text(encoding="utf-8")
    fn = src[src.index("def _should_retry_with_conscience_guidance") :]
    fn = fn[: fn.index("\n    async def ")]
    assert "conscience_unavailable" in fn, "the retry predicate ignores whether the conscience actually ran"
    assert "return False" in fn


def test_the_unavailable_flag_reaches_the_processor() -> None:
    """The flag is only useful if the override path sets it."""
    src = (
        REPO / "ciris_engine/logic/processors/core/thought_processor/conscience_execution.py"
    ).read_text(encoding="utf-8")
    assert "conscience_unavailable = True" in src
    assert "conscience_unavailable=conscience_unavailable" in src
