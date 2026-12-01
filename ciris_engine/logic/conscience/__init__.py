"""conscience components."""

from .action_sequence_conscience import ActionSequenceConscience
from .interface import ConscienceInterface
from .registry import conscienceRegistry
from .shards import FidelityConscience, GovernanceConscience, VoiceConscience
from .thought_depth_guardrail import ThoughtDepthGuardrail

__all__ = [
    "ConscienceInterface",
    "conscienceRegistry",
    "VoiceConscience",
    "GovernanceConscience",
    "FidelityConscience",
    "ThoughtDepthGuardrail",
    "ActionSequenceConscience",
]
