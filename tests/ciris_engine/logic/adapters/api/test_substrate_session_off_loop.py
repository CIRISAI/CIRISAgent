"""A slow node must not stop the API: the session read runs off the event loop.

`ciris_server.resolve_bearer` blocks its caller until the node answers, with no
timeout. Both authenticators used to call it on the event loop, so one slow
answer stopped every request (a phone on 3.0.8: chat history waited 38 s).
Each test makes the node slow with a real blocking call and observes the loop.
"""

import asyncio
import threading
import time
from typing import Dict, List
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from ciris_engine.logic.adapters.api import auth as legacy_auth
from ciris_engine.logic.adapters.api.dependencies import auth as auth_dep

TOKEN = auth_dep.SUBSTRATE_SESSION_PREFIX + "wa-root-x:mac"
SESSION = {"wa_id": "wa-root-x", "role": "SYSTEM_ADMIN"}


class SlowNode:
    """Stands in for `resolve_substrate_session`: blocks its calling thread, counts calls."""

    def __init__(self, hold_s: float = 0.0, error: "HTTPException | None" = None) -> None:
        self.calls = 0
        self.threads: List[int] = []
        self.release = threading.Event()
        self.hold_s = hold_s
        self.error = error

    def __call__(self, token: str) -> Dict[str, str]:
        self.calls += 1
        self.threads.append(threading.get_ident())
        if self.hold_s:
            self.release.wait(self.hold_s)
        if self.error is not None:
            raise self.error
        return dict(SESSION)


async def _longest_loop_gap(until: "asyncio.Future[object]") -> float:
    """The longest time the loop went without running this coroutine, until `until` is done."""
    worst, last = 0.0, time.monotonic()
    while not until.done():
        await asyncio.sleep(0.01)
        now = time.monotonic()
        worst, last = max(worst, now - last), now
    return worst


@pytest.fixture(autouse=True)
def _no_reads_left_over():
    auth_dep._session_reads.clear()
    yield
    auth_dep._session_reads.clear()


@pytest.mark.asyncio
async def test_the_loop_keeps_turning_while_the_node_is_slow(monkeypatch: pytest.MonkeyPatch) -> None:
    node = SlowNode(hold_s=0.6)
    monkeypatch.setattr(auth_dep, "resolve_substrate_session", node)

    request = asyncio.ensure_future(auth_dep.get_auth_context(Mock(), f"Bearer {TOKEN}", Mock(spec=[])))
    gap = await _longest_loop_gap(request)
    ctx = await request

    assert ctx.user_id == "wa-root-x" and ctx.substrate_verified
    assert node.threads and node.threads[0] != threading.get_ident(), "the node read ran on the loop thread"
    assert gap < 0.3, f"the loop stopped for {gap:.2f} s while the node was answering"


@pytest.mark.asyncio
async def test_the_blocking_call_on_the_loop_is_what_this_test_would_catch(monkeypatch: pytest.MonkeyPatch) -> None:
    """The negative: the old shape (the sync handler called on the loop) fails the same measurement."""
    node = SlowNode(hold_s=0.6)
    monkeypatch.setattr(auth_dep, "resolve_substrate_session", node)

    async def old_shape() -> object:
        await asyncio.sleep(0.05)
        return auth_dep._handle_substrate_session_auth(Mock(), Mock(), TOKEN)

    request = asyncio.ensure_future(old_shape())
    gap = await _longest_loop_gap(request)
    await request
    assert gap >= 0.5, "the measurement cannot see a blocked loop, so the test above proves nothing"


@pytest.mark.asyncio
async def test_the_second_authenticator_is_off_the_loop_too(monkeypatch: pytest.MonkeyPatch) -> None:
    node = SlowNode(hold_s=0.6)
    monkeypatch.setattr(auth_dep, "resolve_substrate_session", node)
    request_obj = Mock()
    request_obj.app.state.authentication_service = Mock()
    request_obj.app.state.auth_service = Mock()
    token = Mock()
    token.credentials = TOKEN

    request = asyncio.ensure_future(legacy_auth.get_current_user(request_obj, token))
    gap = await _longest_loop_gap(request)
    user = await request

    assert user.user_id == "wa-root-x" and user.role == "SYSTEM_ADMIN"
    assert gap < 0.3, f"the loop stopped for {gap:.2f} s in get_current_user"


@pytest.mark.asyncio
async def test_requests_with_one_token_share_one_read_and_nothing_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    node = SlowNode(hold_s=0.3)
    monkeypatch.setattr(auth_dep, "resolve_substrate_session", node)

    answers = await asyncio.gather(*(auth_dep.resolve_substrate_session_off_loop(TOKEN) for _ in range(6)))
    assert node.calls == 1, "six requests with one token made more than one node read"
    assert all(a == SESSION for a in answers)
    answers[0]["role"] = "changed"
    assert answers[1]["role"] == "SYSTEM_ADMIN", "waiters share one dict"

    # Nothing is kept once the read ends: a logout is seen by the next request.
    await asyncio.sleep(0)
    assert auth_dep._session_reads == {}
    node.error = HTTPException(status_code=401, detail="Invalid session token")
    with pytest.raises(HTTPException) as refused:
        await auth_dep.resolve_substrate_session_off_loop(TOKEN)
    assert refused.value.status_code == 401 and node.calls == 2

    other = await asyncio.gather(
        auth_dep.resolve_substrate_session_off_loop(TOKEN + "a"),
        auth_dep.resolve_substrate_session_off_loop(TOKEN + "b"),
        return_exceptions=True,
    )
    assert node.calls == 4 and len(other) == 2, "different tokens must not share a read"


@pytest.mark.asyncio
async def test_a_verdict_reaches_every_waiter(monkeypatch: pytest.MonkeyPatch) -> None:
    node = SlowNode(hold_s=0.2, error=HTTPException(status_code=401, detail="Invalid session token"))
    monkeypatch.setattr(auth_dep, "resolve_substrate_session", node)
    results = await asyncio.gather(
        *(auth_dep.resolve_substrate_session_off_loop(TOKEN) for _ in range(3)), return_exceptions=True
    )
    assert node.calls == 1
    assert [getattr(r, "status_code", None) for r in results] == [401, 401, 401]


@pytest.mark.asyncio
async def test_a_node_that_does_not_answer_is_503_not_401_and_no_thread_per_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    node = SlowNode(hold_s=30)
    monkeypatch.setattr(auth_dep, "resolve_substrate_session", node)
    monkeypatch.setattr(auth_dep, "SUBSTRATE_SESSION_WAIT_SECONDS", 0.15)
    try:
        with caplog.at_level("WARNING", logger=auth_dep.__name__):
            for _ in range(4):
                with pytest.raises(HTTPException) as unjudged:
                    await auth_dep.resolve_substrate_session_off_loop(TOKEN)
                assert unjudged.value.status_code == 503, "a wait that ran out was answered as a refusal"
                assert unjudged.value.headers == {"Retry-After": "2"}
        assert node.calls == 1, "each waiting request started its own node read"
        assert any("did not judge" in r.message for r in caplog.records)
    finally:
        node.release.set()
    # When the node does answer, the read ends and the next request reads afresh.
    for _ in range(100):
        if not auth_dep._session_reads:
            break
        await asyncio.sleep(0.01)
    assert auth_dep._session_reads == {}
    assert await auth_dep.resolve_substrate_session_off_loop(TOKEN) == SESSION and node.calls == 2
