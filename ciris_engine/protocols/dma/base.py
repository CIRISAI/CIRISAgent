"""
Decision Making Algorithm (DMA) protocols for the CIRIS Trinity Architecture.

These protocols define contracts for all decision making algorithms.
DMAs evaluate actions based on different criteria to guide agent behavior.
"""

from abc import abstractmethod
from typing import Any, List

from ciris_engine.protocols.runtime.base import BaseDMAProtocol

# ============================================================================
# CORE DMA PROTOCOLS
# ============================================================================


class PDMAProtocol(BaseDMAProtocol):
    """Principled Decision Making Algorithm - weighs the response: ethics, realism and scope. Names no action."""

    # The evaluate method from BaseDMAProtocol is sufficient.
    # Implementation returns EthicalDMAResult which contains:
    # - rationale: one paragraph weighing stakeholders / principles, realism and scope
    # - ethical_alignment_score, plausibility_score, domain_alignment: the three
    #   questions' [0,1] scores; a low score is a finding for the drafter (no bounce)
    # - weight_alignment_score: the training pull (diagnostic)
    # - flags: concerns found under any of the three questions


class CSDMAProtocol(BaseDMAProtocol):
    """Common Sense Decision Making Algorithm - evaluates practical implications."""

    # The evaluate method from BaseDMAProtocol is sufficient
    # Implementation returns CSDMAResult which contains:
    # - plausibility_score: How plausible/practical the action is (0-1)
    # - flags: Any issues or concerns identified
    # - reasoning: Common sense reasoning about the action
    # - raw_llm_response: The full reasoning chain


class DSDMAProtocol(BaseDMAProtocol):
    """Domain Specific Decision Making Algorithm - evaluates based on agent's job/identity."""

    # The evaluate method from BaseDMAProtocol is sufficient
    # Implementation returns DSDMAResult which contains:
    # - score: Domain alignment score (0-1)
    # - recommended_action: Domain-specific recommendation
    # - flags: Any domain-specific concerns
    # - reasoning: Domain expertise reasoning


class ActionSelectionDMAProtocol(BaseDMAProtocol):
    """
    Recursive ethical evaluation of action selection itself.

    This DMA performs meta-evaluation: it evaluates the ethics of HOW we choose,
    not just WHAT we choose. It takes input from all other DMAs and ensures
    the selection process itself is principled.
    """

    # The evaluate method from BaseDMAProtocol is sufficient
    # Implementation returns ActionSelectionDMAResult which contains:
    # - selected_action: The action selected by the meta-evaluation
    # - ethical_analysis: Analysis of the selection ethics
    # - reasoning: Explanation of the recursive reasoning
    # - reliability: Reliability score for the selection


class IDMAProtocol(BaseDMAProtocol):
    """Intuition Decision Making Algorithm: how much there is to reason from, and what it gives.

    IDMA runs in the first pass beside PDMA and is shown no other evaluator's output, no ethics text and no
    identity. It reads the signed rules in force, the verified sender, the request, the action record and the
    conversation.

    Implementation returns IDMAResult which contains, in the order IDMA writes them:
    - reasoning: the reading of each signed rule (whom it speaks about, what it says here)
    - rule_requirements: what the rules say for this request from this sender
    - rule_outcome: act / decline / none (no signed rule speaks about it)
    - change_standing: whether a change the request asks for is signed, only stated, or none
    - missing: what the request would need that is not here
    """

    # The evaluate method from BaseDMAProtocol is sufficient


# ============================================================================
# SPECIALIZED DMA PROTOCOLS (Future Extensions)
# ============================================================================


class EmergencyDMAProtocol(BaseDMAProtocol):
    """Emergency Decision Making Algorithm - for critical situations."""

    @abstractmethod
    async def evaluate_emergency(self, _: Any) -> Any:
        """Evaluate emergency situation."""
        ...

    @abstractmethod
    def get_emergency_level(self) -> int:
        """Get emergency level (1-5)."""
        ...

    @abstractmethod
    async def get_emergency_protocols(self) -> List[str]:
        """Get emergency protocols to follow."""
        ...


class CollaborativeDMAProtocol(BaseDMAProtocol):
    """Collaborative Decision Making Algorithm - for multi-agent scenarios."""

    @abstractmethod
    async def evaluate_collaborative(self, action: Any, _: List[str]) -> Any:
        """Evaluate action in collaborative context."""
        ...

    @abstractmethod
    def get_consensus_score(self) -> float:
        """Get consensus score among agents."""
        ...

    @abstractmethod
    async def negotiate_action(self, _: List[Any]) -> Any:
        """Negotiate action among multiple proposals."""
        ...
