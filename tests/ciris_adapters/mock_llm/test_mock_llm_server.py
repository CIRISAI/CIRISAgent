"""The mock LLM server, called by the agent's normal LLM client (CIRISAgent#1351).

The scripts themselves are covered beside this file. These tests cover what the server is for: a mock run goes through
the client, the wire format, the second ask and the error handling of a live run, and sends the prompt a live run sends.
"""

import json
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, List

import httpx
import pytest

from ciris_adapters.mock_llm.responses import _RESPONSE_MAP, create_response
from ciris_adapters.mock_llm.schemas import MockLLMConfig
from ciris_adapters.mock_llm.server import MockLLMServer, Question, scripted_answer
from ciris_adapters.mock_llm.service import MockLLMService
from ciris_engine.logic.services.runtime.llm_service.service import OpenAICompatibleClient, runtime_provider_config
from ciris_engine.logic.utils import mock_llm_guard
from ciris_engine.schemas.conscience.shards import VoiceResult
from ciris_engine.schemas.dma.results import ASPDMALLMResult

REPO = Path(__file__).resolve().parents[3]

#: An action-selection prompt: a system message, then the user's words as the engine quotes them.
PROMPT = [
    {"role": "system", "content": "You are Ally."},
    {
        "role": "user",
        "content": "Your task is to determine the single most appropriate HANDLER ACTION\n"
        'Original Thought: "@alice (ID: u1): $speak Good morning"\n',
    },
]


@contextmanager
def _serving(answer: Callable[[Question], str] = scripted_answer, **settings: Any) -> Iterator[MockLLMServer]:
    server = MockLLMServer(MockLLMConfig(**settings), answer=answer)
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture(scope="module")
def server() -> Iterator[MockLLMServer]:
    with _serving() as running:
        yield running


def _normal_client(server: MockLLMServer, mode: str = "JSON") -> OpenAICompatibleClient:
    """The client an agent builds for a provider a person set up."""
    config = runtime_provider_config("openai_compatible", server.base_url, "any-model", "any-key")
    config.instructor_mode = mode
    return OpenAICompatibleClient(config=config)


def _post(server: MockLLMServer, **request: Any) -> httpx.Response:
    return httpx.post(f"{server.base_url}/chat/completions", json=request, trust_env=False)


def _recorded(file: Path) -> List[dict]:
    return [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines()]


# --- what comes back --------------------------------------------------------


@pytest.mark.parametrize("model", list(_RESPONSE_MAP), ids=lambda m: m.__name__)
async def test_every_scripted_answer_arrives_as_the_script_wrote_it(
    server: MockLLMServer, monkeypatch: pytest.MonkeyPatch, model: Any
) -> None:
    monkeypatch.setenv("MOCK_LLM_URL", server.base_url)
    service = MockLLMService()
    await service.start()
    try:
        answer, usage = await service.call_llm_structured(PROMPT, model, task_id="task-1", thought_id="th-1")
    finally:
        await service.stop()
    assert answer.model_dump() == create_response(model, messages=PROMPT).model_dump()
    assert usage.model_used == mock_llm_guard.MOCK_MODEL_NAME and usage.tokens_input > 0 and usage.tokens_output > 0


async def test_an_answer_that_does_not_fit_is_asked_for_again(tmp_path: Path) -> None:
    answers = iter(['{"selected_action": "no such action"}'])
    record = tmp_path / "calls.jsonl"
    with _serving(lambda q: next(answers, None) or scripted_answer(q), record_file=record) as server:
        answer, _ = await _normal_client(server).call_llm_structured(PROMPT, ASPDMALLMResult)
    assert answer.speak_content == "Good morning"
    first, second = _recorded(record)
    assert len(second["request"]["messages"]) > len(first["request"]["messages"]), "the second ask says what was wrong"


async def test_a_failing_server_reaches_the_circuit_breaker() -> None:
    with _serving(failure_rate=1.0) as server:
        client = _normal_client(server)
        with pytest.raises(RuntimeError, match="503"):
            await client.call_llm_structured(PROMPT, ASPDMALLMResult)
    assert client.circuit_breaker.consecutive_failures == 1


# --- what is sent -----------------------------------------------------------


async def test_a_mock_call_sends_what_a_live_call_sends(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    record = tmp_path / "calls.jsonl"
    with _serving(record_file=record) as server:
        monkeypatch.setenv("MOCK_LLM_URL", server.base_url)
        for client in (MockLLMService(), _normal_client(server)):
            await client.call_llm_structured(PROMPT, ASPDMALLMResult, task_id="task-1", thought_id="th-1")
    mock, live = (entry["request"] for entry in _recorded(record))
    assert mock.pop("metadata") == {"interaction_id": "task-1"}
    assert (mock.pop("model"), live.pop("model")) == ("mock-model", "any-model")
    assert mock == live
    assert '"title": "ASPDMALLMResult"' in mock["messages"][0]["content"], "recorded as sent, schema included"


def _with_picture(prompt: List[dict]) -> List[dict]:
    picture = {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGVsbG8="}}
    return [prompt[0], {"role": "user", "content": [{"type": "text", "text": prompt[1]["content"]}, picture]}]


@pytest.mark.parametrize("prompt", [PROMPT, _with_picture(PROMPT)], ids=["text", "picture"])
@pytest.mark.parametrize("mode", ["JSON", "MD_JSON", "JSON_SCHEMA", "TOOLS"])
async def test_the_scripts_get_the_prompt_without_the_schema(mode: str, prompt: List[dict]) -> None:
    """Wherever the client library puts the schema. The scripts search the prompt, and field descriptions would match."""
    asked: List[Question] = []

    def answer(question: Question) -> str:
        asked.append(question)
        return scripted_answer(question)

    with _serving(answer) as server:
        result, _ = await _normal_client(server, mode).call_llm_structured(prompt, ASPDMALLMResult)
    assert result.speak_content == "Good morning"
    assert asked[0].schema == "ASPDMALLMResult"
    assert asked[0].messages[0]["content"].startswith("You are Ally.")
    assert "properties" not in json.dumps(asked[0].messages)


async def test_a_proxy_in_the_environment_gets_no_prompt(
    server: MockLLMServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    answer, _ = await _normal_client(server).call_llm_structured(PROMPT, ASPDMALLMResult)
    assert answer.speak_content == "Good morning"


# --- the server by itself ---------------------------------------------------


def test_it_answers_what_a_setup_check_asks(server: MockLLMServer) -> None:
    models = httpx.get(f"{server.base_url}/models", trust_env=False).json()
    assert [model["id"] for model in models["data"]] == ["mock-model"]
    reply = _post(server, model="any", messages=[{"role": "user", "content": "Hi"}], max_tokens=1).json()
    assert reply["choices"][0]["message"]["content"] == "[MOCK LLM] OK"


@pytest.mark.parametrize(
    "request_body, reason",
    [
        ({"messages": []}, "messages"),
        ({"messages": PROMPT, "stream": True}, "does not stream"),
        ({"messages": PROMPT, "response_format": {"type": "json_object"}}, "no system message holds a schema"),
        ({"messages": PROMPT, "tools": [{"function": {"name": "Unheard"}}]}, "no scripted answer for 'Unheard'"),
    ],
)
def test_it_refuses_what_it_cannot_answer(server: MockLLMServer, request_body: dict, reason: str) -> None:
    """Loudly: an invented answer would pass for a scripted one."""
    reply = _post(server, **request_body)
    assert reply.status_code == 400 and reason in reply.json()["error"]["message"]


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_an_unknown_path_is_refused_without_being_repeated(server: MockLLMServer, method: str) -> None:
    """What the caller sent as a path is not in the answer (SonarCloud pythonsecurity:S5131)."""
    sent = "/nowhere/<script>alert(1)</script>"
    reply = httpx.request(method, f"{server.base_url}{sent}", json={"messages": PROMPT}, trust_env=False)
    assert reply.status_code == 404
    assert reply.json()["error"]["message"].startswith("no such path")
    assert "script" not in reply.text and "nowhere" not in reply.text


def test_failures_are_evenly_spaced() -> None:
    with _serving(failure_rate=0.5) as server:
        assert [_post(server, messages=PROMPT).status_code for _ in range(4)] == [200, 503, 200, 503]


def test_a_broken_script_is_an_error_that_does_not_quote_the_prompt() -> None:
    def answer(question: Question) -> str:
        raise ValueError(question.messages[1]["content"])

    with _serving(answer) as server:
        reply = _post(server, messages=PROMPT)
    assert reply.status_code == 500 and "Good morning" not in reply.text


def test_a_recording_that_cannot_be_written_stops_the_start(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        MockLLMServer(MockLLMConfig(record_file=tmp_path / "no such folder" / "calls.jsonl"))


def test_it_runs_without_the_agent() -> None:
    command = [sys.executable, "-m", "ciris_adapters.mock_llm"]
    with subprocess.Popen(command, cwd=REPO, stdout=subprocess.PIPE, text=True) as process:
        try:
            assert process.stdout is not None
            url = process.stdout.readline().strip()
            assert httpx.get(f"{url}/models", trust_env=False).status_code == 200
        finally:
            process.terminate()


# --- mock mode --------------------------------------------------------------


async def test_an_agent_set_up_with_the_servers_address_counts_as_a_mock_run(
    server: MockLLMServer, real_llm_mode: None
) -> None:
    """No flag says so: the answer does, and no trace may leave the node after it (#1244)."""
    client = _normal_client(server)
    assert not mock_llm_guard.is_mock_llm_active()
    await client.call_llm_structured(PROMPT, VoiceResult)
    assert mock_llm_guard.is_mock_llm_active()


def test_mock_mode_allows_only_the_mocks_own_client(server: MockLLMServer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["main.py", "--mock-llm"])
    MockLLMService()
    with pytest.raises(RuntimeError, match="mock LLM is enabled"):
        _normal_client(server)
