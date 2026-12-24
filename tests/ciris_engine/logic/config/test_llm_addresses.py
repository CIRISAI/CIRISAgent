"""A key goes to the address the person typed, else to the one its provider publishes, else nowhere.

An OpenAI client that is told no address calls api.openai.com. That reached three places: setup's check and model list
(tests/.../routes/setup/test_a_key_goes_to_its_own_provider.py), the start of the agent, whose configuration names
OpenAI's address by default, and Settings, where a change while the agent runs left the old address, or the whole old
client, in use. Here: the table, the start, Settings, and whose a key is.
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Tuple

import httpx
import pytest
from dotenv import load_dotenv
from fastapi import HTTPException
from pydantic import BaseModel

from ciris_engine.logic.adapters.api.routes.setup import config as settings
from ciris_engine.logic.adapters.api.routes.setup import llm_validation as setup_llm
from ciris_engine.logic.adapters.api.routes.setup.complete import _address_to_write, _has_usable_llm_provider
from ciris_engine.logic.adapters.api.routes.setup.models import LLMValidationReason, LLMValidationRequest
from ciris_engine.logic.config import llm_addresses
from ciris_engine.logic.config.llm_addresses import (
    KEY_OWNERS,
    NAMED_PROVIDERS,
    NoProviderAddress,
    address_for,
    host_of,
    provider_at,
)
from ciris_engine.logic.runtime.service_initializer import ServiceInitializer
from ciris_engine.logic.services.infrastructure.resource_monitor import ResourceSignalBus
from ciris_engine.logic.services.lifecycle.time import TimeService
from ciris_engine.logic.services.runtime.llm_service.service import (
    LLMProvider,
    OpenAICompatibleClient,
    OpenAIConfig,
    _detect_provider_from_env,
    runtime_provider_config,
)
from ciris_engine.schemas.config.essential import EssentialConfig

ROOT = Path(__file__).resolve().parents[4]

#: What the app offers in setup and in Settings (SETUP_LLM_PROVIDERS, SetupRequest.kt, ciris-client 0.7.2). It sends no
#: address for one it takes to be known, and it draws an address field for the others.
OFFERED_BY_THE_APP = {
    "openai": "api.openai.com",
    "anthropic": "api.anthropic.com",
    "google": "generativelanguage.googleapis.com",
    "openrouter": "openrouter.ai",
    "groq": "api.groq.com",
    "together": "api.together.xyz",
    "mistral": "api.mistral.ai",
    "cohere": "api.cohere.ai",
    "deepseek": "api.deepseek.com",
    "deepinfra": "api.deepinfra.com",
    "xai": "api.x.ai",
    "local": None,
    "local_inference": None,
    "openai_compatible": None,
    "azure": None,
    "other": None,
}
_OWN_CLIENT = ("anthropic", "google")
_OPENAI_KEY = "sk-" + "o" * 48  # of a real one's length: a shorter one is taken for a placeholder

Sent = List[Tuple[str, str]]


class Word(BaseModel):
    word: str


@pytest.fixture(autouse=True)
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A home of its own, no provider in the environment, and nobody's key known."""
    for name in (
        *("OPENAI_API_KEY", "OPENAI_API_BASE", "OPENAI_MODEL", "OPENAI_MODEL_NAME", "LLM_MODEL", "LLM_PROVIDER"),
        *("ANTHROPIC_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY", "CIRIS_SERVICES_DISABLED", "CIRIS_LLM_REPLICAS"),
        *("CIRIS_LLM_PROVIDER", "CIRIS_LLM_API_KEY", "CIRIS_LLM_MODEL_NAME", "CIRIS_OPENAI_API_KEY"),
        *("CIRIS_OPENAI_API_BASE", "CIRIS_OPENAI_API_KEY_2", "CIRIS_OPENAI_API_BASE_2", "CIRIS_OPENAI_MODEL_NAME_2"),
        *("CIRIS_ANTHROPIC_API_KEY", "CIRIS_GOOGLE_API_KEY", "CIRIS_BILLING_GOOGLE_ID_TOKEN", "MOCK_LLM"),
        *("CIRIS_BILLING_APPLE_ID_TOKEN", "CIRIS_BILLING_OAUTH_TOKEN", "CIRIS_MOCK_LLM", "INSTRUCTOR_MODE"),
    ):
        monkeypatch.setenv(name, "")  # recorded first, so that what a reload sets is undone as well
        monkeypatch.delenv(name)
    monkeypatch.setenv("CIRIS_HOME", str(tmp_path))
    monkeypatch.setattr(setup_llm, "is_mock_llm_active", lambda: False)
    monkeypatch.setattr(KEY_OWNERS, "_accepted", {})
    return tmp_path


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> Iterator[Sent]:
    """Every request that would have left, as (host, key). Each is answered here and goes nowhere."""
    requests: Sent = []

    async def answer(self: Any, request: httpx.Request) -> httpx.Response:
        key = request.headers.get("authorization", "").replace("Bearer ", "") or request.headers.get("x-api-key", "")
        requests.append((request.url.host, key))
        message = {"role": "assistant", "content": '{"word": "hello"}'}
        body = {
            **{"id": "c", "object": "chat.completion", "created": 1, "model": "m"},
            "data": [{"id": "m", "object": "model", "created": 1, "owned_by": "x"}],
            "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
        return httpx.Response(200, json=body, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer)
    yield requests


class _Registry:
    def __init__(self) -> None:
        self.services: List[Any] = []
        self._services: Dict[Any, List[Any]] = {}

    def register_service(self, **registration: Any) -> None:
        self.services.append(registration["provider"])

    def get_provider_by_name(self, *_: Any) -> None:
        return None


async def _start(monkeypatch: pytest.MonkeyPatch, bus: Optional[ResourceSignalBus] = None, **env: str) -> List[Any]:
    """The agent's LLM services as a start with this .env builds them, with the configuration it ships with."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    initializer = ServiceInitializer.__new__(ServiceInitializer)
    initializer.resource_monitor_service = SimpleNamespace(signal_bus=bus or ResourceSignalBus())  # type: ignore[assignment]
    initializer.service_registry = _Registry()  # type: ignore[assignment]
    initializer.telemetry_service = None
    initializer.time_service = TimeService()  # type: ignore[assignment]
    initializer.config_service = SimpleNamespace()  # type: ignore[assignment]
    initializer._skip_llm_init = False
    initializer._services_started_count = 0
    config = EssentialConfig()
    assert provider_at(config.services.llm_endpoint) == "openai", "the default this file is about"
    await initializer._initialize_llm_services(config)
    return initializer.service_registry.services  # type: ignore[union-attr]


async def _say(service: OpenAICompatibleClient) -> None:
    await service.call_llm_structured(
        [{"role": "user", "content": "a private message"}], Word, max_tokens=50, temperature=0.1
    )


# ── the table ───────────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("provider, host", OFFERED_BY_THE_APP.items())
def test_every_provider_the_app_offers_has_its_own_address_or_is_refused(provider: str, host: Optional[str]) -> None:
    if host is None:
        with pytest.raises(NoProviderAddress, match="Enter its address"):
            address_for(provider)
    else:
        assert host_of(address_for(provider)) == host
        assert address_for(provider).startswith("https://")
    assert address_for(provider, " https://mine.example/v1 ") == "https://mine.example/v1", "a typed address wins"


def test_the_tables_that_name_an_address_agree() -> None:
    capabilities = json.loads((ROOT / "ciris_engine/config/MODEL_CAPABILITIES.json").read_text(encoding="utf-8"))
    pricing = json.loads((ROOT / "ciris_engine/config/PRICING_DATA.json").read_text(encoding="utf-8"))
    named = {(p, v["api_base"]) for p, v in capabilities["providers"].items()}
    named |= {(p, v["base_url"]) for p, v in pricing["providers"].items() if "base_url" in v}
    named |= {(p.id, p.default_base_url) for p in setup_llm._get_llm_providers() if p.default_base_url}
    compared = {p for p, address in named if p in NAMED_PROVIDERS}
    assert compared >= {"openai", "anthropic", "google", "openrouter", "groq", "together", "deepinfra"}
    assert not [(p, a) for p, a in named if p in NAMED_PROVIDERS and host_of(a) != host_of(address_for(p))]


def test_nothing_leaves_the_address_to_the_openai_sdk() -> None:
    """Every OpenAI client says its address in so many words: `base_url=`, not a dict that may lack it."""
    silent, seen = [], 0
    for folder in ("ciris_engine", "ciris_adapters"):
        for path in (ROOT / folder).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if "OpenAI" not in text:
                continue
            for node in ast.walk(ast.parse(text)):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "id", getattr(node.func, "attr", ""))
                if name not in ("OpenAI", "AsyncOpenAI", "OpenAIConfig") or (
                    name == "OpenAIConfig" and not node.keywords
                ):
                    continue
                seen += 1
                if "base_url" not in {keyword.arg for keyword in node.keywords}:
                    silent.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert seen >= 7
    assert silent == []


def test_the_model_on_this_device_is_where_its_adapter_puts_it() -> None:
    from ciris_adapters.mobile_local_llm.config import MobileLocalLLMConfig

    assert address_for("mobile_local") == MobileLocalLLMConfig().base_url()
    assert provider_at(address_for("mobile_local")) is None, "a gateway on this machine may be given any key"


def test_an_address_is_judged_by_its_host() -> None:
    assert provider_at("https://api.openai.com.evil.example/v1") is None
    assert provider_at("https://gateway.example/api.openai.com/v1") is None
    assert provider_at("http://[::1") is None  # typed by a person: anything may come
    assert provider_at("API.OPENAI.COM") == "openai"


# ── the start ───────────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "provider, host", [(p, h) for p, h in OFFERED_BY_THE_APP.items() if h and p not in _OWN_CLIENT]
)
async def test_a_home_saved_without_an_address_starts_on_its_own_provider(
    monkeypatch: pytest.MonkeyPatch, sent: Sent, provider: str, host: str
) -> None:
    """Up to 3.1.1 a change to one of these in Settings saved no address, and every start went to OpenAI with it."""
    (service,) = await _start(
        monkeypatch, LLM_PROVIDER=provider, OPENAI_API_KEY="its-key", OPENAI_API_BASE="", OPENAI_MODEL="m"
    )
    await _say(service)
    assert set(sent) == {(host, "its-key")}


@pytest.mark.parametrize("provider", ["local", "local_inference", "azure", "added_later"])
async def test_a_start_without_an_address_builds_nothing_and_still_starts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, provider: str
) -> None:
    assert await _start(monkeypatch, LLM_PROVIDER=provider, OPENAI_API_KEY="sk-left-from-before") == []
    assert "Enter its address" in caplog.text and "sk-left-from-before" not in caplog.text


@pytest.mark.parametrize("provider", ["openai_compatible", "other"])
async def test_a_home_that_always_worked_with_openai_is_not_silenced(
    monkeypatch: pytest.MonkeyPatch, sent: Sent, provider: str
) -> None:
    (service,) = await _start(monkeypatch, LLM_PROVIDER=provider, OPENAI_API_KEY=_OPENAI_KEY, OPENAI_MODEL="m")
    await _say(service)
    assert set(sent) == {("api.openai.com", _OPENAI_KEY)}
    monkeypatch.setenv("OPENAI_API_KEY", "somebody-elses-key")
    assert await _start(monkeypatch) == []


async def test_a_home_that_names_no_provider_is_openais_as_ever(monkeypatch: pytest.MonkeyPatch, sent: Sent) -> None:
    (service,) = await _start(monkeypatch, OPENAI_API_KEY="its-key", OPENAI_MODEL="m")
    await _say(service)
    assert set(sent) == {("api.openai.com", "its-key")}


async def test_an_endpoint_an_operator_configured_counts_as_typed(monkeypatch: pytest.MonkeyPatch, sent: Sent) -> None:
    monkeypatch.setattr(
        ServiceInitializer,
        "_get_llm_service_config_value",
        lambda self, config, name, default: {"llm_endpoint": "http://gpu-box:8000/v1"}.get(name, default),
    )
    (service,) = await _start(monkeypatch, LLM_PROVIDER="local", OPENAI_API_KEY="local", OPENAI_MODEL="m")
    await _say(service)
    assert set(sent) == {("gpu-box", "local")}


async def test_a_key_of_another_provider_is_not_handed_over_at_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await _start(monkeypatch, LLM_PROVIDER="mistral", OPENAI_API_KEY="gsk_a-groq-key") == []
    assert await _start(monkeypatch, LLM_PROVIDER="anthropic", OPENAI_API_KEY="sk-proj-an-openai-key") == []


@pytest.mark.parametrize("provider", ["local", "mistral", "deepinfra", "other", "added_later"])
def test_a_declared_provider_is_never_guessed_at(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    """The key of the provider before it is still in .env. Going by that, a move away from Anthropic never took."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "left-from-before")
    monkeypatch.setenv("LLM_PROVIDER", provider)
    assert _detect_provider_from_env() == LLMProvider.OPENAI_COMPATIBLE
    monkeypatch.delenv("LLM_PROVIDER")
    assert _detect_provider_from_env() == LLMProvider.ANTHROPIC, "with none declared, the key still decides"


async def test_a_second_key_without_an_address_is_for_the_first_ones_provider(
    monkeypatch: pytest.MonkeyPatch, sent: Sent
) -> None:
    services = await _start(
        monkeypatch, LLM_PROVIDER="mistral", OPENAI_API_KEY="first", CIRIS_OPENAI_API_KEY_2="second", OPENAI_MODEL="m"
    )
    for service in services:
        await _say(service)
    assert set(sent) == {("api.mistral.ai", "first"), ("api.mistral.ai", "second")}


async def test_beside_anthropic_a_second_openai_key_is_openais(monkeypatch: pytest.MonkeyPatch) -> None:
    services = await _start(
        monkeypatch, LLM_PROVIDER="anthropic", ANTHROPIC_API_KEY="first", CIRIS_OPENAI_API_KEY_2="second"
    )
    assert [host_of(service.openai_config.base_url) for service in services] == ["", "api.openai.com"]


async def test_google_without_its_sdk_is_asked_at_google(monkeypatch: pytest.MonkeyPatch, sent: Sent) -> None:
    """A phone. The client pointed at openrouter.ai, and no call got as far as leaving: setup said the key works, and
    the agent never answered."""
    monkeypatch.setitem(sys.modules, "google.genai", None)
    google = sys.modules.get("google")
    if google is not None:
        monkeypatch.delattr(google, "genai", raising=False)
    (service,) = await _start(monkeypatch, LLM_PROVIDER="google", GOOGLE_API_KEY="AIza-its-key", OPENAI_MODEL="gemini")
    await _say(service)
    assert set(sent) == {("generativelanguage.googleapis.com", "AIza-its-key")}


def test_a_client_for_an_unknown_provider_cannot_be_built_without_an_address() -> None:
    config = OpenAIConfig(api_key="its-key", model_name="m", base_url=None, provider=LLMProvider.OPENAI_COMPATIBLE)
    with pytest.raises(RuntimeError, match="Enter its address"):
        OpenAICompatibleClient(config=config, time_service=TimeService())
    with pytest.raises(NoProviderAddress):
        runtime_provider_config("added_later", "", "m", "its-key")
    assert runtime_provider_config("xai", None, "m", "its-key").base_url == "https://api.x.ai/v1"


# ── setup's last step ───────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "provider, typed, written, usable",
    [
        ("mistral", None, "https://api.mistral.ai/v1", True),
        ("openai", None, "", True),  # OPENAI_API_KEY without an address is OpenAI's
        ("anthropic", None, "", True),
        ("google", None, "", True),
        ("other", "https://mine.example/v1", "https://mine.example/v1", True),
        ("other", None, "", False),
        ("local", "http://127.0.0.1:11434/v1", "http://127.0.0.1:11434/v1", True),
        ("local", None, "", False),
        ("mobile_local", None, "http://127.0.0.1:8091/v1", True),  # this device
    ],
)
def test_setup_writes_the_address_beside_the_key(
    provider: str, typed: Optional[str], written: str, usable: bool
) -> None:
    setup: Any = SimpleNamespace(llm_provider=provider, llm_base_url=typed, llm_api_key="its-key", run_without_ai=False)
    assert _address_to_write(setup) == written
    assert _has_usable_llm_provider(setup) is usable


# ── Settings, while the agent runs ──────────────────────────────────────────────────────────────────────────────────

_GROQ = {"LLM_PROVIDER": "groq", "OPENAI_API_KEY": "of-groq", "OPENAI_API_BASE": "https://api.groq.com/openai/v1"}
_ANTHROPIC = {"LLM_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "of-anthropic"}


async def _change(
    monkeypatch: pytest.MonkeyPatch,
    home: Path,
    before: Dict[str, str],
    to: str,
    key: Optional[str],
    typed: Optional[str],
) -> OpenAICompatibleClient:
    """Save another provider in Settings, and let the running agent take the file up as it does."""
    env_file = home / ".env"
    env_file.write_text("".join(f'{name}="{value}"\n' for name, value in before.items()), encoding="utf-8")
    monkeypatch.setattr("ciris_engine.logic.setup.first_run.get_default_config_path", lambda: env_file)
    monkeypatch.setattr(settings, "_validate_config_path", lambda path: path)
    bus = ResourceSignalBus()
    (service,) = await _start(monkeypatch, bus, **{**before, "OPENAI_MODEL": "m"})
    body = settings.UpdateLlmConfigRequest(llm_provider=to, llm_api_key=key, llm_base_url=typed, llm_model="m2")
    await settings.update_llm_config(request=None, body=body, auth=None)  # type: ignore[arg-type]
    load_dotenv(env_file, override=True)
    await bus.emit("token_refreshed", "openai_api_key")
    return service  # type: ignore[no-any-return]


@pytest.mark.parametrize(
    "before, to, key, typed, goes_to",
    [
        (_GROQ, "openai", "of-openai", None, ("api.openai.com", "of-openai")),
        (_GROQ, "mistral", "of-mistral", None, ("api.mistral.ai", "of-mistral")),
        (_GROQ, "anthropic", "of-anthropic", None, ("api.anthropic.com", "of-anthropic")),
        (_ANTHROPIC, "mistral", "of-mistral", None, ("api.mistral.ai", "of-mistral")),
        (_ANTHROPIC, "local", None, "http://127.0.0.1:11434/v1", ("127.0.0.1", "local")),
        (_GROQ, "local", None, "http://192.168.1.50:11434/v1", ("192.168.1.50", "local")),
        (_GROQ, "groq", None, None, ("api.groq.com", "of-groq")),  # only the model changed: the key stays
    ],
)
async def test_the_next_message_goes_to_the_provider_just_chosen(
    monkeypatch: pytest.MonkeyPatch,
    home: Path,
    sent: Sent,
    before: Dict[str, str],
    to: str,
    key: Optional[str],
    typed: Optional[str],
    goes_to: Tuple[str, str],
) -> None:
    service = await _change(monkeypatch, home, before, to, key, typed)
    try:
        await _say(service)
    except Exception:  # Anthropic's own client does not read the answer above; where it went is the question
        pass
    assert set(sent) == {goes_to}
    assert service.model_name == "m2"


@pytest.mark.parametrize(
    "to, key, sentence",
    [
        ("mistral", None, "Enter your Mistral key."),
        ("anthropic", None, "Enter your Anthropic key."),
        ("added_later", "its-key", "No address is known for the provider 'added_later'."),
        ("mistral", "gsk_a-groq-key", "This key belongs to Groq, so it was not sent to Mistral."),
    ],
)
async def test_settings_says_what_is_missing_and_saves_nothing(
    monkeypatch: pytest.MonkeyPatch, home: Path, to: str, key: Optional[str], sentence: str
) -> None:
    with pytest.raises(HTTPException) as refused:
        await _change(monkeypatch, home, _GROQ, to, key, None)
    assert refused.value.status_code == 400 and sentence in str(refused.value.detail)
    assert 'OPENAI_API_KEY="of-groq"' in (home / ".env").read_text(encoding="utf-8")
    assert not (home / ".config_reload").exists()


# ── whose a key is ──────────────────────────────────────────────────────────────────────────────────────────────────


def _asks(provider: str, key: str, typed: Optional[str] = None) -> LLMValidationRequest:
    return LLMValidationRequest(provider=provider, api_key=key, base_url=typed, model="m")


async def test_a_key_its_provider_accepted_is_not_sent_to_the_next_one(sent: Sent) -> None:
    """The app keeps the typed key when another provider is picked, and asks for that one's models by itself."""
    await setup_llm._list_models_for_provider(_asks("together", "no-mark"))
    assert set(sent) == {("api.together.xyz", "no-mark")}
    sent.clear()

    listed = await setup_llm._list_models_for_provider(_asks("mistral", "no-mark"))
    checked = await setup_llm._validate_llm_connection(_asks("mistral", "no-mark"))
    assert sent == []
    assert "This key belongs to Together AI" in (listed.error or "") and listed.source == "static"
    assert not checked.valid and checked.reason == LLMValidationReason.KEY_REJECTED
    assert "Enter your Mistral key" in (checked.error or "") and "no-mark" not in checked.model_dump_json()

    await setup_llm._list_models_for_provider(_asks("mistral", "another"))
    await setup_llm._list_models_for_provider(_asks("other", "no-mark", "https://gateway.example/v1"))
    assert set(sent) == {("api.mistral.ai", "another"), ("gateway.example", "no-mark")}


async def test_a_key_the_running_agent_uses_is_known_too(monkeypatch: pytest.MonkeyPatch, sent: Sent) -> None:
    (service,) = await _start(monkeypatch, LLM_PROVIDER="cohere", OPENAI_API_KEY="no-mark", OPENAI_MODEL="m")
    await _say(service)
    sent.clear()
    await setup_llm._list_models_for_provider(_asks("deepseek", "no-mark"))
    assert sent == []


async def test_a_key_nobody_accepted_may_be_tried_elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    """The person had only picked the wrong provider first."""
    asked: List[str] = []

    async def refuse(self: Any, request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        return httpx.Response(401, json={"error": {"message": "no"}}, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    for provider in ("openai", "mistral"):
        await setup_llm._list_models_for_provider(_asks(provider, "no-mark"))
        await setup_llm._validate_llm_connection(_asks(provider, "no-mark"))
    assert set(asked) == {"api.openai.com", "api.mistral.ai"}


async def test_a_list_anybody_can_read_proves_nothing(sent: Sent) -> None:
    await setup_llm._list_models_for_provider(_asks("openrouter", "no-mark"))
    assert KEY_OWNERS.refusal(address_for("mistral"), "no-mark") is None
    await setup_llm._validate_llm_connection(_asks("openrouter", "no-mark"))
    assert "belongs to OpenRouter" in (KEY_OWNERS.refusal(address_for("mistral"), "no-mark") or "")


@pytest.mark.parametrize("key, owner", [("sk-or-v1-x", "openrouter"), ("sk-ant-x", "anthropic"), ("gsk_x", "groq")])
def test_a_marked_key_is_known_at_once(key: str, owner: str) -> None:
    assert KEY_OWNERS.refusal(address_for(owner), key) is None
    others = [p for p in NAMED_PROVIDERS if p != owner]
    assert all(KEY_OWNERS.refusal(address_for(other), key) for other in others)
    assert KEY_OWNERS.refusal("https://gateway.example/v1", key) is None


def test_no_mark_is_the_beginning_of_another() -> None:
    marks = [(mark, provider) for provider, known in NAMED_PROVIDERS.items() for mark in known.key_marks]
    assert not [(a, b) for a, p in marks for b, q in marks if p != q and a.startswith(b)]
    assert llm_addresses.KEY_OWNERS is KEY_OWNERS
