"""The tool grant is resolved after every tool service has registered (Market 4, RATCHET 46474669073).

On a restart the grant step ran in the SERVICES phase, before Build Components
registers the core tool services. It resolved only the adapters' six tools, and
every task issued from that cache was refused ``create_ticket`` by the dispatch
gate. These tests pin the order, the post-setup prime, and the sync-path refresh.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import MagicMock

import pytest

from ciris_engine.logic.infrastructure.authorization import enabled_tools
from ciris_engine.logic.infrastructure.authorization.envelope_issuer import issue_deployment_envelope_from_cache
from ciris_engine.logic.runtime.ciris_runtime import CIRISRuntime
from ciris_engine.logic.runtime.initialization_steps import prime_tool_envelope_grant
from ciris_engine.schemas.services.operations import InitializationPhase


class _Registry:
    def __init__(self, names: List[str]) -> None:
        self.names = list(names)

    async def get_all_tool_info(self, handler_name: str = "default") -> List[Any]:
        return [SimpleNamespace(name=n) for n in self.names]


@pytest.fixture(autouse=True)
def _clean_cache() -> Any:
    enabled_tools.reset_enabled_tools_cache()
    yield
    enabled_tools.reset_enabled_tools_cache()


def _registered_steps() -> List[tuple]:
    runtime = object.__new__(CIRISRuntime)
    init = MagicMock()
    steps: List[tuple] = []
    init.register_step.side_effect = lambda phase, name, handler, **kw: steps.append((phase, name))
    runtime._register_initialization_steps(init)
    return steps


def test_grant_is_primed_after_build_components_and_before_adapter_connections() -> None:
    steps = _registered_steps()
    names = [n for _, n in steps]
    prime = names.index("Prime Tool Envelope Grant")
    assert prime > names.index("Build Components"), "core tool services register in Build Components"
    assert prime < names.index("Start Adapter Connections"), "adapters may create tasks once connected"
    assert dict((n, p) for p, n in steps)["Prime Tool Envelope Grant"] == InitializationPhase.COMPONENTS


@pytest.mark.asyncio
async def test_after_setup_primes_even_though_the_boot_was_first_run() -> None:
    registry = _Registry(["create_ticket", "curl"])
    runtime = SimpleNamespace(_boot_first_run=True, bus_manager=SimpleNamespace(tool=registry))
    await prime_tool_envelope_grant(runtime)
    assert enabled_tools.cached_enabled_tools() is None, "a first-run boot runs no tasks, so it skips"
    await prime_tool_envelope_grant(runtime, after_setup=True)
    assert enabled_tools.cached_enabled_tools() == frozenset({"create_ticket", "curl"})


@pytest.mark.asyncio
async def test_sync_issuance_refreshes_a_stale_grant() -> None:
    registry = _Registry(["curl", "http_get"])
    enabled_tools.register_tool_name_source(registry)
    await enabled_tools.prime_enabled_tools(force=True)
    registry.names.append("create_ticket")  # a tool service registers after the prime
    enabled_tools._CACHED_AT -= enabled_tools.DEFAULT_TTL_SECONDS + 1  # the cache is now stale

    first = issue_deployment_envelope_from_cache(task_id="t1")
    assert "create_ticket" not in first.granted_tools  # issued from the stale cache
    for _ in range(3):
        await asyncio.sleep(0)  # let the background sweep run
    second = issue_deployment_envelope_from_cache(task_id="t2")
    assert "create_ticket" in second.granted_tools


@pytest.mark.asyncio
async def test_fresh_cache_does_not_sweep() -> None:
    registry = _Registry(["curl"])
    enabled_tools.register_tool_name_source(registry)
    await enabled_tools.prime_enabled_tools(force=True)
    registry.names.append("create_ticket")
    issue_deployment_envelope_from_cache(task_id="t1")
    await asyncio.sleep(0)
    assert enabled_tools.cached_enabled_tools() == frozenset({"curl"})
