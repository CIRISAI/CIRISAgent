"""The agent's startup never waits on the on-device inference server.

Adapter start gates the agent reaching WORK (the runtime's "Load Saved
Adapters" init step awaits ``adapter.start()`` inside
``RuntimeAdapterManager.load_adapter``). A debug build on a phone sat on
"Waiting for agent..." for 27 s because ``start()`` awaited the server's
``ready_timeout_seconds`` (30 s) poll against a server that never came up.

Each test here bounds ``start()`` with a short ``asyncio.wait_for`` so that
the old blocking code fails the test instead of hanging it.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from typing import Any, List, Tuple, Type
from unittest import mock

import pytest
from pydantic import BaseModel

from ciris_adapters.mobile_local_llm.adapter import MobileLocalLLMAdapter
from ciris_adapters.mobile_local_llm.capability import DeviceCapabilityReport
from ciris_adapters.mobile_local_llm.config import DeviceTier, MobileLocalLLMConfig, Platform
from ciris_adapters.mobile_local_llm.inference_server import InferenceServerManager
from ciris_adapters.mobile_local_llm.service import MobileLocalLLMService
from ciris_engine.logic.buses.llm_bus import DistributionStrategy, LLMBus
from ciris_engine.logic.registries.base import Priority, ServiceRegistry
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.runtime.resources import ResourceUsage
from ciris_engine.schemas.types import JSONDict

_BUS_MESSAGES: List[JSONDict] = [{"role": "user", "content": "q"}]

# Generous against CI jitter, far below the 30 s the old code waited.
START_BUDGET_S = 1.0


class _Answer(BaseModel):
    answer: str


def _capable_report() -> DeviceCapabilityReport:
    return DeviceCapabilityReport(
        tier=DeviceTier.CAPABLE_E2B,
        platform=Platform.ANDROID,
        architecture="arm64-v8a",
        total_ram_gb=8.0,
        available_ram_gb=4.0,
        free_disk_gb=10.0,
        reasons=["test"],
    )


class _SlowServer:
    """Stands in for InferenceServerManager: start() returns once `ready` is set."""

    def __init__(self) -> None:
        self.ready = asyncio.Event()
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        await self.ready.wait()
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def health_check(self) -> bool:
        return self.started and not self.stopped


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
    return port


@pytest.mark.asyncio
async def test_adapter_start_returns_promptly_when_the_server_takes_30s() -> None:
    cfg = MobileLocalLLMConfig(ready_timeout_seconds=30.0)
    adapter = MobileLocalLLMAdapter(runtime=None, adapter_config=cfg)
    server = _SlowServer()  # never set ready: the server would take the full 30 s
    adapter.llm_service._server = server  # type: ignore[assignment]

    with mock.patch(
        "ciris_adapters.mobile_local_llm.adapter.probe_device_capability", return_value=_capable_report()
    ), mock.patch("ciris_adapters.mobile_local_llm.service.probe_device_capability", return_value=_capable_report()):
        began = time.monotonic()
        await asyncio.wait_for(adapter.start(), timeout=START_BUDGET_S)
        elapsed = time.monotonic() - began

    try:
        assert elapsed < START_BUDGET_S
        assert adapter.llm_service.starting is True
        assert adapter.llm_service.available is False
        assert await adapter.llm_service.is_healthy() is False
        assert adapter.get_status().error == "local_inference_starting"
    finally:
        await adapter.stop()
    assert adapter.llm_service.starting is False


@pytest.mark.asyncio
async def test_a_call_before_readiness_waits_then_succeeds() -> None:
    cfg = MobileLocalLLMConfig(ready_timeout_seconds=30.0)
    server = _SlowServer()
    svc = MobileLocalLLMService(cfg, server_manager=server, capability_report=_capable_report())  # type: ignore[arg-type]
    await asyncio.wait_for(svc.start(), timeout=START_BUDGET_S)

    dispatched_when_ready: List[bool] = []

    async def fake_dispatch(**_kwargs: Any) -> BaseModel:
        dispatched_when_ready.append(server.started)
        return _Answer(answer="ok")

    try:
        with mock.patch.object(svc, "_dispatch_structured", side_effect=fake_dispatch):
            call = asyncio.create_task(
                svc.call_llm_structured(messages=[{"role": "user", "content": "hi"}], response_model=_Answer)
            )
            await asyncio.sleep(0.2)
            assert not call.done(), "the call must wait for the server, not fail while it is starting"

            server.ready.set()
            result, usage = await asyncio.wait_for(call, timeout=5.0)

        assert isinstance(result, _Answer) and result.answer == "ok"
        assert usage.tokens_used > 0
        assert dispatched_when_ready == [True], "nothing may reach the server before it is ready"
        assert svc.available is True
    finally:
        await svc.stop()


class _Fallback:
    """A hosted provider below the on-device one."""

    service_name = "hosted"

    def __init__(self) -> None:
        self.calls = 0

    async def call_llm_structured(
        self, messages: List[Any], response_model: Type[BaseModel], max_tokens: int = 1024, **_: Any
    ) -> Tuple[BaseModel, ResourceUsage]:
        self.calls += 1
        return _Answer(answer="hosted"), ResourceUsage(tokens_used=1, model_used="hosted")

    def get_capabilities(self) -> Any:
        class Caps:
            supports_operation_list = ["call_llm_structured"]

        return Caps()


class _Clock:
    def timestamp(self) -> float:
        return time.time()

    def now(self) -> Any:
        from datetime import datetime, timezone

        return datetime.now(timezone.utc)


@pytest.mark.asyncio
async def test_a_never_ready_server_leaves_the_service_unhealthy_and_the_call_fails_over(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The real manager, attached (no server_binary) to a loopback port where
    # nothing listens: exactly the phone's boot after setup.
    cfg = MobileLocalLLMConfig(port=_free_port(), ready_timeout_seconds=1.5)
    svc = MobileLocalLLMService(cfg, server_manager=InferenceServerManager(cfg), capability_report=_capable_report())

    began = time.monotonic()
    await asyncio.wait_for(svc.start(), timeout=START_BUDGET_S)
    assert time.monotonic() - began < START_BUDGET_S

    registry = ServiceRegistry()
    registry.register_service(
        service_type=ServiceType.LLM,
        provider=svc,
        priority=Priority.HIGH,
        capabilities=["call_llm_structured"],
        metadata={"provider": "mobile_local"},
    )
    fallback = _Fallback()
    registry.register_service(
        service_type=ServiceType.LLM,
        provider=fallback,
        priority=Priority.NORMAL,
        capabilities=["call_llm_structured"],
        metadata={"provider": "hosted"},
    )
    bus = LLMBus(
        service_registry=registry,
        time_service=_Clock(),  # type: ignore[arg-type]
        distribution_strategy=DistributionStrategy.ROUND_ROBIN,
    )

    try:
        with caplog.at_level(logging.ERROR, logger="ciris_adapters.mobile_local_llm.service"):
            # Arrives while the server is still "starting": the on-device
            # provider waits out its ready timeout, then fails like any
            # unavailable provider and the bus moves to the next one.
            result, _ = await asyncio.wait_for(
                bus.call_llm_structured(messages=_BUS_MESSAGES, response_model=_Answer, handler_name="test"),
                timeout=10.0,
            )
            # The call's wait is capped at ready_timeout_seconds; the start's
            # own deadline can trail it by one probe. Let it finish.
            assert await asyncio.wait_for(svc.wait_for_startup(), timeout=10.0) is False

        assert isinstance(result, _Answer) and result.answer == "hosted"
        assert fallback.calls == 1
        assert svc.starting is False
        assert svc.available is False
        assert await svc.is_healthy() is False
        assert svc.get_status().is_healthy is False

        errors = [
            r for r in caplog.records if r.levelno >= logging.ERROR and r.name.endswith("mobile_local_llm.service")
        ]
        assert len(errors) == 1, [r.getMessage() for r in errors]
        message = errors[0].getMessage()
        assert "did not become ready" in message
        assert cfg.health_url() in message, "the ERROR must say what was not answering"

        # A later call fails at once through the same not-available path.
        with pytest.raises(RuntimeError, match="not available"):
            await asyncio.wait_for(
                svc.call_llm_structured(messages=[{"role": "user", "content": "q"}], response_model=_Answer),
                timeout=START_BUDGET_S,
            )
    finally:
        await svc.stop()
