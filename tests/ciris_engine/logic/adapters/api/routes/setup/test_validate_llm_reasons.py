"""validate-llm answers one reason id per remedy, within a bound, and never repeats the key (CIRISClient#600)."""

import asyncio
import json
import logging

import httpx
import pytest

from ciris_engine.logic.adapters.api.routes.setup import llm_validation as v
from ciris_engine.logic.adapters.api.routes.setup.models import LLMValidationReason as R
from ciris_engine.logic.adapters.api.routes.setup.models import LLMValidationRequest

KEY = "sk-very-secret-key-0123456789"


def _request(**kw) -> LLMValidationRequest:
    base = {"provider": "openrouter", "api_key": KEY, "model": "some/model"}
    return LLMValidationRequest(**{**base, **kw})


@pytest.fixture
def mock_off(monkeypatch):
    monkeypatch.setattr(v, "is_mock_llm_active", lambda: False)


@pytest.fixture
def provider(monkeypatch, mock_off):
    """Answer every provider call with one HTTP status and body, through the real openai client."""
    import openai

    calls = []
    real = openai.AsyncOpenAI

    def answer(status: int, body):
        def handler(request):
            calls.append(request)
            return httpx.Response(status, json=body, request=request)

        def client(**kw):
            return real(**kw, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))

        monkeypatch.setattr(openai, "AsyncOpenAI", client)
        return calls

    return answer


OK_BODY = {
    "id": "x",
    "object": "chat.completion",
    "created": 1,
    "model": "some/model",
    "choices": [{"index": 0, "finish_reason": "length", "message": {"role": "assistant", "content": "H"}}],
}


@pytest.mark.asyncio
async def test_a_good_answer_names_the_model_and_the_bound(provider):
    provider(200, OK_BODY)
    r = await v._validate_llm_connection(_request())
    assert (r.valid, r.reason, r.model, r.bound_s) == (True, R.VALID, "some/model", 10.0)
    assert r.waited_s is not None and r.host is None and r.detail is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 401])
async def test_the_seconds_are_whole_numbers_on_the_wire(provider, status):
    """The app reads both as integers: `3.1`, or even `10.0`, makes the whole answer unreadable to it."""
    provider(status, OK_BODY if status == 200 else {"error": {"message": "bad key"}})
    wire = json.loads((await v._validate_llm_connection(_request())).model_dump_json())
    assert [type(wire[name]) for name in ("waited_s", "bound_s")] == [int, int]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,body,reason",
    [
        (401, {"error": {"message": "bad key"}}, R.KEY_REJECTED),
        (403, {"error": {"message": "forbidden"}}, R.KEY_REJECTED),
        (404, {"error": {"message": "model not found", "code": "model_not_found"}}, R.MODEL_NOT_FOUND),
        (404, {"error": {"message": "no such page"}}, R.OTHER),
        (429, {"error": {"message": "slow down"}}, R.RATE_LIMITED),
        (402, {"error": {"message": "no credit"}}, R.QUOTA),
        (500, {"error": {"message": "boom"}}, R.OTHER),
        (404, {"error": {"message": "No endpoints matching your data policy"}}, R.OTHER),
    ],
)
async def test_each_refusal_has_its_reason_and_is_asked_once(provider, status, body, reason):
    calls = provider(status, body)
    r = await v._validate_llm_connection(_request())
    assert (r.valid, r.reason) == (False, reason)
    assert body["error"]["message"] in (r.detail or "")
    assert r.host is None, "the provider answered, so no host is unreachable"
    assert len(calls) == 1, "a retry would spend the bound"


@pytest.mark.asyncio
async def test_the_key_is_in_no_field_and_no_log(provider, caplog):
    provider(401, {"error": {"message": f"Incorrect API key provided: {KEY}"}})
    with caplog.at_level(logging.DEBUG, logger=v.logger.name):
        r = await v._validate_llm_connection(_request())
    assert r.reason is R.KEY_REJECTED and "[key]" in (r.detail or "")
    assert KEY not in r.model_dump_json()
    assert KEY not in "\n".join(rec.getMessage() + str(rec.exc_text or "") for rec in caplog.records)


@pytest.mark.asyncio
async def test_a_server_that_is_not_running_is_not_reachable(mock_off):
    r = await v._validate_llm_connection(_request(provider="local", api_key="", base_url="http://127.0.0.1:9/v1"))
    assert (r.valid, r.reason, r.host, r.bound_s) == (False, R.NOT_REACHABLE, "127.0.0.1:9", 30.0)


@pytest.mark.asyncio
async def test_a_silent_server_is_given_up_on_at_the_bound(monkeypatch, mock_off):
    async def never(_config):
        await asyncio.sleep(3600)

    monkeypatch.setattr(v, "_ask_provider", never)
    monkeypatch.setattr(v, "_VALIDATE_HOSTED_BOUND_S", 0.2)
    r = await asyncio.wait_for(v._validate_llm_connection(_request()), timeout=5)
    assert (r.valid, r.reason, r.host) == (False, R.NOT_REACHABLE, "openrouter.ai")


@pytest.mark.parametrize(
    "kw,own",
    [
        ({"provider": "local"}, True),
        ({"provider": "openai_compatible", "base_url": "http://192.168.1.5:8080/v1"}, True),
        ({"provider": "openai_compatible", "base_url": "http://jetson.local:11434/v1"}, True),
        ({"provider": "openai_compatible", "base_url": "https://api.example.com/v1"}, False),
        ({"provider": "openai"}, False),
        ({"provider": "anthropic"}, False),
    ],
)
def test_only_a_server_the_person_runs_gets_the_longer_bound(kw, own):
    assert v._is_own_server(_request(**kw)) is own


@pytest.mark.asyncio
async def test_under_the_mock_nothing_is_called(monkeypatch):
    async def called(_config):
        raise AssertionError("the provider was called under the mock")

    monkeypatch.setattr(v, "is_mock_llm_active", lambda: True)
    monkeypatch.setattr(v, "_ask_provider", called)
    monkeypatch.setattr(v, "_fetch_live_models", called)
    r = await v._validate_llm_connection(_request(provider="local", api_key="", base_url="http://localhost:11434/v1"))
    assert (r.valid, r.reason, r.model) == (True, R.VALID, "mock-model")
    listed = await v._list_models_for_provider(_request())
    assert [m.id for m in listed.models] == ["mock-model"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kw,reason", [({"model": None}, R.MODEL_NOT_FOUND), ({"api_key": ""}, R.KEY_REJECTED)])
async def test_the_mock_does_not_hide_a_wizard_that_sends_no_model_or_key(monkeypatch, kw, reason):
    monkeypatch.setattr(v, "is_mock_llm_active", lambda: True)
    r = await v._validate_llm_connection(_request(**kw))
    assert (r.valid, r.reason) == (False, reason)


@pytest.mark.asyncio
async def test_the_model_the_wizard_lists_is_the_one_the_mock_server_offers(monkeypatch):
    from ciris_adapters.mock_llm.schemas import MockLLMConfig
    from ciris_adapters.mock_llm.server import MockLLMServer

    monkeypatch.setattr(v, "is_mock_llm_active", lambda: True)
    listed = await v._list_models_for_provider(_request())
    server = MockLLMServer(MockLLMConfig())
    server.start()
    try:
        offered = httpx.get(f"{server.base_url}/models", trust_env=False).json()["data"]
    finally:
        server.stop()
    assert [m.id for m in listed.models] == [m["id"] for m in offered]
