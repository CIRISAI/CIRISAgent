"""Stands in for the open services on the internet (weather, maps, search).

It gives the answers a test puts in, writes down what was asked, and refuses everything else: no test may ask a real one.
"""

import json
from typing import Any, Callable, Iterator, List, Tuple, Union

import httpx
import pytest

from ciris_engine.logic.utils import open_services

Body = Union[str, bytes, dict, list]


class OpenAnswers:
    def __init__(self) -> None:
        self.asked: List[httpx.Request] = []
        self.waits: List[float] = []
        self._given: List[Tuple[str, Callable[[httpx.Request], httpx.Response]]] = []

    def give(self, address: str, body: Body = b"", status: int = 200, **headers: str) -> None:
        """What is answered to every address that begins like this. The last one given counts."""
        content = (
            body if isinstance(body, bytes) else body.encode() if isinstance(body, str) else json.dumps(body).encode()
        )
        said = {name.replace("_", "-"): value for name, value in headers.items()}
        self._given.append((address, lambda request: httpx.Response(status, content=content, headers=said)))

    def give_by(self, address: str, answer: Callable[[httpx.Request], httpx.Response]) -> None:
        self._given.append((address, answer))

    def questions(self, part: str = "") -> List[str]:
        """The addresses that were asked, in their order."""
        return [url for url in (str(request.url) for request in self.asked) if part in url]

    def params(self, part: str) -> List[Any]:
        return [dict(request.url.params) for request in self.asked if part in str(request.url)]

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request)
        for address, answer in reversed(self._given):
            if str(request.url).startswith(address):
                return answer(request)
        raise httpx.ConnectError("nobody there", request=request)

    def client(self, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self._answer), follow_redirects=True)

    async def wait(self, seconds: float) -> None:
        self.waits.append(seconds)


@pytest.fixture
def open_answers(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Iterator[OpenAnswers]:
    """The open services as a test wants them, a person who has said nothing about themselves, and nothing kept."""
    answers = OpenAnswers()
    monkeypatch.setattr(open_services, "_client", answers.client)
    monkeypatch.setattr(open_services, "_wait", answers.wait)
    monkeypatch.setenv("CIRIS_HOME", str(tmp_path))
    monkeypatch.setenv("CIRIS_PREFERRED_LANGUAGE", "en")
    for name in ("CITY", "REGION", "COUNTRY", "LATITUDE", "LONGITUDE", "LOCATION", "TIMEZONE"):
        monkeypatch.delenv(f"CIRIS_USER_{name}", raising=False)
    for name in ("CIRIS_OPEN_SERVICES", "CIRIS_WEATHER_UNITS", "CIRIS_WEATHER_SOURCE"):
        monkeypatch.delenv(name, raising=False)
    open_services.forget_answers()
    yield answers
    open_services.forget_answers()
