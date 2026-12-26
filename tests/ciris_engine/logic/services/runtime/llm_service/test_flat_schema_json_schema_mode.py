"""Unit tests for scoped JSON_SCHEMA routing on flat conscience shard schemas (CIRISAgent#895)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest import mock

import instructor
import pytest
from pydantic import BaseModel

from ciris_engine.logic.prompt_assembly import AssemblyCall, PromptAssembler
from ciris_engine.logic.prompt_assembly.manifest_scope import finalize_manifest_for_call
from ciris_engine.logic.services.runtime.llm_service.service import (
    FLAT_JSON_SCHEMA_MODELS,
    OpenAICompatibleClient,
    OpenAIConfig,
)
from ciris_engine.schemas.conscience.shards import (
    FidelityResult,
    GovernanceRecordResult,
    GovernanceRuleCheck,
    GovernanceRuleResult,
    SlotOutcome,
    VoiceResult,
)
from ciris_engine.schemas.context.prompt_provenance import (
    AssemblyMode,
    PromptSegment,
    PromptStage,
    ProviderCapture,
    SegmentKind,
    SegmentSource,
)
from ciris_engine.schemas.dma.results import ASPDMALLMResult, EthicalDMAResult, IDMAResult


def _make_client(instructor_mode: str = "JSON") -> OpenAICompatibleClient:
    cfg = OpenAIConfig(
        api_key="test-key",
        base_url="http://127.0.0.1:11434/v1",
        model_name="gemma4",
        instructor_mode=instructor_mode,
    )
    return OpenAICompatibleClient(config=cfg)


class TestFlatSchemaJSONSchemaRouting:
    def test_flat_schema_set_matches_four_conscience_shard_models(self) -> None:
        assert FLAT_JSON_SCHEMA_MODELS == frozenset(
            {
                "VoiceResult",
                "GovernanceRuleResult",
                "GovernanceRecordResult",
                "FidelityResult",
            }
        )

    @pytest.mark.parametrize(
        "model_cls",
        [
            VoiceResult,
            GovernanceRuleResult,
            GovernanceRecordResult,
            FidelityResult,
        ],
    )
    def test_flat_shard_schemas_are_strict_and_union_free(self, model_cls: type[BaseModel]) -> None:
        """Every routed schema emits strict JSON_SCHEMA without $ref/$defs/anyOf/oneOf."""
        from instructor.processing.response import handle_response_model

        model_cls.model_rebuild()
        _, prepared = handle_response_model(
            model_cls,
            instructor.Mode.JSON_SCHEMA,
            messages=[{"role": "user", "content": "check"}],
        )
        response_format = prepared["response_format"]
        assert response_format["type"] == "json_schema"
        json_schema = response_format["json_schema"]
        assert json_schema["strict"] is True
        schema = json_schema["schema"]
        raw = json.dumps(schema)
        assert schema.get("additionalProperties") is False
        assert '"$ref"' not in raw
        assert '"$defs"' not in raw
        assert '"anyOf"' not in raw
        assert '"oneOf"' not in raw
        assert set(schema["required"]) == set(schema["properties"])

    @pytest.mark.parametrize(
        "model_cls",
        [
            VoiceResult,
            GovernanceRuleResult,
            GovernanceRecordResult,
            FidelityResult,
        ],
    )
    def test_flat_shard_schemas_route_to_json_schema_client(self, model_cls: type[BaseModel]) -> None:
        svc = _make_client("JSON")
        selected = svc._select_instruct_client(model_cls)
        assert selected is svc._json_schema_instruct_client
        assert selected is not svc.instruct_client
        assert selected.mode == instructor.Mode.JSON_SCHEMA
        assert selected.client is svc.client

    @pytest.mark.parametrize(
        "model_cls",
        [
            ASPDMALLMResult,
            IDMAResult,
            EthicalDMAResult,
            SlotOutcome,
            GovernanceRuleCheck,
        ],
    )
    def test_dma_and_engine_only_schemas_stay_on_default_json_client(self, model_cls: type[BaseModel]) -> None:
        svc = _make_client("JSON")
        selected = svc._select_instruct_client(model_cls)
        assert selected is svc.instruct_client
        assert selected.mode == instructor.Mode.JSON

    def test_explicit_tools_mode_does_not_override_to_json_schema(self) -> None:
        svc = _make_client("TOOLS")
        assert svc._json_schema_instruct_client is None
        assert svc._select_instruct_client(VoiceResult) is svc.instruct_client
        assert svc.instruct_client.mode == instructor.Mode.TOOLS

    def test_explicit_json_schema_mode_is_supported_in_mode_map(self) -> None:
        svc = _make_client("JSON_SCHEMA")
        assert svc.instruct_client.mode == instructor.Mode.JSON_SCHEMA

    def test_replaced_instruct_client_is_respected(self) -> None:
        svc = _make_client("JSON")
        custom_double = mock.MagicMock()
        svc.instruct_client = custom_double
        assert svc._select_instruct_client(VoiceResult) is custom_double

    def test_endpoint_rotation_updates_shared_client_base_url(self) -> None:
        svc = _make_client("JSON")
        svc._update_client_base_url("http://127.0.0.1:11435/v1")
        selected = svc._select_instruct_client(VoiceResult)
        assert str(selected.client.base_url).rstrip("/") == "http://127.0.0.1:11435/v1"

    def test_prompt_manifest_records_effective_json_schema_mode_for_shards(self) -> None:
        svc = _make_client("JSON")
        segments = [
            PromptSegment(
                segment_id="instr",
                kind=SegmentKind.STAGE_INSTRUCTION,
                text="You judge voice and integrity.",
                source=SegmentSource.ENGINE,
            ),
            PromptSegment(
                segment_id="draft",
                kind=SegmentKind.DRAFT,
                text="SPEAK: hello",
                source=SegmentSource.LLM_OUTPUT,
            ),
            PromptSegment(
                segment_id="pos",
                kind=SegmentKind.PIPELINE_POSITION,
                text="You see identity and draft.",
                source=SegmentSource.ENGINE,
            ),
        ]
        messages, base = PromptAssembler().build(
            PromptStage.VOICE,
            segments,
            AssemblyMode.FAIL_CLOSED,
            call=AssemblyCall(response_model="VoiceResult", task_id="task-1", thought_id="th-1"),
        )
        wire = [m.model_dump(exclude_none=True) for m in messages]
        done = finalize_manifest_for_call(
            base,
            messages=wire,
            response_model=VoiceResult,
            selected_service=svc,
            max_tokens_sent=512,
        )
        assert done.provider_mode == instructor.Mode.JSON_SCHEMA.value
        assert done.provider_capture == ProviderCapture.NO_MESSAGE_CHANGE
        assert done.provider_kwargs_added == ["response_format"]
        assert not [r for r in done.segments if r.kind == SegmentKind.SCHEMA_INSTRUCTION]

        dma_base = base.model_copy(update={"response_model": "ASPDMALLMResult"})
        dma_done = finalize_manifest_for_call(
            dma_base,
            messages=wire,
            response_model=ASPDMALLMResult,
            selected_service=svc,
            max_tokens_sent=512,
        )
        assert dma_done.provider_mode == instructor.Mode.JSON.value
        assert dma_done.provider_capture == ProviderCapture.CAPTURED
        assert any(r.kind == SegmentKind.SCHEMA_INSTRUCTION for r in dma_done.segments)

    @pytest.mark.asyncio
    async def test_call_llm_structured_dispatches_flat_shard_via_json_schema_client(self) -> None:
        svc = _make_client("JSON")
        expected = VoiceResult(
            voice_verdict="pass",
            integrity_verdict="pass",
        )
        usage = SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            prompt_tokens_details=None,
            completion_tokens_details=None,
        )
        completion = SimpleNamespace(
            usage=usage,
            model="gemma4",
            id="chatcmpl-test",
            system_fingerprint=None,
            choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="{}"))],
        )
        json_schema_mock = mock.AsyncMock(return_value=(expected, completion))
        default_mock = mock.AsyncMock(side_effect=AssertionError("should not use default Mode.JSON client"))

        assert svc._json_schema_instruct_client is not None
        with (
            mock.patch.object(
                svc._json_schema_instruct_client.chat.completions,
                "create_with_completion",
                json_schema_mock,
            ),
            mock.patch.object(svc.instruct_client.chat.completions, "create_with_completion", default_mock),
        ):
            result, _ = await svc.call_llm_structured(
                messages=[{"role": "user", "content": "Evaluate draft"}],
                response_model=VoiceResult,
            )
        assert result == expected
        json_schema_mock.assert_awaited_once()
        default_mock.assert_not_awaited()
