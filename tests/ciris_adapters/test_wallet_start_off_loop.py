"""The wallet adapter's start must not hold the event loop while it waits on CIRISVerify.

`_init_providers` polls the verifier for its key with `time.sleep`, up to 15 s
while attestation runs. Called on the loop, as it was, that stopped every API
answer for the whole wait (4.2 s on a phone; the stall watchdog named the frame).
"""

import asyncio
import threading
import time
from typing import List
from unittest.mock import AsyncMock, Mock

import pytest

from ciris_adapters.wallet.adapter import WalletAdapter


def _adapter(wait_s: float, threads: List[int]) -> WalletAdapter:
    adapter = WalletAdapter.__new__(WalletAdapter)
    adapter.adapter_config = Mock(provider_configs={})
    adapter._providers = {}
    adapter._wallet_initializing = False
    adapter._wallet_initialized = False
    adapter._running = False
    adapter.tool_service = Mock(start=AsyncMock())

    def init_providers() -> None:
        threads.append(threading.get_ident())
        time.sleep(wait_s)  # the verifier's key wait

    adapter._init_providers = init_providers  # type: ignore[method-assign]
    adapter._register_balance_audit_callback = Mock()  # type: ignore[method-assign]
    return adapter


async def _longest_loop_gap(until: "asyncio.Future[None]") -> float:
    worst, last = 0.0, time.monotonic()
    while not until.done():
        await asyncio.sleep(0.01)
        now = time.monotonic()
        worst, last = max(worst, now - last), now
    return worst


@pytest.mark.asyncio
async def test_start_waits_for_the_verifier_off_the_event_loop() -> None:
    threads: List[int] = []
    adapter = _adapter(0.6, threads)

    start = asyncio.ensure_future(adapter.start())
    await asyncio.sleep(0.05)
    assert adapter._wallet_initializing and not adapter._wallet_initialized  # /v1/wallet/status says "initializing"
    gap = await _longest_loop_gap(start)
    await start

    assert threads and threads[0] != threading.get_ident(), "the verifier wait ran on the loop thread"
    assert gap < 0.3, f"the loop stopped for {gap:.2f} s while the wallet waited on the verifier"
    assert adapter._wallet_initialized and not adapter._wallet_initializing and adapter._running
    adapter.tool_service.start.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_measurement_sees_a_wait_on_the_loop() -> None:
    """The negative: the same wait made on the loop is what the test above would catch."""

    async def old_shape() -> None:
        await asyncio.sleep(0.05)
        time.sleep(0.6)

    blocked = asyncio.ensure_future(old_shape())
    assert await _longest_loop_gap(blocked) >= 0.5
