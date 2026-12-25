"""A token refresh changes the token and nothing else.

Three faults on the refresh path, found reading a phone's log (3.0.9, primary on the US proxy, secondary on the EU
proxy):

(a) `handle_token_refreshed` applied OPENAI_API_BASE and OPENAI_MODEL, the PRIMARY's settings, to every service
    that heard the signal. At the first hourly refresh the EU secondary was moved onto the US URL and given the
    primary's model: two regions of failover became one. A service now re-reads only its own source. The primary
    is the one service built from those variables (`PUT /v1/setup/llm-config` rewrites them and signals a
    reload), so it alone follows them.

(b) "Is this the CIRIS proxy" was asked three ways. The secondary's start asked `"ciris.ai" in url`, which no
    proxy host has matched since the proxy moved to the ciris-services hosts, so a secondary on the proxy was
    built from the key stored on the day of setup. The 401 handler asked the same stale question, so a 401 from
    the proxy never requested a new token. Every credential decision now asks `is_ciris_proxy_url`.

(c) A provider added at runtime (or restored from its record after a restart) that points at the proxy was not
    registered for the refresh. Every place that builds a service now calls `listen_for_token_refresh`.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import MagicMock

import pytest

from ciris_engine.config.ciris_services import get_all_proxy_endpoints, is_ciris_proxy_url
from ciris_engine.logic.adapters.api.routes.system import llm_routes
from ciris_engine.logic.adapters.api.routes.system.llm_schemas import AddProviderRequest, ProviderPriority
from ciris_engine.logic.persistence.llm_providers import LLMProviderConfig
from ciris_engine.logic.registries.base import Priority, ServiceRegistry
from ciris_engine.logic.runtime import service_initializer as initializer_module
from ciris_engine.logic.runtime.service_initializer import ServiceInitializer
from ciris_engine.logic.services.infrastructure.resource_monitor import ResourceSignalBus
from ciris_engine.logic.services.lifecycle.time import TimeService
from ciris_engine.logic.services.runtime.llm_service import service as llm_module
from ciris_engine.logic.services.runtime.llm_service.service import (
    PRIMARY_BASE_URL_ENV,
    PRIMARY_MODEL_ENV,
    LLMProvider,
    OpenAICompatibleClient,
    OpenAIConfig,
)
from ciris_engine.schemas.runtime.enums import ServiceType

US = "https://llm01.ciris-services-1.ai/v1"
EU = "https://llm01.ciris-services-eu-1.com/v1"
GROQ = "https://api.groq.com/openai/v1"
SETUP_DAY = "token.from.the.day.of.setup"
BOOT = "token.current.at.boot"
FRESH = "token.just.refreshed"

_ENV = (
    "CIRIS_BILLING_GOOGLE_ID_TOKEN",
    "CIRIS_BILLING_APPLE_ID_TOKEN",
    "CIRIS_BILLING_OAUTH_TOKEN",
    "OPENAI_API_BASE",
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
    "OPENAI_MODEL_NAME",
    "CIRIS_LLM_MODEL_NAME",
    "LLM_MODEL",
    "LLM_PROVIDER",
    "CIRIS_LLM_PROVIDER",
    "CIRIS_LLM_API_KEY",
    "CIRIS_OPENAI_API_KEY",
    "CIRIS_OPENAI_API_BASE",
    "CIRIS_OPENAI_API_KEY_2",
    "CIRIS_OPENAI_API_BASE_2",
    "CIRIS_OPENAI_MODEL_NAME_2",
    "ANTHROPIC_API_KEY",
    "CIRIS_ANTHROPIC_API_KEY",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
    "CIRIS_SERVICES_DISABLED",
    "CIRIS_LLM_REPLICAS",
    "CIRIS_HOME",
)


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    for name in _ENV:
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setenv("CIRIS_HOME", str(tmp_path))  # where a 401 writes its request for a token
    return monkeypatch


class _Breaker:
    def __init__(self) -> None:
        self.resets = 0
        self.forced: List[str] = []
        self.failures = 0

    def reset(self) -> None:
        self.resets += 1

    def get_stats(self) -> Dict[str, str]:
        return {"state": "closed"}

    def force_open(self, custom_timeout: Optional[float] = None, reason: str = "forced") -> None:
        self.forced.append(reason)

    def record_failure(self) -> None:
        self.failures += 1


class _Client(OpenAICompatibleClient):
    """The shipped service without a network client: only __init__ and start are replaced."""

    built: List["_Client"] = []

    def __init__(
        self,
        *,
        config: Optional[OpenAIConfig] = None,
        telemetry_service: Any = None,
        time_service: Any = None,
        service_name: Optional[str] = None,
        version: str = "1.0.0",
    ) -> None:
        assert config is not None
        self.openai_config = config
        self.service_name = service_name or "llm"
        self.model_name = config.model_name
        self.client = SimpleNamespace(api_key=config.api_key, base_url=config.base_url)
        self.instruct_client = SimpleNamespace()
        self.circuit_breaker = _Breaker()  # type: ignore[assignment]
        self._endpoint_urls = config.get_effective_base_urls()
        self._current_endpoint_index = 0
        self.built_with_key = config.api_key
        self.swaps: List[str] = []
        _Client.built.append(self)

    async def start(self) -> None:
        return None

    def update_api_key(self, new_api_key: str) -> None:
        self.swaps.append(new_api_key)
        super().update_api_key(new_api_key)

    @property
    def url(self) -> str:
        """Where the next request goes."""
        return str(self.client.base_url)


@pytest.fixture(autouse=True)
def _no_services_left_over() -> Iterator[None]:
    _Client.built = []
    yield
    _Client.built = []


def _service(name: str, base_url: str, model: str, key: str = BOOT, **config: Any) -> _Client:
    return _Client(config=OpenAIConfig(api_key=key, model_name=model, base_url=base_url, **config), service_name=name)


def _primary(env: pytest.MonkeyPatch, base_url: str = US, model: str = "primary-model", key: str = BOOT) -> _Client:
    """The primary as ServiceInitializer builds it: from OPENAI_API_BASE and OPENAI_MODEL, and marked so."""
    env.setenv("OPENAI_API_BASE", base_url)
    env.setenv("OPENAI_MODEL", model)
    primary = _service("ciris_primary", base_url, model, key, provider=LLMProvider.OPENAI_COMPATIBLE)
    primary.follow_env_settings(PRIMARY_BASE_URL_ENV, PRIMARY_MODEL_ENV)
    return primary


def _named(name: str) -> _Client:
    return next(service for service in _Client.built if service.service_name == name)


# ── (a) each service keeps its own base URL and model ───────────────────────


async def test_a_refresh_leaves_the_us_primary_and_the_eu_secondary_each_where_it_was(env: pytest.MonkeyPatch) -> None:
    """The phone's case. On 3.0.9 the secondary ended on the US URL with the primary's model."""
    bus = ResourceSignalBus()
    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", BOOT)
    primary = _primary(env)
    secondary = _service("ciris_secondary", EU, "secondary-model")
    assert primary.listen_for_token_refresh(bus) and secondary.listen_for_token_refresh(bus)

    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", FRESH)
    await bus.emit("token_refreshed", "openai_api_key")

    assert (primary.url, primary.openai_config.base_url, primary.model_name) == (US, US, "primary-model")
    assert (secondary.url, secondary.openai_config.base_url, secondary.model_name) == (EU, EU, "secondary-model")
    assert secondary.openai_config.model_name == "secondary-model"
    for service in (primary, secondary):
        assert service.openai_config.api_key == FRESH and service.client.api_key == FRESH
        assert service.swaps == [FRESH], f"{service.service_name}: {service.swaps}"
        assert service.circuit_breaker.resets == 1


async def test_many_refreshes_never_move_the_secondary(env: pytest.MonkeyPatch) -> None:
    bus = ResourceSignalBus()
    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", BOOT)
    primary, secondary = _primary(env), _service("ciris_secondary", EU, "secondary-model")
    primary.listen_for_token_refresh(bus)
    secondary.listen_for_token_refresh(bus)
    for hour in range(1, 6):
        env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", f"token.hour.{hour}")
        await bus.emit("token_refreshed", "openai_api_key")
    assert (secondary.url, secondary.model_name, secondary.openai_config.api_key) == (
        EU,
        "secondary-model",
        "token.hour.5",
    )
    assert len(secondary.swaps) == 5 and (primary.url, primary.model_name) == (US, "primary-model")


async def test_the_proxy_fallback_keeps_its_own_model_and_endpoints(env: pytest.MonkeyPatch) -> None:
    """`ciris_proxy_fallback` sits beside a LOCAL primary: the primary's URL is somebody's own machine."""
    bus = ResourceSignalBus()
    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", BOOT)
    primary = _primary(env, base_url="http://192.168.1.20:11434/v1", model="gemma4:e2b", key="local")
    fallback = _service("ciris_proxy_fallback", US, "claude-sonnet-4-20250514", base_urls=[US, EU])
    primary.listen_for_token_refresh(bus)
    fallback.listen_for_token_refresh(bus)

    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", FRESH)
    await bus.emit("token_refreshed", "openai_api_key")

    assert (fallback.url, fallback.model_name, fallback.openai_config.api_key) == (
        US,
        "claude-sonnet-4-20250514",
        FRESH,
    )
    assert fallback._endpoint_urls == [US, EU]
    assert (primary.url, primary.model_name) == ("http://192.168.1.20:11434/v1", "gemma4:e2b")


async def test_the_primary_takes_up_a_change_to_its_own_settings_and_nobody_else_does(env: pytest.MonkeyPatch) -> None:
    """`PUT /v1/setup/llm-config` rewrites the primary's key, base URL and model in .env, then signals a reload."""
    bus = ResourceSignalBus()
    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", BOOT)
    primary, secondary = _primary(env), _service("ciris_secondary", EU, "secondary-model")
    primary._endpoint_urls = [US, EU]
    primary.listen_for_token_refresh(bus)
    secondary.listen_for_token_refresh(bus)

    env.setenv("OPENAI_API_BASE", GROQ)  # the user moved the primary to Groq in Settings
    env.setenv("OPENAI_MODEL", "llama-4-scout")
    env.setenv("OPENAI_API_KEY", "gsk-the-users-groq-key")
    await bus.emit("token_refreshed", "openai_api_key")

    assert (primary.url, primary.openai_config.base_url) == (GROQ, GROQ)
    assert (primary.model_name, primary.openai_config.model_name) == ("llama-4-scout", "llama-4-scout")
    assert primary.openai_config.api_key == "gsk-the-users-groq-key", "off the proxy now: its own key, not the token"
    assert primary._endpoint_urls == [GROQ], "a later rotation must not carry it back to the proxy's endpoints"
    assert (secondary.url, secondary.model_name) == (EU, "secondary-model")
    assert secondary.openai_config.api_key == BOOT and secondary.swaps == []


async def test_a_primary_that_failed_over_is_not_pulled_back_by_a_refresh(env: pytest.MonkeyPatch) -> None:
    """The setting did not change; the client is on its second region. That is failover, and it stands."""
    bus = ResourceSignalBus()
    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", BOOT)
    primary = _primary(env)
    primary._endpoint_urls = [US, EU]
    primary.listen_for_token_refresh(bus)
    assert primary._rotate_to_next_endpoint() is True and primary.url == EU

    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", FRESH)
    await bus.emit("token_refreshed", "openai_api_key")

    assert primary.url == EU and primary._current_endpoint_index == 1
    assert primary.openai_config.api_key == FRESH


async def test_a_reload_reads_the_primarys_model_in_the_order_boot_did(env: pytest.MonkeyPatch) -> None:
    """Boot prefers CIRIS_LLM_MODEL_NAME. A reload read OPENAI_MODEL alone, and changed the model an hour in."""
    env.setenv("CIRIS_LLM_MODEL_NAME", "the-model-boot-chose")
    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", BOOT)
    primary = _service("ciris_primary", US, "the-model-boot-chose", provider=LLMProvider.OPENAI_COMPATIBLE)
    env.setenv("OPENAI_API_BASE", US)
    env.setenv("OPENAI_MODEL", "a-leftover-from-setup")
    primary.follow_env_settings(PRIMARY_BASE_URL_ENV, PRIMARY_MODEL_ENV)

    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", FRESH)
    await primary.handle_token_refreshed("token_refreshed", "openai_api_key")
    assert primary.model_name == "the-model-boot-chose"

    env.setenv("CIRIS_LLM_MODEL_NAME", "a-model-the-operator-set-later")
    await primary.handle_token_refreshed("token_refreshed", "openai_api_key")
    assert primary.model_name == "a-model-the-operator-set-later"


def test_boot_and_reload_read_the_same_names() -> None:
    assert PRIMARY_BASE_URL_ENV == ("OPENAI_API_BASE",)
    assert PRIMARY_MODEL_ENV == ("CIRIS_LLM_MODEL_NAME", "OPENAI_MODEL_NAME", "OPENAI_MODEL", "LLM_MODEL")
    boot = Path(initializer_module.__file__).read_text(encoding="utf-8")
    assert "first_env(PRIMARY_BASE_URL_ENV)" in boot and "first_env(PRIMARY_MODEL_ENV)" in boot
    assert "provider_api_key_from_env(provider)" in boot
    handler = Path(llm_module.__file__).read_text(encoding="utf-8")
    body = handler[handler.index("async def handle_token_refreshed") : handler.index("def _get_client")]
    for name in ("OPENAI_API_BASE", "OPENAI_MODEL", '"OPENAI_API_KEY"'):
        assert name not in body, f"the refresh handler reads {name} by name again: that is the primary's setting"


async def test_a_service_with_its_own_key_keeps_everything_even_if_it_hears_the_signal(
    env: pytest.MonkeyPatch,
) -> None:
    """Not registered today; if one ever is, the primary's OPENAI_API_KEY is still not its key."""
    env.setenv("OPENAI_API_BASE", US)
    env.setenv("OPENAI_MODEL", "primary-model")
    env.setenv("OPENAI_API_KEY", "the-primarys-key")
    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", FRESH)
    secondary = _service("ciris_secondary", GROQ, "llama-4-scout", key="gsk-the-secondarys-own-key")
    await secondary.handle_token_refreshed("token_refreshed", "openai_api_key")
    assert (secondary.url, secondary.model_name, secondary.openai_config.api_key) == (
        GROQ,
        "llama-4-scout",
        "gsk-the-secondarys-own-key",
    )
    assert secondary.swaps == [] and secondary.circuit_breaker.resets == 0


async def test_an_anthropic_primary_is_given_its_own_key_not_openai_api_key(env: pytest.MonkeyPatch) -> None:
    """OPENAI_API_KEY holds the ID token the wizard stored at setup; the user then chose Anthropic."""
    env.setenv("OPENAI_API_KEY", SETUP_DAY)
    env.setenv("OPENAI_API_BASE", US)
    env.setenv("ANTHROPIC_API_KEY", "sk-ant-first")
    primary = _Client(
        config=OpenAIConfig(
            api_key="sk-ant-first", model_name="claude-sonnet-4-20250514", provider=LLMProvider.ANTHROPIC
        ),
        service_name="anthropic_primary",
    )
    primary.follow_env_settings((), PRIMARY_MODEL_ENV)  # as boot marks a provider that reads no base URL

    await primary.handle_token_refreshed("token_refreshed", "openai_api_key")
    assert primary.swaps == [] and primary.openai_config.api_key == "sk-ant-first"
    assert primary.openai_config.base_url is None and primary.client.base_url is None

    env.setenv("ANTHROPIC_API_KEY", "sk-ant-second")  # changed in Settings
    await primary.handle_token_refreshed("token_refreshed", "openai_api_key")
    assert primary.swaps == ["sk-ant-second"]


# ── (b) one predicate ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        US,
        EU,
        "https://llm01.ciris-services-1.ai",
        "https://llm01.ciris-services-eu-1.com",
        "https://llm01.ciris-services-1.ai/v1/",
        "https://llm01.ciris-services-eu-1.com/v1/",
    ],
)
def test_a_ciris_services_proxy_host_is_the_proxy(url: str) -> None:
    assert is_ciris_proxy_url(url) is True


def test_every_endpoint_the_configuration_lists_is_the_proxy() -> None:
    endpoints = get_all_proxy_endpoints()
    assert {endpoint.url for endpoint in endpoints} >= {US[:-3], EU[:-3]}
    for endpoint in endpoints:
        assert is_ciris_proxy_url(endpoint.url) and is_ciris_proxy_url(endpoint.url.rstrip("/") + "/v1")


@pytest.mark.parametrize(
    "url",
    [
        "",
        GROQ,
        "https://api.openai.com/v1",
        "http://192.168.1.20:11434/v1",
        "https://ciris.ai.example.com/v1",  # contains "ciris.ai"
        "https://example.com/llm01.ciris-services-1.ai/v1",  # contains a proxy host, in the path
        "https://llm01.ciris-services-1.ai.example.com/v1",
    ],
)
def test_an_id_token_is_not_for_a_url_that_only_looks_like_the_proxy(url: str) -> None:
    """The substring tests said yes to the last three. A service there is not given the user's ID token."""
    assert is_ciris_proxy_url(url) is False
    service = _service("lookalike", url or GROQ, "m", key="its-own-key")
    assert service.listen_for_token_refresh(ResourceSignalBus()) is False


def test_the_credential_path_asks_one_predicate() -> None:
    """No second spelling of "is this the proxy" where a key is chosen, swapped, registered or asked for."""
    spelled = re.compile(r"""["']ciris\.ai["']\s+in\s|["']ciris-services["']\s+in\s|for domain in""")
    handler = Path(llm_module.__file__).read_text(encoding="utf-8")
    sections = {
        "handle_token_refreshed": handler[
            handler.index("async def handle_token_refreshed") : handler.index("def _get_client")
        ],
        "listen_for_token_refresh": handler[
            handler.index("def listen_for_token_refresh") : handler.index("async def handle_token_refreshed")
        ],
        "_handle_auth_error": handler[
            handler.index("def _handle_auth_error") : handler.index("def _handle_provider_error")
        ],
    }
    boot = Path(initializer_module.__file__).read_text(encoding="utf-8")
    sections["secondary and registration"] = boot[
        boot.index("# Optional: Initialize secondary LLM service") : boot.index(
            "async def _load_persisted_runtime_llm_providers"
        )
    ]
    for name, text in sections.items():
        assert not spelled.search(text), f"{name} tests for the proxy by its own spelling"
        if name != "secondary and registration":
            assert "is_ciris_proxy_url(" in text, name
    assert "is_ciris_proxy_secondary = is_ciris_proxy_url(second_base_url)" in boot


def _auth_error() -> Any:
    from openai import AuthenticationError

    response = MagicMock()
    response.status_code = 401
    response.headers = {}
    return AuthenticationError(message="token expired", response=response, body=None)


@pytest.mark.parametrize("url", [US, EU])
def test_a_401_from_the_proxy_asks_the_client_for_a_token(url: str, tmp_path: Path) -> None:
    """On 3.0.9 this took the "Invalid API key" branch on both proxy hosts, and asked for nothing."""
    service = _service("ciris_primary", url, "m")
    service._track_error = lambda error: None  # type: ignore[method-assign]
    service._total_errors = 0
    service._handle_auth_error(_auth_error())
    assert (tmp_path / ".token_refresh_needed").exists()
    assert len(service.circuit_breaker.forced) == 1 and service.circuit_breaker.failures == 0


def test_a_401_from_another_provider_asks_for_nothing(tmp_path: Path) -> None:
    service = _service("groq_primary", GROQ, "m", key="gsk-key")
    service._track_error = lambda error: None  # type: ignore[method-assign]
    service._total_errors = 0
    service._handle_auth_error(_auth_error())
    assert not (tmp_path / ".token_refresh_needed").exists()
    assert service.circuit_breaker.forced == [] and service.circuit_breaker.failures == 1


# ── the real start path: primary US, secondary EU ───────────────────────────


class _Registry:
    def __init__(self) -> None:
        self.registered: List[Dict[str, Any]] = []
        self._services: Dict[Any, List[Any]] = {}

    def register_service(self, **kwargs: Any) -> None:
        self.registered.append(kwargs)

    def get_provider_by_name(self, name: str, service_type: Any) -> Any:
        return None


def _initializer(bus: ResourceSignalBus) -> ServiceInitializer:
    initializer = ServiceInitializer.__new__(ServiceInitializer)
    initializer.resource_monitor_service = SimpleNamespace(signal_bus=bus)  # type: ignore[assignment]
    initializer.service_registry = _Registry()  # type: ignore[assignment]
    initializer.telemetry_service = None
    initializer.time_service = TimeService()  # type: ignore[assignment]
    initializer.config_service = SimpleNamespace()  # type: ignore[assignment]
    initializer._skip_llm_init = False
    initializer._services_started_count = 0
    return initializer


def _phone_env(env: pytest.MonkeyPatch) -> None:
    """What the setup wizard left in a phone's .env, and the token the client wrote since."""
    env.setenv("OPENAI_API_BASE", US)
    env.setenv("OPENAI_API_KEY", SETUP_DAY)
    env.setenv("OPENAI_MODEL", "default")
    env.setenv("CIRIS_OPENAI_API_BASE_2", EU)
    env.setenv("CIRIS_OPENAI_API_KEY_2", SETUP_DAY)
    env.setenv("CIRIS_OPENAI_MODEL_NAME_2", "fast")
    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", BOOT)


async def _boot(env: pytest.MonkeyPatch, bus: ResourceSignalBus) -> ServiceInitializer:
    env.setattr(initializer_module, "OpenAICompatibleClient", _Client)
    initializer = _initializer(bus)
    config = SimpleNamespace(services=SimpleNamespace(llm_endpoint=None, llm_model="", llm_max_retries=2))
    await initializer._initialize_llm_services(config)
    return initializer


async def test_a_secondary_on_the_eu_proxy_is_built_with_the_live_token(env: pytest.MonkeyPatch) -> None:
    """It was built from CIRIS_OPENAI_API_KEY_2, the token of the day of setup, and patched afterwards."""
    _phone_env(env)
    await _boot(env, ResourceSignalBus())
    secondary = _named("ciris_secondary")
    assert secondary.built_with_key == BOOT
    assert secondary.swaps == [], "nothing to correct after the fact"
    assert (secondary.url, secondary.model_name) == (EU, "fast")


async def test_through_the_real_start_a_refresh_leaves_each_service_on_its_own_url_and_model(
    env: pytest.MonkeyPatch,
) -> None:
    _phone_env(env)
    bus = ResourceSignalBus()
    await _boot(env, bus)
    primary, secondary = _named("ciris_primary"), _named("ciris_secondary")
    assert [service.service_name for service in _Client.built] == ["ciris_primary", "ciris_secondary"]
    assert (primary.url, primary.model_name, primary.built_with_key) == (US, "default", BOOT)

    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", FRESH)
    await bus.emit("token_refreshed", "openai_api_key")

    assert (primary.url, primary.model_name, primary.openai_config.api_key) == (US, "default", FRESH)
    assert (secondary.url, secondary.model_name, secondary.openai_config.api_key) == (EU, "fast", FRESH)
    assert primary.swaps == [FRESH] and secondary.swaps == [FRESH]


async def test_the_second_region_is_the_backup_from_the_moment_the_primary_is_somebody_elses(
    env: pytest.MonkeyPatch,
) -> None:
    """Two regions of the hosted service share one rank. Moved to Groq in Settings, the primary is asked first."""
    env.setattr(initializer_module, "OpenAICompatibleClient", _Client)
    _phone_env(env)
    bus, registry = ResourceSignalBus(), ServiceRegistry()
    initializer = _initializer(bus)
    initializer.service_registry = registry
    await initializer._initialize_llm_services(
        SimpleNamespace(services=SimpleNamespace(llm_endpoint=None, llm_model="", llm_max_retries=2))
    )

    async def rank_with(base_url: str) -> Priority:
        env.setenv("OPENAI_API_BASE", base_url)
        await bus.emit("token_refreshed", "openai_api_key")
        assert _named("ciris_primary").url == base_url
        return next(p.priority for p in registry._services[ServiceType.LLM] if p.instance.url == EU)

    assert await rank_with(US) is Priority.HIGH
    assert await rank_with(GROQ) is Priority.NORMAL
    registry.set_provider_priority("ciris_secondary", Priority.LOW, ServiceType.LLM)  # the person's own choice
    assert await rank_with(GROQ) is Priority.LOW, "a refresh alone changes no rank"
    assert await rank_with(US) is Priority.HIGH


async def test_a_secondary_with_its_own_key_is_built_with_it_and_does_not_listen(env: pytest.MonkeyPatch) -> None:
    _phone_env(env)
    env.setenv("CIRIS_OPENAI_API_BASE_2", GROQ)
    env.setenv("CIRIS_OPENAI_API_KEY_2", "gsk-the-secondarys-own-key")
    bus = ResourceSignalBus()
    await _boot(env, bus)
    secondary = _named("ciris_secondary")
    assert secondary.built_with_key == "gsk-the-secondarys-own-key"

    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", FRESH)
    await bus.emit("token_refreshed", "openai_api_key")
    assert secondary.swaps == [] and (secondary.url, secondary.model_name) == (GROQ, "fast")
    assert _named("ciris_primary").swaps == [FRESH]


async def test_every_replica_of_the_primary_follows_the_primarys_settings(env: pytest.MonkeyPatch) -> None:
    _phone_env(env)
    env.setenv("CIRIS_LLM_REPLICAS", "2")
    env.delenv("CIRIS_OPENAI_API_BASE_2")
    env.delenv("CIRIS_OPENAI_API_KEY_2")
    bus = ResourceSignalBus()
    await _boot(env, bus)
    assert [service.service_name for service in _Client.built] == ["ciris_primary", "ciris_primary_2"]

    env.setenv("OPENAI_MODEL", "a-model-chosen-in-settings")
    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", FRESH)
    await bus.emit("token_refreshed", "openai_api_key")
    for service in _Client.built:
        assert (service.url, service.model_name, service.swaps) == (US, "a-model-chosen-in-settings", [FRESH])


# ── (c) a provider added at runtime, or restored from its record ────────────


def _request(bus: Optional[ResourceSignalBus]) -> Any:
    monitor = SimpleNamespace(signal_bus=bus) if bus is not None else None
    state = SimpleNamespace(
        time_service=TimeService(), telemetry_service=None, resource_monitor=monitor, config_service=None, runtime=None
    )
    return SimpleNamespace(app=SimpleNamespace(state=state))


@pytest.fixture
def add_route(env: pytest.MonkeyPatch) -> _Registry:
    registry = _Registry()
    env.setattr(llm_routes, "get_global_registry", lambda: registry)
    env.setattr(llm_module, "OpenAICompatibleClient", _Client)

    async def persisted(**kwargs: Any) -> Any:
        return SimpleNamespace(success=True, graph_persisted=True, env_persisted=True, error=None)

    env.setattr(llm_routes, "persist_create_provider", persisted)
    return registry


async def test_a_proxy_provider_added_at_runtime_receives_a_refreshed_token_exactly_once(
    env: pytest.MonkeyPatch, add_route: _Registry
) -> None:
    bus = ResourceSignalBus()
    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", BOOT)
    body = AddProviderRequest(
        provider_id="openai_compatible",
        name="eu_proxy",
        base_url=EU,
        model="fast",
        api_key=BOOT,
        priority=ProviderPriority.NORMAL,
    )
    await llm_routes.add_provider(_request(bus), body)
    added = _named("eu_proxy")
    assert len(add_route.registered) == 1 and added.swaps == []

    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", FRESH)
    await bus.emit("token_refreshed", "openai_api_key")
    assert added.swaps == [FRESH], f"swapped {len(added.swaps)} times"
    assert added.circuit_breaker.resets == 1
    assert (added.url, added.model_name, added.openai_config.api_key) == (EU, "fast", FRESH)

    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", "token.an.hour.later")
    await bus.emit("token_refreshed", "openai_api_key")
    assert added.swaps == [FRESH, "token.an.hour.later"]


async def test_a_proxy_provider_added_with_a_stale_token_is_given_the_current_one(
    env: pytest.MonkeyPatch, add_route: _Registry
) -> None:
    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", BOOT)
    body = AddProviderRequest(
        provider_id="openai_compatible", name="eu_proxy", base_url=EU, model="fast", api_key=SETUP_DAY
    )
    await llm_routes.add_provider(_request(ResourceSignalBus()), body)
    assert _named("eu_proxy").openai_config.api_key == BOOT


async def test_a_provider_added_at_runtime_with_its_own_key_does_not_listen(
    env: pytest.MonkeyPatch, add_route: _Registry
) -> None:
    bus = ResourceSignalBus()
    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", BOOT)
    env.setenv("OPENAI_API_KEY", "the-primarys-key")
    body = AddProviderRequest(provider_id="groq", name="groq", base_url=GROQ, model="llama-4-scout", api_key="gsk-own")
    await llm_routes.add_provider(_request(bus), body)

    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", FRESH)
    await bus.emit("token_refreshed", "openai_api_key")
    added = _named("groq")
    assert added.swaps == [] and added.openai_config.api_key == "gsk-own"
    assert bus._handlers["token_refreshed"] == []


async def test_adding_a_provider_before_the_resource_monitor_exists_still_works(
    env: pytest.MonkeyPatch, add_route: _Registry
) -> None:
    """First-run setup serves this route with a minimal set of services."""
    body = AddProviderRequest(provider_id="openai_compatible", name="eu_proxy", base_url=EU, model="fast", api_key=BOOT)
    response = await llm_routes.add_provider(_request(None), body)
    assert response.data.success is True and len(add_route.registered) == 1


async def test_a_proxy_provider_restored_after_a_restart_is_given_todays_token_and_listens(
    env: pytest.MonkeyPatch,
) -> None:
    """Its record holds the token of the day it was added."""
    bus = ResourceSignalBus()
    env.setattr(initializer_module, "OpenAICompatibleClient", _Client)
    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", BOOT)
    records = {
        "eu_proxy": LLMProviderConfig(provider_id="openai_compatible", base_url=EU, model="fast", api_key=SETUP_DAY),
        "groq": LLMProviderConfig(provider_id="groq", base_url=GROQ, model="llama-4-scout", api_key="gsk-own"),
    }

    async def list_providers(config_service: Any) -> Dict[str, LLMProviderConfig]:
        return records

    env.setattr("ciris_engine.logic.persistence.llm_providers.list_providers", list_providers)
    await _initializer(bus)._load_persisted_runtime_llm_providers()

    restored, groq = _named("eu_proxy"), _named("groq")
    assert restored.openai_config.api_key == BOOT and restored.swaps == [BOOT]

    env.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", FRESH)
    await bus.emit("token_refreshed", "openai_api_key")
    assert restored.swaps == [BOOT, FRESH] and (restored.url, restored.model_name) == (EU, "fast")
    assert groq.swaps == [] and groq.openai_config.api_key == "gsk-own"


def test_every_place_that_builds_an_llm_service_lets_it_listen() -> None:
    """A new construction site that forgets is how (c) happened."""
    engine = Path(llm_module.__file__).resolve().parents[4]
    built_in: Dict[str, int] = {}
    for path in engine.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        count = len(re.findall(r"=\s*OpenAICompatibleClient\(", text))
        if count:
            built_in[str(path.relative_to(engine))] = count
    assert built_in == {
        "logic/runtime/service_initializer.py": 5,
        "logic/adapters/api/routes/system/llm_routes.py": 1,
    }, f"an LLM service is built somewhere new: {built_in}. It must call listen_for_token_refresh."
    boot = Path(initializer_module.__file__).read_text(encoding="utf-8")
    # primary, each replica (one loop), secondary, proxy fallback, restored provider
    assert len(re.findall(r"await self\._register_token_refresh\(", boot)) == 5
    assert "service.listen_for_token_refresh(signal_bus)" in Path(llm_routes.__file__).read_text(encoding="utf-8")
