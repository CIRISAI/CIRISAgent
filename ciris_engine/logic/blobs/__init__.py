"""The agent's single blob gate (CIRISClient FSD/MEDIA_EDGE.md §9; CC 5.3.2.5, CC 5.3.2.6).

Every stranger's bytes — a drive blob, a chat attachment — pass ``admit_blob`` before a model, a parser or a
tool sees them. See ``gate.py`` for the order of checks and the two owner rulings.
"""

from ciris_engine.logic.blobs.gate import (
    BlobPurpose,
    BlobRefusal,
    BlobTier,
    GateVerdict,
    ReasonId,
    admit_blob,
    log_refusal,
    refusal_notice,
)
from ciris_engine.logic.blobs.policy import (
    MediaPolicy,
    PolicySource,
    TierACap,
    aload_media_policy,
    current_media_policy,
    load_media_policy,
)

__all__ = [
    "BlobPurpose",
    "BlobRefusal",
    "BlobTier",
    "GateVerdict",
    "MediaPolicy",
    "PolicySource",
    "ReasonId",
    "TierACap",
    "admit_blob",
    "aload_media_policy",
    "current_media_policy",
    "load_media_policy",
    "log_refusal",
    "refusal_notice",
]
