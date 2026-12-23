"""The mock LLM service: the agent's normal LLM client, pointed at the mock LLM server (CIRISAgent#1351)."""

import asyncio
import logging
from typing import Any, Dict, Optional

from ciris_engine.logic.services.runtime.llm_service.service import OpenAICompatibleClient, runtime_provider_config
from ciris_engine.logic.utils.mock_llm_guard import MOCK_MODEL_NAME, mark_mock_llm_active
from ciris_engine.schemas.services.llm import LLMRequestMetadata, RetryState

from .schemas import MockLLMConfig
from .server import MockLLMServer

logger = logging.getLogger(__name__)

#: The address until ``start``: the discard port, where nothing listens, so a call made too early fails at once.
_NOT_STARTED = "http://127.0.0.1:9/v1"


class MockLLMService(OpenAICompatibleClient):
    """The agent's normal LLM client, talking to the mock LLM server (``server.py``).

    None of the client is replaced. This class starts the server, unless ``MOCK_LLM_URL`` names one that is already
    running, and tells it which task each call belongs to.
    """

    serves_mock_llm = True

    def __init__(self) -> None:
        # CIRISAgent#1244: any process that constructs the mock LLM must never
        # ship a trace off-node. One-way latch, read by the trace-export guard.
        mark_mock_llm_active("MockLLMService")
        self._mock_config = MockLLMConfig.from_env()
        self._server: Optional[MockLLMServer] = None
        super().__init__(
            config=runtime_provider_config("mock", self._mock_config.url or _NOT_STARTED, MOCK_MODEL_NAME, "mock"),
            service_name="MockLLMService",
        )

    async def _on_start(self) -> None:
        if self._mock_config.url is None:
            self._server = MockLLMServer(self._mock_config)
            self._server.start()
            self.update_base_url(self._server.base_url)
        logger.info("[MOCK_LLM] answering from %s", self.openai_config.base_url)
        await super()._on_start()

    async def _on_stop(self) -> None:
        await super()._on_stop()
        if self._server is not None:
            await asyncio.to_thread(self._server.stop)
            self._server = None

    def _build_extra_kwargs(
        self, task_id: Optional[str], thought_id: Optional[str], resp_model_name: str, retry_state: RetryState
    ) -> Dict[str, Any]:
        """The client's own extras, and the task's id in the field the CIRIS proxy gets its hash in.

        A conscience call carries nothing of the user's message, so this is how the server knows which task's test
        directives apply to it (``directives.py``). The prompt stays the one a live run sends.
        """
        extra_kwargs = super()._build_extra_kwargs(task_id, thought_id, resp_model_name, retry_state)
        if task_id:
            metadata = LLMRequestMetadata(interaction_id=task_id)
            extra_kwargs["extra_body"]["metadata"] = metadata.model_dump(exclude_none=True)
        return extra_kwargs
