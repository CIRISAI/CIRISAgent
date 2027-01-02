"""Setup completion runs one at a time: a double submit makes one owner, and both calls get the same answer (#1193).

Two `POST /v1/setup/complete` 64 ms apart each passed the first-run check before either had finished. Each made a ROOT
owner of the same name, and every login for that name was refused as ambiguous from then on.
"""

import asyncio
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from ciris_engine.logic.adapters.api.routes.setup import complete
from ciris_engine.logic.adapters.api.routes.setup.models import SetupCompleteRequest, SetupCompleteResponse
from ciris_engine.schemas.api.responses import SuccessResponse

_SETUP = dict(
    llm_provider="openai",
    llm_api_key="sk-test",
    admin_username="owner",
    admin_password="a-password-of-the-test",
)


def _asked(**changes: Any) -> SetupCompleteRequest:
    return SetupCompleteRequest(**{**_SETUP, **changes})


class _Setup:
    """The body of a completion, stood in for: it takes a moment, counts its runs and can be told to fail."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.runs: List[str] = []
        self.fail_next = False
        self.still_first_run = False
        monkeypatch.setattr(complete, "complete_setup", self._body)
        monkeypatch.setattr(complete, "require_setup_mode", self._first_run_rule)
        self.request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))

    async def _body(
        self, setup: SetupCompleteRequest, request: Any, tasks: Any
    ) -> SuccessResponse[SetupCompleteResponse]:
        self.runs.append(setup.admin_username)
        await asyncio.sleep(0.05)  # the other call arrives in here
        if self.fail_next:
            self.fail_next = False
            raise HTTPException(status_code=409, detail={"error": "node_unclaimed", "message": "claim the node first"})
        return SuccessResponse(
            data=SetupCompleteResponse(
                message=f"run {len(self.runs)}", config_path="/home/.env", username=setup.admin_username, next_steps=""
            )
        )

    async def _first_run_rule(self, request: Any) -> None:
        if not self.still_first_run:
            raise HTTPException(status_code=403, detail="Setup routes are only available during first-run setup")

    async def call(self, setup: SetupCompleteRequest) -> SuccessResponse[SetupCompleteResponse]:
        return await complete.complete_setup_one_at_a_time(setup, self.request, MagicMock())  # type: ignore[arg-type]

    @property
    def held(self) -> complete._Completions:
        return complete._completions_of(self.request.app)


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch) -> _Setup:
    return _Setup(monkeypatch)


@pytest.mark.asyncio
async def test_a_double_submit_completes_once_and_both_get_the_same_answer(setup: _Setup) -> None:
    first, second = await asyncio.gather(setup.call(_asked()), setup.call(_asked()))
    assert setup.runs == ["owner"], "one owner is made, not two of the same name"
    assert first.data.message == second.data.message == "run 1"


@pytest.mark.asyncio
async def test_three_at_once_complete_once(setup: _Setup) -> None:
    answers = await asyncio.gather(*(setup.call(_asked()) for _ in range(3)))
    assert setup.runs == ["owner"]
    assert {answer.data.message for answer in answers} == {"run 1"}


@pytest.mark.asyncio
async def test_another_request_that_waited_is_answered_like_any_call_after_setup(setup: _Setup) -> None:
    """It is not told "completed" for what was not applied, and it completes nothing itself."""
    first, second = await asyncio.gather(
        setup.call(_asked()), setup.call(_asked(admin_username="somebody-else")), return_exceptions=True
    )
    assert isinstance(first, SuccessResponse)
    assert isinstance(second, HTTPException) and second.status_code == 403
    assert setup.runs == ["owner"]


@pytest.mark.asyncio
async def test_another_password_is_another_request(setup: _Setup) -> None:
    first, second = await asyncio.gather(
        setup.call(_asked()), setup.call(_asked(admin_password="another-password")), return_exceptions=True
    )
    assert isinstance(second, HTTPException) and second.status_code == 403
    assert setup.runs == ["owner"]


@pytest.mark.asyncio
async def test_when_the_first_failed_the_waiting_call_is_its_own_try(setup: _Setup) -> None:
    setup.fail_next = True
    first, second = await asyncio.gather(setup.call(_asked()), setup.call(_asked()), return_exceptions=True)
    assert isinstance(first, HTTPException) and first.status_code == 409
    assert isinstance(second, SuccessResponse) and second.data.message == "run 2"
    assert setup.runs == ["owner", "owner"]


@pytest.mark.asyncio
async def test_calls_that_do_not_overlap_are_not_answered_from_an_earlier_one(setup: _Setup) -> None:
    """The first-run rule at the door is what answers a later call. This guard is for calls at the same moment."""
    await setup.call(_asked())
    await setup.call(_asked())
    assert setup.runs == ["owner", "owner"]


@pytest.mark.asyncio
async def test_nothing_of_a_request_is_kept_once_no_call_is_left(setup: _Setup) -> None:
    """A request carries passwords and keys. What is held while calls overlap is a keyed digest, and then nothing."""
    await asyncio.gather(setup.call(_asked()), setup.call(_asked()))
    assert setup.held.done is None and setup.held.active == 0
    setup.fail_next = True
    with pytest.raises(HTTPException):
        await setup.call(_asked())
    assert setup.held.done is None and setup.held.active == 0


@pytest.mark.asyncio
async def test_what_is_held_meanwhile_is_not_the_request(setup: _Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: List[Any] = []
    digest_of = complete._Completions.digest

    def looking(self: complete._Completions, asked: SetupCompleteRequest) -> bytes:
        seen.append(self.done)  # what is held at the moment a call compares itself with it
        return digest_of(self, asked)

    monkeypatch.setattr(complete._Completions, "digest", looking)
    await asyncio.gather(setup.call(_asked()), setup.call(_asked()))
    held = [one for one in seen if one is not None]
    assert len(held) == 1, "the waiting call found the first one's record"
    digest, answer = held[0]
    assert isinstance(digest, bytes) and len(digest) == 64
    assert b"a-password-of-the-test" not in digest and b"sk-test" not in digest
    assert "a-password-of-the-test" not in answer.model_dump_json()
    assert digest != digest_of(complete._Completions(), _asked()), "keyed per app: nobody else can make this digest"


def test_the_route_is_the_guarded_one_under_its_old_name() -> None:
    (route,) = [r for r in complete.router.routes if getattr(r, "path", "").endswith("/complete")]
    assert route.endpoint is complete.complete_setup_one_at_a_time
    assert route.name == "complete_setup", "the name clients' generated code is made from does not change"
