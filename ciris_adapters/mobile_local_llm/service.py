"""
LLM service backed by a local on-device inference server.

This service implements :class:`LLMServiceProtocol` so that the CIRIS
``LLMBus`` can route structured inference calls to it just like any other
provider. It talks to an OpenAI-compatible HTTP server that the
:class:`InferenceServerManager` either spawns or attaches to. When the
device is not capable enough (per the Gemma 4 guidance) the service stays
healthy=False so the bus falls back to a hosted LLM provider.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple, Type, cast

from pydantic import BaseModel, ValidationError

from ciris_engine.logic.services.base_service import BaseService
from ciris_engine.protocols.services import LLMService as LLMServiceProtocol
from ciris_engine.protocols.services.runtime.llm import MessageDict
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.runtime.resources import ResourceUsage
from ciris_engine.schemas.services.core import ServiceCapabilities, ServiceStatus

from .capability import DeviceCapabilityReport, probe_device_capability
from .config import MobileLocalLLMConfig
from .inference_server import InferenceServerError, InferenceServerManager

logger = logging.getLogger(__name__)


class MobileLocalLLMService(BaseService, LLMServiceProtocol):
    """Structured LLM provider backed by a local on-device server.

    Why subclass :class:`BaseService`? We get consistent metrics, health
    bookkeeping, and ``get_status()`` implementation for free, matching the
    production LLM service and the mock LLM service.
    """

    def __init__(
        self,
        config: MobileLocalLLMConfig,
        *,
        server_manager: Optional[InferenceServerManager] = None,
        capability_report: Optional[DeviceCapabilityReport] = None,
    ) -> None:
        super().__init__(service_name="MobileLocalLLMService", version="1.0.0")
        self._config = config
        self._server = server_manager or InferenceServerManager(config)
        self._capability: Optional[DeviceCapabilityReport] = capability_report
        self._available = False  # flips to True once server is up and variant is supported
        self._started_at: Optional[float] = None
        # Background task that brings the inference server up. start() never
        # awaits it: adapter start gates the agent reaching WORK, and the
        # server may take ready_timeout_seconds (or never come up at all).
        self._startup_task: Optional[asyncio.Task[None]] = None
        self._openai_client: Optional[Any] = None
        self._patched_client: Optional[Any] = None

        # Rollup metrics (reported via get_metrics()).
        self._total_requests = 0
        self._total_errors = 0
        self._total_input_tokens = 0
        self._total_output_tokens = 0

    # ------------------------------------------------------------------
    # BaseService wiring
    # ------------------------------------------------------------------

    def get_service_type(self) -> ServiceType:
        return ServiceType.LLM

    def _get_actions(self) -> List[str]:
        return ["call_llm_structured"]

    def _check_dependencies(self) -> bool:
        # The only hard dependency is the inference server process; everything
        # else is probed lazily during start().
        return True

    def _collect_custom_metrics(self) -> Dict[str, float]:
        return {
            "total_requests": float(self._total_requests),
            "total_errors": float(self._total_errors),
            "total_input_tokens": float(self._total_input_tokens),
            "total_output_tokens": float(self._total_output_tokens),
            "available": 1.0 if self._available else 0.0,
        }

    # ------------------------------------------------------------------
    # Capability / configuration
    # ------------------------------------------------------------------

    @property
    def capability_report(self) -> Optional[DeviceCapabilityReport]:
        return self._capability

    def set_capability_report(self, report: DeviceCapabilityReport) -> None:
        """Supply a pre-computed capability report so start() does not re-probe."""
        self._capability = report

    @property
    def config(self) -> MobileLocalLLMConfig:
        return self._config

    @property
    def available(self) -> bool:
        """True when the local server is running and handling requests."""
        return self._available

    @property
    def starting(self) -> bool:
        """True while the inference server is still being brought up in the background."""
        return self._startup_task is not None and not self._startup_task.done()

    async def wait_for_startup(self, timeout: Optional[float] = None) -> bool:
        """Wait for the background server start to finish; return :attr:`available`.

        Never raises and never cancels the start: a timeout only ends this
        wait. Returns at once when no start is in progress.
        """
        task = self._startup_task
        if task is not None and not task.done():
            await asyncio.wait({task}, timeout=timeout)
        return self._available

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Probe device capability and start the server in the background.

        This never raises on capability failure — it just stays unavailable.
        That keeps the adapter safe to load on every device: weak phones
        silently fall back to the hosted LLM bus provider.

        It also never waits for the inference server. The server is brought
        up by a background task; until it is ready the service is unhealthy,
        and a call that arrives meanwhile waits for readiness (see
        :meth:`call_llm_structured`). A server that never becomes ready logs
        one ERROR and leaves the service unavailable.
        """
        await super().start()
        self._started_at = time.time()

        if not self._config.enabled:
            logger.info("MobileLocalLLM: adapter disabled by config; staying unavailable")
            return

        if self._capability is None:
            self._capability = probe_device_capability(self._config)

        logger.info("MobileLocalLLM capability probe: %s", self._capability.summary())
        for reason in self._capability.reasons:
            logger.info("MobileLocalLLM capability reason: %s", reason)

        if not self._capability.capable:
            logger.warning(
                "MobileLocalLLM: device not capable of local Gemma 4 inference; "
                "the LLM bus will use hosted providers instead."
            )
            return

        if not self._capability.can_run(self._config.model_variant):
            logger.warning(
                "MobileLocalLLM: device tier %s cannot safely run %s; staying unavailable",
                self._capability.tier.value,
                self._config.model_variant.value,
            )
            return

        logger.info(
            "MobileLocalLLM: starting local inference server in the background (ready timeout %.1fs)",
            self._config.ready_timeout_seconds,
        )
        self._startup_task = asyncio.create_task(
            self._start_server(self._capability), name="mobile-local-llm-server-start"
        )

    async def _start_server(self, capability: DeviceCapabilityReport) -> None:
        """Bring the inference server up; flip to available only once it answers."""
        try:
            await self._server.start()
        except InferenceServerError as exc:
            logger.error("MobileLocalLLM: failed to start local inference server: %s", exc)
            self._available = False
            return
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("MobileLocalLLM: unexpected error starting server: %s", exc)
            self._available = False
            return

        self._available = True
        logger.info(
            "MobileLocalLLM ready: variant=%s tier=%s endpoint=%s",
            self._config.model_variant.value,
            capability.tier.value,
            self._config.base_url(),
        )

    async def stop(self) -> None:
        """Tear down the local server, close the HTTP client, and mark unavailable."""
        self._available = False
        task = self._startup_task
        self._startup_task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self._close_client()
        try:
            await self._server.stop()
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("MobileLocalLLM: error stopping inference server: %s", exc)
        await super().stop()

    async def _close_client(self) -> None:
        """Close the cached AsyncOpenAI client if one was created."""
        client = self._openai_client
        self._openai_client = None
        self._patched_client = None
        if client is None:
            return
        close_fn = getattr(client, "close", None)
        if close_fn is None:
            return
        try:
            result = close_fn()
            if hasattr(result, "__await__"):
                await result
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("MobileLocalLLM: error closing OpenAI client: %s", exc)

    # ------------------------------------------------------------------
    # Health / status
    # ------------------------------------------------------------------

    async def is_healthy(self) -> bool:
        """Healthy only when we are available AND the server responds.

        This is a *liveness* probe and must be idempotent — it never mutates
        ``self._available``. Doing so would short-circuit the next probe at
        the top of this method and permanently hide a recovered server from
        the LLM bus, which contradicts the adapter's "recover after failures"
        semantics. Sustained failures are handled by the adapter's health
        loop, which tracks consecutive failures and calls ``stop()`` (the
        authoritative place that flips ``_available = False``).
        """
        if not self._available:
            return False
        try:
            ok = await self._server.health_check()
        except Exception:  # pragma: no cover - defensive
            ok = False
        return ok

    def get_capabilities(self) -> ServiceCapabilities:
        return ServiceCapabilities(
            service_name="MobileLocalLLMService",
            actions=["call_llm_structured"],
            version="1.0.0",
        )

    def get_status(self) -> ServiceStatus:
        uptime = time.time() - self._started_at if self._started_at else 0.0
        return ServiceStatus(
            service_name="MobileLocalLLMService",
            service_type="llm",
            is_healthy=self._available,
            uptime_seconds=uptime,
        )

    async def get_metrics(self) -> Dict[str, float]:
        """v1.4.3-compliant LLM metrics."""
        uptime = time.time() - self._started_at if self._started_at else 0.0
        total_tokens = self._total_input_tokens + self._total_output_tokens
        return {
            "uptime_seconds": uptime,
            "request_count": float(self._total_requests),
            "error_count": float(self._total_errors),
            "error_rate": self._total_errors / max(1, self._total_requests),
            "llm_requests_total": float(self._total_requests),
            "llm_tokens_input": float(self._total_input_tokens),
            "llm_tokens_output": float(self._total_output_tokens),
            "llm_tokens_total": float(total_tokens),
            # Local inference has no cloud cost; carbon/energy are left to
            # the on-device telemetry collector which knows the actual SoC.
            "llm_cost_cents": 0.0,
            "llm_errors_total": float(self._total_errors),
            "llm_uptime_seconds": uptime,
            "local_inference_available": 1.0 if self._available else 0.0,
        }

    # ------------------------------------------------------------------
    # LLM protocol
    # ------------------------------------------------------------------

    async def call_llm_structured(
        self,
        messages: List[MessageDict],
        response_model: Type[BaseModel],
        max_tokens: int = 1024,
        temperature: float = 0.0,
        thought_id: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> Tuple[BaseModel, ResourceUsage]:
        """Run a structured LLM call against the on-device server.

        Uses ``instructor`` + an OpenAI-compatible ``AsyncOpenAI`` client so
        that the rest of CIRIS does not have to care where the model lives.
        """
        if not self._available and self.starting:
            # A call that arrives while the server is still coming up waits
            # for it, bounded by the same ready timeout the server start uses.
            await self.wait_for_startup(timeout=self._config.ready_timeout_seconds)
        if not self._available:
            raise RuntimeError("MobileLocalLLMService is not available; LLM bus should route to the next provider")

        self._total_requests += 1
        try:
            parsed = await self._dispatch_structured(
                messages=messages,
                response_model=response_model,
                max_tokens=max_tokens,
                temperature=temperature,
            )
        except Exception as error:
            self._total_errors += 1
            # An answer that doesn't fit the form comes from a server that is alive: the next call may ask it again.
            # Anything else makes the server suspect; drop to unavailable and let the bus go on to the next provider.
            if not _is_about_the_answer(error):
                self._available = False
            raise

        # Prefer actual token counts reported by the inference server when
        # instructor attaches `_raw_response.usage`; fall back to a rough
        # heuristic when the server omits usage telemetry.
        input_tokens, output_tokens = _extract_token_usage(parsed, messages, max_tokens)
        self._total_input_tokens += input_tokens
        self._total_output_tokens += output_tokens

        usage = ResourceUsage(
            tokens_used=input_tokens + output_tokens,
            tokens_input=input_tokens,
            tokens_output=output_tokens,
            cost_cents=0.0,  # local inference is free at the billing layer
            energy_kwh=_estimate_energy_kwh(input_tokens + output_tokens),
            carbon_grams=_estimate_carbon_grams(input_tokens + output_tokens),
            model_used=f"{self._config.model_variant.value} (mobile-local)",
        )
        return parsed, usage

    def _get_patched_client(self) -> Any:
        """Return a cached instructor-patched AsyncOpenAI client.

        Lazily imports ``openai`` and ``instructor`` so devices that never load
        this adapter do not pay the import cost, and reuses the underlying
        connection pool across calls until :meth:`stop` closes it.
        """
        if self._patched_client is not None:
            return self._patched_client

        try:
            import instructor  # type: ignore[import-not-found]
            from openai import AsyncOpenAI  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - dependency guard
            raise RuntimeError("MobileLocalLLMService requires the 'openai' and 'instructor' packages") from exc

        client = AsyncOpenAI(
            base_url=self._config.base_url(),
            api_key="local",  # loopback server ignores the token
            timeout=self._config.request_timeout_seconds,
            # No SDK retries: its default (2) re-sent a timed-out request to a
            # one-slot local server, tripling the wait (#1186). instructor's
            # default here is a single attempt.
            max_retries=0,
        )
        # from_openai, not patch: since instructor 1.17 patch() returns the bare
        # AsyncOpenAI type, which has no response_model (#1383). from_openai has
        # existed since instructor 1.0, so Android's 1.2.6 pin has it too.
        self._openai_client = client
        self._patched_client = instructor.from_openai(client)
        return self._patched_client

    async def _dispatch_structured(
        self,
        *,
        messages: List[MessageDict],
        response_model: Type[BaseModel],
        max_tokens: int,
        temperature: float,
    ) -> BaseModel:
        """Actually call the on-device OpenAI-compatible server."""
        patched = self._get_patched_client()

        response = await patched.chat.completions.create(
            model=self._config.model_variant.value,
            messages=cast(Any, list(messages)),
            response_model=response_model,
            max_tokens=max_tokens,
            temperature=temperature,
        )
        # instructor returns the response_model instance
        result: BaseModel = response
        return result


# ---------------------------------------------------------------------------
# Small helpers (kept module-level to simplify testing)
# ---------------------------------------------------------------------------


def _is_about_the_answer(error: Optional[BaseException]) -> bool:
    """Whether the model answered, and only the answer was of no use.

    ``instructor`` hands on an exception of its own, with what went wrong as its cause: something about the answer, or
    one of ``openai``'s, which means that the server gave none.
    """
    chain: List[BaseException] = []
    while error is not None:
        chain.append(error)
        error = error.__cause__ or error.__context__
    raised_by = {type(e).__module__.partition(".")[0] for e in chain}
    unusable = any(isinstance(e, (ValidationError, json.JSONDecodeError)) for e in chain)
    return "openai" not in raised_by and (unusable or "instructor" in raised_by)


def _extract_token_usage(
    parsed: BaseModel,
    messages: List[MessageDict],
    max_tokens: int,
) -> Tuple[int, int]:
    """Read real prompt/completion token counts from instructor's raw response when present."""
    raw = getattr(parsed, "_raw_response", None)
    usage = getattr(raw, "usage", None) if raw is not None else None
    prompt_tokens = getattr(usage, "prompt_tokens", None) if usage is not None else None
    completion_tokens = getattr(usage, "completion_tokens", None) if usage is not None else None
    if (
        isinstance(prompt_tokens, int)
        and isinstance(completion_tokens, int)
        and prompt_tokens >= 0
        and completion_tokens >= 0
    ):
        return prompt_tokens, completion_tokens
    return _estimate_input_tokens(messages), max(1, max_tokens // 4)


def _estimate_input_tokens(messages: List[MessageDict]) -> int:
    """Rough ~1.3 tokens / word heuristic, matching MockLLMService."""
    words = 0
    for msg in messages:
        content: Any = msg.get("content", "")
        if isinstance(content, str):
            words += len(content.split())
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    words += len(str(block.get("text", "")).split())
    return max(1, int(words * 1.3))


def _estimate_energy_kwh(total_tokens: int) -> float:
    # Mobile SoC inference is more efficient than datacenter inference per
    # token; ~0.00002 kWh/1k tokens is a reasonable Gemma-4-E2B estimate.
    return total_tokens * 0.00002 / 1000.0


def _estimate_carbon_grams(total_tokens: int) -> float:
    # Using the same on-device factor; callers can refine with the real
    # grid intensity reported by the mobile telemetry collector.
    return _estimate_energy_kwh(total_tokens) * 500.0


__all__ = ["MobileLocalLLMService"]
