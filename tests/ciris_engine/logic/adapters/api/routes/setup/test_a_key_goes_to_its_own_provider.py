"""A provider's key goes to that provider, also when the app names no address.

Setup offers Mistral, Cohere, DeepSeek and xAI and sends no address with them. The address table had none of the four,
so the model list and the check took their keys to api.openai.com, which refused them: a leak, and four choices that
setup never accepted.
"""

import httpx
import pytest

from ciris_engine.logic.adapters.api.routes.setup import llm_validation as setup_llm
from ciris_engine.logic.adapters.api.routes.setup.models import LLMValidationReason, LLMValidationRequest

HOSTS = {
    "mistral": "api.mistral.ai",
    "cohere": "api.cohere.ai",
    "deepseek": "api.deepseek.com",
    "xai": "api.x.ai",
    "groq": "api.groq.com",
    "together": "api.together.xyz",
    "deepinfra": "api.deepinfra.com",
    "openrouter": "openrouter.ai",
    "openai": "api.openai.com",
}


@pytest.fixture
def sent(monkeypatch):
    """Every request that would have left, as (host, credential); each is answered with a 401 and goes nowhere."""
    requests = []

    async def refuse(self, request):
        requests.append((request.url.host, request.headers.get("authorization", "")))
        return httpx.Response(401, json={"error": {"message": "no"}}, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    monkeypatch.setattr(setup_llm, "is_mock_llm_active", lambda: False)
    return requests


def _request(provider, base_url=None):
    return LLMValidationRequest(provider=provider, api_key=f"key-of-{provider}", base_url=base_url, model="a-model")


@pytest.mark.parametrize("provider, host", HOSTS.items())
async def test_a_key_goes_to_its_own_provider(sent, provider, host):
    await setup_llm._list_models_for_provider(_request(provider))
    listed = list(sent)
    sent.clear()
    await setup_llm._validate_llm_connection(_request(provider))
    assert listed and sent, "both the model list and the check ask"
    assert set(listed + sent) == {(host, f"Bearer key-of-{provider}")}


@pytest.mark.parametrize("provider", ["azure", "other", "local", "local_inference", "a_provider_added_later"])
async def test_a_key_without_an_address_goes_nowhere(sent, provider):
    listed = await setup_llm._list_models_for_provider(_request(provider))
    checked = await setup_llm._validate_llm_connection(_request(provider))
    assert sent == []
    assert listed.source == "static" and "address" in (listed.error or "")
    assert not checked.valid and checked.reason == LLMValidationReason.OTHER and "address" in (checked.error or "")


async def test_an_address_that_is_named_is_the_one_asked(sent):
    await setup_llm._list_models_for_provider(_request("azure", "https://mine.example/v1"))
    await setup_llm._validate_llm_connection(_request("mistral", "https://eu.example/v1"))
    assert {host for host, _ in sent} == {"mine.example", "eu.example"}
