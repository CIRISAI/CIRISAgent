"""The balance: asked in the region that can answer, not asked in vain, and never shown as zero for want of an answer.

A region that is there and cannot serve answers 5xx, not with a timeout: agents stayed with the US through two outages
while the EU was healthy (#1106). A computer whose AI is the person's own provider asked every 30 seconds with a sign-in
from three weeks ago: an ERROR in the log and "your session has expired" each time (#1243).
"""

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterator, List

import httpx
import pytest

from ciris_engine.config.ciris_services import get_all_proxy_endpoints
from ciris_engine.logic.adapters.api.routes.billing import _refusal_for_non_answer
from ciris_engine.logic.registries import base as registries
from ciris_engine.logic.services.infrastructure.resource_monitor import ciris_billing_provider as billing
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.services.credit_gate import CreditAccount, CreditSpendRequest

US, EU = "https://us.invalid", "https://eu.invalid"
ACCOUNT = CreditAccount(provider="google", account_id="made-up")
Answer = Callable[[httpx.Request], httpx.Response]


def _balance(credits: int) -> httpx.Response:
    return httpx.Response(200, json={"credits_remaining": credits, "free_uses_remaining": 0})


def _refused(_: httpx.Request) -> httpx.Response:
    return httpx.Response(401, json={"detail": "token expired"})


class Billing:
    """Both regions of the billing service, and who was asked."""

    def __init__(self) -> None:
        self.asked: List[str] = []
        self.answers: Dict[str, Answer] = {"us.invalid": lambda _: _balance(7), "eu.invalid": lambda _: _balance(7)}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request.url.host[:2])
        return self.answers[request.url.host](request)

    def provider(self, **more: Any) -> billing.CIRISBillingProvider:
        provider = billing.CIRISBillingProvider(
            base_url=US, cache_ttl_seconds=0, fail_open=False, transport=httpx.MockTransport(self), **more
        )
        provider._fallback_url = EU
        return provider


@pytest.fixture
def service() -> Billing:
    return Billing()


@pytest.fixture(autouse=True)
def runs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Dict[Any, List[Any]]]:
    """What runs in this process: nothing hosted, unless a test puts it there. And one sign-in, the made-up one."""
    services: Dict[Any, List[Any]] = {}
    monkeypatch.setattr(registries, "get_global_registry", lambda: SimpleNamespace(_services=services))
    monkeypatch.setenv("CIRIS_HOME", str(tmp_path))
    for name in ("CIRIS_BILLING_GOOGLE_ID_TOKEN", "CIRIS_BILLING_APPLE_ID_TOKEN", "CIRIS_BILLING_OAUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("GOOGLE_ID_TOKEN", raising=False)
    yield services


@pytest.mark.parametrize("status", [500, 502, 503, 522])
async def test_a_region_that_cannot_serve_is_passed_over(service: Billing, status: int) -> None:
    service.answers["us.invalid"] = lambda _: httpx.Response(status, text="<html>Bad gateway</html>")
    result = await service.provider(api_key="k").check_credit(ACCOUNT)
    assert service.asked == ["us", "eu"]
    assert (result.has_credit, result.credits_remaining) == (True, 7)


async def test_a_charge_goes_to_the_other_region_with_the_same_key(service: Billing) -> None:
    keys: List[str] = []

    def note(request: httpx.Request, answer: httpx.Response) -> httpx.Response:
        import json

        keys.append(json.loads(request.content)["idempotency_key"])
        return answer

    service.answers = {
        "us.invalid": lambda r: note(r, httpx.Response(503)),
        "eu.invalid": lambda r: note(r, httpx.Response(201, json={"charge_id": "c1", "balance_after": 6})),
    }
    spent = await service.provider(api_key="k").spend_credit(
        ACCOUNT, CreditSpendRequest(amount_minor=1, currency="USD")
    )
    assert spent.succeeded and len(keys) == 2 and keys[0] == keys[1], "so that it can never be charged twice"


async def test_after_a_bad_minute_in_the_us_an_outage_in_the_eu_is_not_a_total_one(service: Billing) -> None:
    provider = service.provider(api_key="k")
    service.answers["us.invalid"] = lambda _: httpx.Response(503)
    await provider.check_credit(ACCOUNT)
    service.answers = {"us.invalid": lambda _: _balance(5), "eu.invalid": lambda _: httpx.Response(503)}
    service.asked.clear()

    result = await provider.check_credit(ACCOUNT)

    assert service.asked == ["eu", "us"], "the one that answered last first, and then the other"
    assert result.credits_remaining == 5


def _unreachable(_: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("no route")


def _too_slow(_: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("")


@pytest.mark.parametrize(
    "us, eu",
    [
        (_too_slow, _unreachable),
        (_too_slow, _too_slow),
        (lambda _: httpx.Response(502), lambda _: httpx.Response(502)),
        (lambda _: httpx.Response(502), _too_slow),
    ],
    ids=["slow and unreachable", "both slow", "both 502", "502 and slow"],
)
async def test_no_answer_from_anywhere_is_never_an_empty_wallet(service: Billing, us: Answer, eu: Answer) -> None:
    service.answers = {"us.invalid": us, "eu.invalid": eu}
    result = await service.provider(api_key="k").check_credit(ACCOUNT)
    refusal = _refusal_for_non_answer(result)
    assert refusal is not None and refusal.status_code == 503, "shown as 0 credits with a Buy button"


async def test_a_refused_sign_in_is_said_once_and_not_asked_with_again(service: Billing, caplog: Any) -> None:
    service.answers["us.invalid"] = _refused
    provider = service.provider(google_id_token="old")
    with caplog.at_level(logging.INFO):
        results = [await provider.check_credit(ACCOUNT) for _ in range(20)]

    assert service.asked == ["us"], "twenty looks at the balance, one request"
    assert all(
        (_refusal_for_non_answer(result) or SimpleNamespace(status_code=0)).status_code == 401 for result in results
    )
    told = [record for record in caplog.records if "refused the sign-in" in record.getMessage()]
    assert [record.levelname for record in told] == ["WARNING"]
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


async def test_a_new_sign_in_is_asked_with_at_once(service: Billing, monkeypatch: pytest.MonkeyPatch) -> None:
    service.answers["us.invalid"] = lambda r: _balance(3) if r.headers["authorization"].endswith("new") else _refused(r)
    provider = service.provider(google_id_token="old")
    await provider.check_credit(ACCOUNT)
    monkeypatch.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", "new")
    assert (await provider.check_credit(ACCOUNT)).credits_remaining == 3


async def test_the_same_one_is_tried_again_after_a_while(service: Billing, monkeypatch: pytest.MonkeyPatch) -> None:
    """A refusal can have been the billing service's own mistake."""
    clock = [1000.0]
    monkeypatch.setattr(billing.time, "monotonic", lambda: clock[0])
    service.answers["us.invalid"] = _refused
    provider = service.provider(google_id_token="old")
    await provider.check_credit(ACCOUNT)
    service.answers["us.invalid"] = lambda _: _balance(9)
    clock[0] += billing.REFUSED_AGAIN_AFTER_S + 1
    assert (await provider.check_credit(ACCOUNT)).credits_remaining == 9


def _llm(address: str) -> Any:
    return SimpleNamespace(instance=SimpleNamespace(openai_config=SimpleNamespace(base_url=address)))


class CIRISHostedToolService:
    """Stands for the hosted tools, which sign in with the same token."""


@pytest.mark.parametrize(
    "running, asked_for",
    [
        ({ServiceType.LLM: [_llm("https://api.groq.com/openai/v1")]}, False),
        ({ServiceType.LLM: [_llm(get_all_proxy_endpoints()[0].url + "/v1")]}, True),
        ({ServiceType.TOOL: [SimpleNamespace(instance=CIRISHostedToolService())]}, True),
        ({}, False),
    ],
    ids=["one's own provider", "the hosted AI", "the hosted tools", "nothing"],
)
async def test_the_app_is_asked_to_sign_in_only_for_something_that_needs_it(
    service: Billing, runs: Dict[Any, List[Any]], tmp_path: Path, running: Dict[Any, List[Any]], asked_for: bool
) -> None:
    runs.update(running)
    service.answers["us.invalid"] = _refused
    await service.provider(google_id_token="old").check_credit(ACCOUNT)
    assert bool(list(tmp_path.rglob(".token_refresh_needed"))) is asked_for
