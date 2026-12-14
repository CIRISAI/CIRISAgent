"""One token_refreshed signal: one key swap and one breaker reset per LLM service. One `.config_reload`: consumed once.

From the Client team's trace of a phone launch (CIRISClient#478), two questions about the agent's side.

9a. The log showed every `[LLM_TOKEN]` line twice per signal. On that phone it was two services, the primary and
`ciris_secondary`, each handling the signal once with identical lines (they are named now). But a real duplicate
existed beside it: a session that ran first-time setup also registered a second handler
(`billing_helpers.create_llm_token_handler`) that pushed the same token into every proxy service again and into
the primary a third time. That handler is gone; a service's own `handle_token_refreshed` is the one handler.

9b. The client now renews at launch and may write `.config_reload` before the watcher's first pass. A file is a
signal until it is removed, whenever it was written; the old `mtime <= last processed` test dropped some.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Tuple

import pytest

from ciris_engine.logic.runtime.billing_helpers import reinitialize_billing_provider
from ciris_engine.logic.runtime.service_initializer import ServiceInitializer
from ciris_engine.logic.services.infrastructure.resource_monitor import ResourceMonitorService, ResourceSignalBus
from ciris_engine.logic.services.lifecycle.time import TimeService
from ciris_engine.logic.services.runtime.llm_service.service import OpenAICompatibleClient, OpenAIConfig
from ciris_engine.schemas.services.resources_core import ResourceBudget

PROXY = "https://llm01.ciris-services-1.ai/v1"
TOKEN_VARS = ("CIRIS_BILLING_GOOGLE_ID_TOKEN", "CIRIS_BILLING_APPLE_ID_TOKEN", "CIRIS_BILLING_OAUTH_TOKEN")


class _Breaker:
    def __init__(self) -> None:
        self.resets = 0

    def reset(self) -> None:
        self.resets += 1

    def get_stats(self) -> dict[str, str]:
        return {"state": "closed"}


def _service(name: str, key: str = "expired.jwt.value", base_url: str = PROXY) -> Any:
    """A real OpenAICompatibleClient with its real update_api_key, counted."""
    service = OpenAICompatibleClient.__new__(OpenAICompatibleClient)
    service.service_name = name
    service.openai_config = OpenAIConfig(api_key=key, model_name="gpt-4o-mini", base_url=base_url)
    service.model_name = "gpt-4o-mini"
    service.client = SimpleNamespace(api_key=key, base_url=None)
    service.instruct_client = SimpleNamespace()
    service.circuit_breaker = _Breaker()
    service.swaps = []
    real = service.update_api_key

    def counted(new_key: str) -> None:
        service.swaps.append(new_key)
        real(new_key)

    service.update_api_key = counted
    return service


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*TOKEN_VARS, "OPENAI_API_BASE", "OPENAI_API_KEY"):
        monkeypatch.setenv(name, "")  # recorded, so a value a test writes straight into os.environ is undone
        monkeypatch.delenv(name)


# ── 9a: one signal, one swap, one reset ─────────────────────────────────────


async def test_one_signal_swaps_each_proxy_service_once_in_a_session_that_ran_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The start path that had two handlers for the job: LLM init, then resume_from_first_run's billing step."""
    bus = ResourceSignalBus()
    primary, secondary = _service("llm_service"), _service("ciris_secondary")
    for service in (primary, secondary):  # as ServiceInitializer registers each where it creates it
        bus.register("token_refreshed", service.handle_token_refreshed)

    monitor = SimpleNamespace(signal_bus=bus, credit_provider=None)
    runtime = SimpleNamespace(
        service_initializer=SimpleNamespace(resource_monitor_service=monitor),
        service_registry=SimpleNamespace(get_services_by_type=lambda _type: [primary, secondary]),
        llm_service=primary,
    )
    monkeypatch.setenv("OPENAI_API_BASE", PROXY)
    monkeypatch.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", "expired.jwt.value")
    billing = SimpleNamespace(tokens=[], update_google_id_token=lambda token: billing.tokens.append(token))
    monkeypatch.setattr("ciris_engine.logic.runtime.billing_helpers.create_billing_provider", lambda token: billing)
    await reinitialize_billing_provider(runtime)

    monkeypatch.delenv("OPENAI_API_BASE")  # the base URL is not what this is about
    monkeypatch.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", "fresh.jwt.value")
    await bus.emit("token_refreshed", "openai_api_key")

    for service in (primary, secondary):
        assert service.swaps == [
            "fresh.jwt.value"
        ], f"{service.service_name} swapped its key {len(service.swaps)} times"
        assert service.circuit_breaker.resets == 1, f"{service.service_name}: {service.circuit_breaker.resets} resets"
        assert service.openai_config.api_key == "fresh.jwt.value"
    assert billing.tokens == ["fresh.jwt.value"], "the billing provider has its own handler, and it still runs"


async def test_a_handler_registered_twice_is_called_once() -> None:
    bus = ResourceSignalBus()
    service = _service("llm_service")
    bus.register("token_refreshed", service.handle_token_refreshed)
    bus.register("token_refreshed", service.handle_token_refreshed)  # a second start path, the same service
    os.environ["CIRIS_BILLING_GOOGLE_ID_TOKEN"] = "fresh.jwt.value"
    await bus.emit("token_refreshed", "openai_api_key")
    assert service.swaps == ["fresh.jwt.value"] and service.circuit_breaker.resets == 1


async def test_two_services_are_two_handlers() -> None:
    """The negative of the dedupe: it must not fold two different services into one."""
    bus = ResourceSignalBus()
    primary, secondary = _service("llm_service"), _service("ciris_secondary")
    bus.register("token_refreshed", primary.handle_token_refreshed)
    bus.register("token_refreshed", secondary.handle_token_refreshed)
    os.environ["CIRIS_BILLING_GOOGLE_ID_TOKEN"] = "fresh.jwt.value"
    await bus.emit("token_refreshed", "openai_api_key")
    assert primary.swaps == secondary.swaps == ["fresh.jwt.value"]


async def test_each_services_lines_name_the_service(caplog: pytest.LogCaptureFixture) -> None:
    """Two services logging identical lines 1 ms apart is what read as one service handling the signal twice."""
    service = _service("ciris_secondary")
    os.environ["CIRIS_BILLING_GOOGLE_ID_TOKEN"] = "fresh.jwt.value"
    with caplog.at_level("INFO"):
        await service.handle_token_refreshed("token_refreshed", "openai_api_key")
    received = [r.getMessage() for r in caplog.records if "received token_refreshed" in r.getMessage()]
    assert received and "ciris_secondary" in received[0]


# ── registration: once, and caught up with a token that arrived during boot ─


def _initializer(bus: ResourceSignalBus) -> ServiceInitializer:
    initializer = ServiceInitializer.__new__(ServiceInitializer)
    initializer.resource_monitor_service = SimpleNamespace(signal_bus=bus)  # type: ignore[assignment]
    return initializer


async def test_registering_a_service_twice_leaves_one_handler() -> None:
    bus = ResourceSignalBus()
    initializer, service = _initializer(bus), _service("llm_service")
    os.environ["CIRIS_BILLING_GOOGLE_ID_TOKEN"] = "expired.jwt.value"
    assert await initializer._register_token_refresh(service) is True
    assert await initializer._register_token_refresh(service) is True
    assert service.swaps == [], "the env holds what the service holds: nothing to catch up on"
    os.environ["CIRIS_BILLING_GOOGLE_ID_TOKEN"] = "fresh.jwt.value"
    await bus.emit("token_refreshed", "openai_api_key")
    assert service.swaps == ["fresh.jwt.value"] and service.circuit_breaker.resets == 1


async def test_a_token_that_arrived_while_the_service_was_starting_is_picked_up_at_registration() -> None:
    """The watcher consumed `.config_reload` between this service being built and being registered."""
    bus = ResourceSignalBus()
    initializer, service = _initializer(bus), _service("llm_service", key="expired.jwt.value")
    os.environ["CIRIS_BILLING_GOOGLE_ID_TOKEN"] = "fresh.jwt.value"  # reloaded from .env; nobody was listening
    await initializer._register_token_refresh(service)
    assert service.swaps == ["fresh.jwt.value"] and service.circuit_breaker.resets == 1


async def test_a_service_that_is_not_on_the_proxy_is_not_handed_a_proxy_token() -> None:
    bus = ResourceSignalBus()
    initializer = _initializer(bus)
    service = _service("llm_service", key="sk-byok", base_url="https://api.openai.com/v1")
    os.environ["CIRIS_BILLING_GOOGLE_ID_TOKEN"] = "fresh.jwt.value"
    await initializer._register_token_refresh(service)
    assert service.swaps == [] and service.openai_config.api_key == "sk-byok"


async def test_without_a_resource_monitor_nothing_is_registered() -> None:
    initializer = ServiceInitializer.__new__(ServiceInitializer)
    initializer.resource_monitor_service = None
    assert await initializer._register_token_refresh(_service("llm_service")) is False


# ── 9b: `.config_reload` is consumed exactly once, whenever it was written ──


class _Home:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.dir = tmp_path
        self.signal = tmp_path / ".config_reload"
        self.env = tmp_path / ".env"
        self.emitted: List[Tuple[str, str]] = []
        monkeypatch.setenv("CIRIS_HOME", str(tmp_path))
        monkeypatch.delenv("H310_TOKEN", raising=False)
        self.bus = ResourceSignalBus()

        async def heard(signal: str, resource: str) -> None:
            self.emitted.append((os.environ.get("H310_TOKEN", ""), resource))

        self.bus.register("token_refreshed", heard)
        self.monitor = ResourceMonitorService(
            budget=ResourceBudget(), db_path=str(tmp_path / "rm.db"), time_service=TimeService(), signal_bus=self.bus
        )

    def answer(self, token: str, mtime: float | None = None) -> None:
        """What the client does: write the token into .env, then write the signal."""
        self.env.write_text(f"H310_TOKEN={token}\n")
        self.signal.write_text("reload")
        if mtime is not None:
            os.utime(self.signal, (mtime, mtime))

    async def tick(self, times: int = 1) -> None:
        for _ in range(times):
            await self.monitor._check_token_refresh_signal()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Home:
    return _Home(tmp_path, monkeypatch)


async def test_a_signal_written_before_the_watcher_started_is_consumed_on_its_first_pass(home: _Home) -> None:
    """Old code handled this too (its mark started at 0); kept so it stays true."""
    home.answer("written-before-start", mtime=1_600_000_000)  # long before this process
    await home.tick(3)
    assert home.emitted == [("written-before-start", "openai_api_key")]
    assert not home.signal.exists(), "consumed means removed: a file from a previous process is acted on once"


async def test_a_signal_written_between_two_passes_is_consumed_once(home: _Home) -> None:
    await home.tick()
    assert home.emitted == []
    home.answer("between-passes")
    await home.tick(3)
    assert home.emitted == [("between-passes", "openai_api_key")] and not home.signal.exists()


async def test_a_second_signal_in_the_same_clock_tick_is_not_dropped(home: _Home) -> None:
    """Two answers with one mtime: the old `mtime <= last processed` test skipped the second and left it on disk."""
    home.answer("first", mtime=1_800_000_000)
    await home.tick()
    home.answer("second", mtime=1_800_000_000)
    await home.tick(3)
    assert [token for token, _ in home.emitted] == ["first", "second"]
    assert not home.signal.exists()


async def test_signals_after_the_clock_is_set_back_are_not_dropped(home: _Home) -> None:
    home.answer("before-the-step", mtime=1_800_000_000)
    await home.tick()
    home.answer("after-the-step", mtime=1_700_000_000)  # the device's clock moved back
    await home.tick(3)
    assert [token for token, _ in home.emitted] == ["before-the-step", "after-the-step"]
    assert not home.signal.exists()


async def test_a_signal_that_cannot_be_removed_is_acted_on_once_not_every_second(
    home: _Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reason there was an mtime mark at all: a file that stays must not reload the same token forever."""
    home.answer("stuck")
    real_unlink = Path.unlink

    def refused(self: Path, *args: Any, **kwargs: Any) -> None:
        if self.name == ".config_reload":
            raise PermissionError("read-only")
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refused)
    await home.tick(5)
    assert [token for token, _ in home.emitted] == ["stuck"]
    # ...and a new answer written over it is still a new signal.
    home.answer("written-over-it")
    await home.tick(5)
    assert [token for token, _ in home.emitted] == ["stuck", "written-over-it"]


async def test_a_signal_with_no_env_file_is_consumed_and_said_once(
    home: _Home, caplog: pytest.LogCaptureFixture
) -> None:
    """It used to be found, logged and left, once a second, for as long as the file stayed."""
    home.signal.write_text("reload")
    with caplog.at_level("INFO"):
        await home.tick(5)
    assert home.emitted == [] and not home.signal.exists()
    assert len([r for r in caplog.records if "client answered" in r.getMessage()]) == 1
