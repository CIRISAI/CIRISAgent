"""MediaPolicy: the node's GET /v1/media/policy NARROWS the built-in table and never widens it."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from ciris_engine.logic.blobs import policy as policy_module
from ciris_engine.logic.blobs.policy import (
    RECOMMENDED_POLICY,
    MediaPolicy,
    PolicySource,
    TierACap,
    aload_media_policy,
    current_media_policy,
    load_media_policy,
    policy_from_wire,
    reset_media_policy_cache,
)

#: CIRISServer src/media_gate.rs policy() as 0.5.217/0.5.218 send it (decimal MB).
NODE_BODY = {
    "policy_version": 1,
    "tier_a": {
        "image/jpeg": {"max_bytes": 16_000_000, "max_pixels": 33_000_000},
        "image/png": {"max_bytes": 16_000_000, "max_pixels": 33_000_000, "reject_trailing_after_iend": True},
        "image/webp": {"max_bytes": 10_000_000, "conditional": "webpsan"},
        "image/gif": {"max_bytes": 25_000_000, "max_pixels": 921_600},
        "text/plain": {"max_bytes": 1_000_000, "utf8_only": True},
        "video/mp4": {"max_bytes": 100_000_000},
        "audio/mp4": {"max_bytes": 16_000_000},
        "audio/mpeg": {"conditional": "ID3v2 ignored; APIC never decoded"},
    },
    "inline_max_bytes": 1_048_576,
    "whole_read_max_bytes": 67_108_864,
    "renditions": False,
}


@pytest.fixture(autouse=True)
def _fresh_cache():
    reset_media_policy_cache()
    yield
    reset_media_policy_cache()


class TestNarrowing:
    def test_node_lowers_caps(self):
        p = RECOMMENDED_POLICY.narrowed_by(policy_from_wire(NODE_BODY))
        assert p.tier_a["text/plain"].max_bytes == 1_000_000  # node's decimal MB < built-in MiB
        assert p.source is PolicySource.NODE and p.renditions is False and p.policy_version == 1

    def test_entry_without_max_bytes_keeps_recommended_cap(self):
        p = RECOMMENDED_POLICY.narrowed_by(policy_from_wire(NODE_BODY))
        assert p.tier_a["audio/mpeg"].max_bytes == RECOMMENDED_POLICY.tier_a["audio/mpeg"].max_bytes

    def test_node_cannot_raise_a_cap(self):
        body = {"tier_a": {"image/png": {"max_bytes": 10**12, "max_pixels": 10**12}}}
        p = RECOMMENDED_POLICY.narrowed_by(policy_from_wire(body))
        assert p.tier_a["image/png"] == RECOMMENDED_POLICY.tier_a["image/png"]

    def test_node_cannot_add_a_format(self):
        body = {"tier_a": {"text/html": {"max_bytes": 10}, "application/pdf": {"max_bytes": 10}}}
        assert RECOMMENDED_POLICY.narrowed_by(policy_from_wire(body)).tier_a == {}

    def test_node_drops_a_format(self):
        body = {"tier_a": {"image/png": {"max_bytes": 5}}}
        p = RECOMMENDED_POLICY.narrowed_by(policy_from_wire(body))
        assert set(p.tier_a) == {"image/png"} and p.tier_a["image/png"].max_bytes == 5

    def test_absent_tier_a_is_an_empty_table(self):
        assert RECOMMENDED_POLICY.narrowed_by(policy_from_wire({"policy_version": 2})).tier_a == {}

    def test_garbage_entries_are_absent_not_guessed(self):
        body = {"tier_a": {"image/png": "big", "image/jpeg": {"max_bytes": True}}}
        p = RECOMMENDED_POLICY.narrowed_by(policy_from_wire(body))
        assert "image/png" not in p.tier_a
        assert p.tier_a["image/jpeg"].max_bytes == RECOMMENDED_POLICY.tier_a["image/jpeg"].max_bytes

    def test_non_object_body_rejected(self):
        with pytest.raises(ValueError):
            policy_from_wire(["not", "an", "object"])

    def test_node_can_add_a_pixel_cap(self):
        body = {"tier_a": {"image/webp": {"max_bytes": 10, "max_pixels": 100}}}
        assert RECOMMENDED_POLICY.narrowed_by(policy_from_wire(body)).tier_a["image/webp"] == TierACap(
            max_bytes=10, max_pixels=100
        )


def _response(status: int, body: object) -> MagicMock:
    r = MagicMock()
    r.status_code = status
    r.json.return_value = body
    return r


class TestLoad:
    def test_node_policy_used_and_recorded(self):
        with patch.object(policy_module.httpx, "get", return_value=_response(200, NODE_BODY)):
            p = load_media_policy()
        assert p.source is PolicySource.NODE and p.source_reason is None
        assert current_media_policy() is p

    def test_unreachable_node_falls_back_and_says_why(self):
        with patch.object(policy_module.httpx, "get", side_effect=httpx.ConnectError("refused")):
            p = load_media_policy()
        assert p.source is PolicySource.BUILT_IN
        assert "not reachable" in (p.source_reason or "")
        assert p.tier_a == RECOMMENDED_POLICY.tier_a

    def test_node_without_route_falls_back(self):
        with patch.object(policy_module.httpx, "get", return_value=_response(404, None)):
            p = load_media_policy()
        assert p.source is PolicySource.BUILT_IN and "404" in (p.source_reason or "")

    def test_cached_within_ttl(self):
        with patch.object(policy_module.httpx, "get", return_value=_response(200, NODE_BODY)) as get:
            load_media_policy()
            load_media_policy()
        assert get.call_count == 1

    def test_default_without_load_is_built_in(self):
        p = current_media_policy()
        assert p.source is PolicySource.BUILT_IN and p.tier_a == RECOMMENDED_POLICY.tier_a

    @pytest.mark.asyncio
    async def test_async_load(self):
        client = AsyncMock()
        client.get.return_value = _response(200, NODE_BODY)
        client.__aenter__.return_value = client
        with patch.object(policy_module.httpx, "AsyncClient", return_value=client):
            p = await aload_media_policy()
        assert p.source is PolicySource.NODE

    def test_gate_records_policy_source(self):
        from ciris_engine.logic.blobs import BlobPurpose, admit_blob

        with patch.object(policy_module.httpx, "get", return_value=_response(200, NODE_BODY)):
            load_media_policy()
        v = admit_blob(
            b"hi",
            purpose=BlobPurpose.MODEL_TEXT,
            declared_media_type="text/plain",
            declared_size=None,
            expected_sha256=None,
            require_digest=False,
        )
        assert v.admitted and v.policy_source is PolicySource.NODE

    def test_built_in_policy_is_frozen(self):
        with pytest.raises(Exception):
            RECOMMENDED_POLICY.tier_a = {}  # type: ignore[misc]
        assert isinstance(RECOMMENDED_POLICY, MediaPolicy)
