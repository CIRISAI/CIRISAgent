"""Tests for the MobileLocalLLMService LLM provider."""

from __future__ import annotations

from unittest import mock

import pytest
from pydantic import BaseModel

from ciris_adapters.mobile_local_llm.capability import DeviceCapabilityReport
from ciris_adapters.mobile_local_llm.config import DeviceTier, MobileLocalLLMConfig, ModelVariant, Platform
from ciris_adapters.mobile_local_llm.service import MobileLocalLLMService, _estimate_input_tokens


class _SampleResponse(BaseModel):
    answer: str


def _capable_report(tier: DeviceTier = DeviceTier.CAPABLE_E2B) -> DeviceCapabilityReport:
    return DeviceCapabilityReport(
        tier=tier,
        platform=Platform.ANDROID,
        architecture="arm64-v8a",
        total_ram_gb=8.0,
        available_ram_gb=4.0,
        free_disk_gb=10.0,
        reasons=["test"],
    )


def _ios_stub_report() -> DeviceCapabilityReport:
    return DeviceCapabilityReport(
        tier=DeviceTier.IOS_STUB,
        platform=Platform.IOS,
        architecture="arm64-v8a",
        total_ram_gb=8.0,
        available_ram_gb=4.0,
        free_disk_gb=10.0,
        reasons=["iOS capable but no model bundle"],
    )


def _incapable_report() -> DeviceCapabilityReport:
    return DeviceCapabilityReport(
        tier=DeviceTier.INCAPABLE,
        platform=Platform.DESKTOP,
        architecture="x86_64",
        total_ram_gb=4.0,
        available_ram_gb=2.0,
        free_disk_gb=1.0,
        reasons=["running on desktop"],
    )


def _fake_server_manager(*, available=True, health=True):
    mgr = mock.MagicMock()
    mgr.start = (
        mock.AsyncMock(return_value=None)
        if available
        else mock.AsyncMock(
            side_effect=__import__(
                "ciris_adapters.mobile_local_llm.inference_server", fromlist=["InferenceServerError"]
            ).InferenceServerError("boom")
        )
    )
    mgr.stop = mock.AsyncMock(return_value=None)
    mgr.health_check = mock.AsyncMock(return_value=health)
    return mgr


@pytest.mark.asyncio
class TestLifecycle:
    async def test_capable_device_becomes_available(self):
        cfg = MobileLocalLLMConfig()
        mgr = _fake_server_manager(available=True, health=True)
        svc = MobileLocalLLMService(cfg, server_manager=mgr, capability_report=_capable_report())
        await svc.start()
        try:
            # The server comes up in the background (start() never waits on it).
            assert await svc.wait_for_startup(timeout=5.0) is True
            assert svc.available is True
            assert await svc.is_healthy() is True
        finally:
            await svc.stop()
        mgr.start.assert_awaited_once()
        mgr.stop.assert_awaited_once()

    async def test_incapable_device_stays_unavailable(self):
        cfg = MobileLocalLLMConfig()
        mgr = _fake_server_manager()
        svc = MobileLocalLLMService(cfg, server_manager=mgr, capability_report=_incapable_report())
        await svc.start()
        assert svc.available is False
        assert await svc.is_healthy() is False
        mgr.start.assert_not_awaited()
        await svc.stop()

    async def test_disabled_config_skips_start(self):
        cfg = MobileLocalLLMConfig(enabled=False)
        mgr = _fake_server_manager()
        svc = MobileLocalLLMService(cfg, server_manager=mgr, capability_report=_capable_report())
        await svc.start()
        assert svc.available is False
        mgr.start.assert_not_awaited()
        await svc.stop()

    async def test_ios_stub_stays_unavailable(self):
        """iOS stub devices must not try to spawn the inference server."""
        cfg = MobileLocalLLMConfig()
        mgr = _fake_server_manager()
        svc = MobileLocalLLMService(cfg, server_manager=mgr, capability_report=_ios_stub_report())
        await svc.start()
        assert svc.available is False
        assert await svc.is_healthy() is False
        mgr.start.assert_not_awaited()
        await svc.stop()

    async def test_server_start_error_keeps_service_unavailable(self):
        cfg = MobileLocalLLMConfig()
        mgr = _fake_server_manager(available=False)
        svc = MobileLocalLLMService(cfg, server_manager=mgr, capability_report=_capable_report())
        await svc.start()
        assert await svc.wait_for_startup(timeout=5.0) is False
        mgr.start.assert_awaited_once()
        assert svc.available is False
        assert await svc.is_healthy() is False
        await svc.stop()

    async def test_e2b_device_rejects_e4b_variant(self):
        """Mid-range phone config: E2B tier should refuse to load E4B."""
        cfg = MobileLocalLLMConfig(model_variant=ModelVariant.GEMMA_4_E4B)
        mgr = _fake_server_manager()
        svc = MobileLocalLLMService(
            cfg,
            server_manager=mgr,
            capability_report=_capable_report(DeviceTier.CAPABLE_E2B),
        )
        await svc.start()
        assert svc.available is False
        mgr.start.assert_not_awaited()
        await svc.stop()

    async def test_is_healthy_reports_probe_result_without_mutating_state(self):
        """is_healthy() is a pure liveness probe.

        It must not permanently mark the service unavailable after a single
        failed probe — otherwise a transient network/timeout error would
        short-circuit all subsequent probes to False and prevent recovery
        before the adapter's 3-strike health loop even runs.
        """
        cfg = MobileLocalLLMConfig()
        mgr = _fake_server_manager(available=True, health=False)
        svc = MobileLocalLLMService(cfg, server_manager=mgr, capability_report=_capable_report())
        await svc.start()
        await svc.wait_for_startup(timeout=5.0)
        assert svc.available is True
        # A failing probe reports False but leaves _available intact so the
        # next probe can still observe recovery.
        assert await svc.is_healthy() is False
        assert svc.available is True
        # When the server recovers, the next probe must succeed.
        mgr.health_check = mock.AsyncMock(return_value=True)
        assert await svc.is_healthy() is True
        assert svc.available is True
        await svc.stop()


@pytest.mark.asyncio
class TestCallLLMStructured:
    async def test_raises_when_unavailable(self):
        cfg = MobileLocalLLMConfig()
        mgr = _fake_server_manager()
        svc = MobileLocalLLMService(cfg, server_manager=mgr, capability_report=_incapable_report())
        await svc.start()
        with pytest.raises(RuntimeError):
            await svc.call_llm_structured(
                messages=[{"role": "user", "content": "hi"}],
                response_model=_SampleResponse,
            )
        await svc.stop()

    async def test_success_path_returns_parsed_response_and_usage(self):
        cfg = MobileLocalLLMConfig()
        mgr = _fake_server_manager(available=True, health=True)
        svc = MobileLocalLLMService(cfg, server_manager=mgr, capability_report=_capable_report())
        await svc.start()

        parsed = _SampleResponse(answer="ok")

        async def fake_dispatch(**_kwargs):
            return parsed

        with mock.patch.object(svc, "_dispatch_structured", side_effect=fake_dispatch):
            result, usage = await svc.call_llm_structured(
                messages=[{"role": "user", "content": "hello world"}],
                response_model=_SampleResponse,
                max_tokens=128,
            )

        assert result is parsed
        assert usage.tokens_input > 0
        assert usage.tokens_output > 0
        assert usage.cost_cents == 0.0
        assert "mobile-local" in (usage.model_used or "")
        await svc.stop()

    async def test_inference_error_marks_unavailable_and_reraises(self):
        cfg = MobileLocalLLMConfig()
        mgr = _fake_server_manager(available=True, health=True)
        svc = MobileLocalLLMService(cfg, server_manager=mgr, capability_report=_capable_report())
        await svc.start()

        async def boom(**_kwargs):
            raise RuntimeError("inference failure")

        with mock.patch.object(svc, "_dispatch_structured", side_effect=boom):
            with pytest.raises(RuntimeError, match="inference failure"):
                await svc.call_llm_structured(
                    messages=[{"role": "user", "content": "hi"}],
                    response_model=_SampleResponse,
                )
        assert svc.available is False
        await svc.stop()

    async def test_dispatch_reuses_openai_client_and_closes_on_stop(self):
        cfg = MobileLocalLLMConfig()
        mgr = _fake_server_manager(available=True, health=True)
        svc = MobileLocalLLMService(cfg, server_manager=mgr, capability_report=_capable_report())
        await svc.start()

        fake_client = mock.MagicMock()
        fake_client.close = mock.AsyncMock(return_value=None)
        fake_patched = mock.MagicMock()
        fake_patched.chat.completions.create = mock.AsyncMock(return_value=_SampleResponse(answer="ok"))

        with mock.patch("openai.AsyncOpenAI", return_value=fake_client) as client_cls, mock.patch(
            "instructor.from_openai", return_value=fake_patched
        ) as patch_fn:
            await svc._dispatch_structured(
                messages=[{"role": "user", "content": "one"}],
                response_model=_SampleResponse,
                max_tokens=16,
                temperature=0.0,
            )
            await svc._dispatch_structured(
                messages=[{"role": "user", "content": "two"}],
                response_model=_SampleResponse,
                max_tokens=16,
                temperature=0.0,
            )
            assert client_cls.call_count == 1
            assert patch_fn.call_count == 1
            assert fake_patched.chat.completions.create.await_count == 2

        await svc.stop()
        fake_client.close.assert_awaited_once()
        assert svc._openai_client is None  # type: ignore[attr-defined]
        assert svc._patched_client is None  # type: ignore[attr-defined]

    async def test_validation_error_keeps_service_available(self):
        from pydantic import ValidationError

        cfg = MobileLocalLLMConfig()
        mgr = _fake_server_manager(available=True, health=True)
        svc = MobileLocalLLMService(cfg, server_manager=mgr, capability_report=_capable_report())
        await svc.start()

        async def bad_schema(**_kwargs):
            _SampleResponse.model_validate({})

        with mock.patch.object(svc, "_dispatch_structured", side_effect=bad_schema):
            with pytest.raises(ValidationError):
                await svc.call_llm_structured(
                    messages=[{"role": "user", "content": "hi"}],
                    response_model=_SampleResponse,
                )
        assert svc.available is True
        await svc.stop()

    async def test_a_server_that_answers_nonsense_is_asked_again(self):
        """Through the real library, which wraps what went wrong in an exception of its own."""
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        says = [{}]

        class Model(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["content-length"]))
                message = {"role": "assistant", "content": None, **says[0]}
                body = json.dumps(
                    {"id": "x", "object": "chat.completion", "created": 1, "model": "m",
                     "choices": [{"index": 0, "finish_reason": "stop", "message": message}]}
                ).encode()  # fmt: skip
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = HTTPServer(("127.0.0.1", 0), Model)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        cfg = MobileLocalLLMConfig(enabled=True, host="127.0.0.1", port=server.server_port)
        svc = MobileLocalLLMService(cfg, server_manager=_fake_server_manager(available=True, health=True),
                                    capability_report=_capable_report())  # fmt: skip
        await svc.start()

        async def ask():
            return await svc.call_llm_structured([{"role": "user", "content": "hi"}], _SampleResponse)

        def fills_in(form):
            call = {"id": "c", "type": "function", "function": {"name": "_SampleResponse", "arguments": form}}
            return {"tool_calls": [call]}

        for says[0] in ({"content": "just talk"}, fills_in('{"answer": 5}'), fills_in('{"answer"')):
            with pytest.raises(Exception):
                await ask()
            assert svc.available is True, says[0]
        says[0] = fills_in('{"answer": "yes"}')
        assert (await ask())[0].answer == "yes"

        server.shutdown()
        server.server_close()
        with pytest.raises(Exception):
            await ask()
        assert svc.available is False, "a server that is gone is not asked again"
        await svc.stop()

    async def test_uses_real_server_token_usage_when_present(self):
        from types import SimpleNamespace

        cfg = MobileLocalLLMConfig()
        mgr = _fake_server_manager(available=True, health=True)
        svc = MobileLocalLLMService(cfg, server_manager=mgr, capability_report=_capable_report())
        await svc.start()

        parsed = _SampleResponse(answer="ok")
        parsed._raw_response = SimpleNamespace(  # type: ignore[attr-defined]
            usage=SimpleNamespace(prompt_tokens=42, completion_tokens=17)
        )

        async def fake_dispatch(**_kwargs):
            return parsed

        with mock.patch.object(svc, "_dispatch_structured", side_effect=fake_dispatch):
            _, usage = await svc.call_llm_structured(
                messages=[{"role": "user", "content": "hello"}],
                response_model=_SampleResponse,
                max_tokens=1024,
            )

        assert usage.tokens_input == 42
        assert usage.tokens_output == 17
        assert usage.tokens_used == 59
        await svc.stop()


class TestTokenEstimator:
    def test_counts_word_tokens_with_1_3_multiplier(self):
        count = _estimate_input_tokens([{"role": "user", "content": "hello world foo bar"}])
        assert count >= 4

    def test_handles_multimodal_content(self):
        msg = [{"role": "user", "content": [{"type": "text", "text": "hi there friend"}]}]
        # ``MessageDict`` uses ``content: str``, but the implementation is
        # defensive about list content used by multimodal callers. We cast via
        # ``Any`` here.
        count = _estimate_input_tokens(msg)  # type: ignore[arg-type]
        assert count >= 3

    def test_returns_at_least_one(self):
        assert _estimate_input_tokens([]) == 1
