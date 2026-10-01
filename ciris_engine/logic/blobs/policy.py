"""The receiver's media policy — a port of CIRISClient's ``MediaPolicy``.

Ported from CIRISClient ``client/shared/src/commonMain/kotlin/ai/ciris/mobile/shared/models/drive/MediaPolicy.kt``
(origin/main ``837bf7e6``). [RECOMMENDED_POLICY] is CC 5.3.2.6's recommended table with the caps of
``FSD/MEDIA_EDGE.md`` §3. The node publishes its own at the PUBLIC ``GET /v1/media/policy`` (CIRISServer
0.5.217+, body ``src/media_gate.rs`` ``policy()``). A node may NARROW the table and the agent must not
widen it, so the policy in force is the recommended table narrowed by the node's: the formats both allow,
at the smaller of the two caps. Nothing the node says can make the agent admit what the recommended set
does not. Where the node has no route (it predates 0.5.217, or is not running) the built-in table stands,
and the policy says so in ``source`` / ``source_reason``.
"""

import logging
import time
from enum import Enum
from typing import Dict, Optional

import httpx
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

#: The folded node's read-API port — ``routes/node_proxy.py`` ``NODE_FOLD_PORT`` (not imported, to keep this
#: module free of the FastAPI route stack).
NODE_POLICY_URL = "http://127.0.0.1:4243/v1/media/policy"
#: Short: the policy read sits in front of a user's message.
NODE_POLICY_TIMEOUT_SECONDS = 2.0
#: How long a loaded policy is reused before the node is asked again.
POLICY_TTL_SECONDS = 300.0

_MB = 1_048_576  # MediaPolicy.kt: ``MB = 1_048_576L``


class PolicySource(str, Enum):
    """Where the policy in force came from (MediaPolicy.kt ``PolicySource``)."""

    NODE = "node"  # the node's GET /v1/media/policy, narrowed by the recommended table
    BUILT_IN = "built_in"  # the compiled-in recommended table; source_reason says why


class TierACap(BaseModel):
    """One Tier A essence's caps."""

    max_bytes: int = Field(..., ge=0, description="Byte cap (MediaPolicy.kt tierA value)")
    max_pixels: Optional[int] = Field(
        default=None,
        ge=0,
        description="Pixel cap from the header (FSD/MEDIA_EDGE.md §3); None = no pixel cap for this type",
    )

    model_config = ConfigDict(extra="forbid", frozen=True)


class MediaPolicy(BaseModel):
    """Which sniffed formats are Tier A here, and their caps."""

    tier_a: Dict[str, TierACap] = Field(..., description="Tier A essence -> caps")
    extraction_max_bytes: int = Field(
        default=_MB,
        ge=0,
        description=(
            "Cap for the DOCUMENT_TEXT_EXTRACTION exception (ruling 1). Not a node field: it is the agent "
            "document parser's own long-standing 1 MiB limit (document_parser.DocumentParser.MAX_FILE_SIZE)."
        ),
    )
    inline_max_bytes: Optional[int] = Field(default=None, description="Node's inline storage cap, as given")
    whole_read_max_bytes: Optional[int] = Field(default=None, description="Node's whole-read cap, as given")
    renditions: Optional[bool] = Field(default=None, description="Whether the node makes renditions (#614)")
    policy_version: Optional[int] = Field(default=None, description="policy_version off the wire; None = built-in")
    source: PolicySource = Field(default=PolicySource.BUILT_IN)
    source_reason: Optional[str] = Field(default=None, description="Why the built-in table stands, when it does")

    model_config = ConfigDict(extra="forbid", frozen=True)

    def narrowed_by(self, node: "MediaPolicy") -> "MediaPolicy":
        """This table narrowed to what ``node`` also allows (MediaPolicy.kt ``narrowedBy``).

        A format the node dropped is gone; a cap the node lowered is lowered; a cap the node raised stays at
        this table's. The node's inline/whole-read caps and ``renditions`` are its facts about itself.
        """
        tier_a: Dict[str, TierACap] = {}
        for key, ours in self.tier_a.items():
            theirs = node.tier_a.get(key)
            if theirs is None:
                continue
            pixels = [p for p in (ours.max_pixels, theirs.max_pixels) if p is not None]
            tier_a[key] = TierACap(
                max_bytes=min(ours.max_bytes, theirs.max_bytes),
                max_pixels=min(pixels) if pixels else None,
            )
        return MediaPolicy(
            tier_a=tier_a,
            extraction_max_bytes=self.extraction_max_bytes,
            inline_max_bytes=node.inline_max_bytes if node.inline_max_bytes is not None else self.inline_max_bytes,
            whole_read_max_bytes=(
                node.whole_read_max_bytes if node.whole_read_max_bytes is not None else self.whole_read_max_bytes
            ),
            renditions=node.renditions if node.renditions is not None else self.renditions,
            policy_version=node.policy_version,
            source=PolicySource.NODE,
            source_reason=None,
        )


#: MediaPolicy.kt ``RECOMMENDED`` (byte caps), plus the §3 pixel caps the client does not need because it
#: does not decode: ≤33 Mpx for JPEG/PNG, ≤921,600 px for GIF (also on the node: ``media_gate.rs`` ``policy()``).
RECOMMENDED_POLICY = MediaPolicy(
    tier_a={
        "text/plain": TierACap(max_bytes=1 * _MB),
        "image/jpeg": TierACap(max_bytes=16 * _MB, max_pixels=33_000_000),
        "image/png": TierACap(max_bytes=16 * _MB, max_pixels=33_000_000),
        "image/gif": TierACap(max_bytes=25 * _MB, max_pixels=921_600),
        "image/webp": TierACap(max_bytes=10 * _MB),
        "video/mp4": TierACap(max_bytes=100 * _MB),
        "audio/mp4": TierACap(max_bytes=16 * _MB),
        "audio/mpeg": TierACap(max_bytes=16 * _MB),
    },
    source=PolicySource.BUILT_IN,
    source_reason="built-in recommended table (CC 5.3.2.6, FSD/MEDIA_EDGE.md §3)",
)

#: The cap a node entry with no ``max_bytes`` carries (MediaPolicy.kt ``fromWire``: ``Long.MAX_VALUE``), so
#: under narrowing the recommended cap stands.
_UNCAPPED = 2**63 - 1


def _int_or_none(value: object) -> Optional[int]:
    # bool is an int subclass; a JSON true is not a size.
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def policy_from_wire(body: object) -> MediaPolicy:
    """``GET /v1/media/policy`` as the node sends it (MediaPolicy.kt ``fromWire``).

    ``tier_a`` maps an essence to ``{max_bytes, max_pixels, …}``. An entry with no ``max_bytes`` is allowed
    at no cap of its own. Anything unparseable is absent, never guessed — and an absent ``tier_a`` is an
    EMPTY table, which admits nothing, because a node that publishes a policy with no Tier A has said so.
    """
    if not isinstance(body, dict):
        raise ValueError("media policy body is not a JSON object")
    tier_a: Dict[str, TierACap] = {}
    raw_tier_a = body.get("tier_a")
    if isinstance(raw_tier_a, dict):
        for key, entry in raw_tier_a.items():
            if not isinstance(key, str) or not isinstance(entry, dict):
                continue
            max_bytes = _int_or_none(entry.get("max_bytes"))
            max_pixels = _int_or_none(entry.get("max_pixels"))
            tier_a[key] = TierACap(
                max_bytes=max_bytes if max_bytes is not None and max_bytes >= 0 else _UNCAPPED,
                max_pixels=max_pixels if max_pixels is not None and max_pixels >= 0 else None,
            )
    renditions = body.get("renditions")
    return MediaPolicy(
        tier_a=tier_a,
        inline_max_bytes=_int_or_none(body.get("inline_max_bytes")),
        whole_read_max_bytes=_int_or_none(body.get("whole_read_max_bytes")),
        renditions=renditions if isinstance(renditions, bool) else None,
        policy_version=_int_or_none(body.get("policy_version")),
        source=PolicySource.NODE,
    )


def _built_in(reason: str) -> MediaPolicy:
    return RECOMMENDED_POLICY.model_copy(update={"source_reason": reason})


_cached: Optional[MediaPolicy] = None
_cached_at: float = 0.0


def _remember(policy: MediaPolicy) -> MediaPolicy:
    global _cached, _cached_at
    _cached = policy
    _cached_at = time.monotonic()
    return policy


def _from_response(status_code: int, payload: object) -> MediaPolicy:
    if status_code != 200:
        return _built_in(f"node answered HTTP {status_code} for /v1/media/policy (predates 0.5.217?)")
    try:
        node = policy_from_wire(payload)
    except ValueError as exc:
        return _built_in(f"node media policy unreadable: {exc}")
    return RECOMMENDED_POLICY.narrowed_by(node)


def _fresh_cached() -> Optional[MediaPolicy]:
    if _cached is not None and time.monotonic() - _cached_at < POLICY_TTL_SECONDS:
        return _cached
    return None


def load_media_policy(
    url: str = NODE_POLICY_URL,
    timeout: float = NODE_POLICY_TIMEOUT_SECONDS,
    *,
    force: bool = False,
) -> MediaPolicy:
    """The policy in force: the node's ``GET /v1/media/policy`` narrowing the built-in table, or the built-in.

    Never raises. Never widens. The result records which table it is (``source``) and, for the built-in,
    why (``source_reason``). Cached for ``POLICY_TTL_SECONDS``; ``admit_blob(policy=None)`` uses the cache.
    """
    if not force:
        hit = _fresh_cached()
        if hit is not None:
            return hit
    try:
        response = httpx.get(url, timeout=timeout)
        payload: object = response.json() if response.status_code == 200 else None
        policy = _from_response(response.status_code, payload)
    except (httpx.HTTPError, ValueError) as exc:
        policy = _built_in(f"node media policy not reachable: {type(exc).__name__}")
    if policy.source is PolicySource.BUILT_IN:
        logger.info("[BLOB-GATE] media policy: %s", policy.source_reason)
    return _remember(policy)


async def aload_media_policy(
    url: str = NODE_POLICY_URL,
    timeout: float = NODE_POLICY_TIMEOUT_SECONDS,
    *,
    force: bool = False,
) -> MediaPolicy:
    """[load_media_policy] for async callers (does not block the event loop)."""
    if not force:
        hit = _fresh_cached()
        if hit is not None:
            return hit
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(url)
        payload: object = response.json() if response.status_code == 200 else None
        policy = _from_response(response.status_code, payload)
    except (httpx.HTTPError, ValueError) as exc:
        policy = _built_in(f"node media policy not reachable: {type(exc).__name__}")
    if policy.source is PolicySource.BUILT_IN:
        logger.info("[BLOB-GATE] media policy: %s", policy.source_reason)
    return _remember(policy)


def current_media_policy() -> MediaPolicy:
    """The last loaded policy (any age), else the built-in table. Does no I/O."""
    if _cached is not None:
        return _cached
    return _built_in("built-in recommended table (no node policy loaded yet)")


def reset_media_policy_cache() -> None:
    """Forget the loaded policy (tests)."""
    global _cached, _cached_at
    _cached = None
    _cached_at = 0.0
