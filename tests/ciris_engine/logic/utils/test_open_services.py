"""Asking the open services on the internet: politely, without a word about the person, and never guessing."""

import json
import re
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import List

import httpx
import pytest

from ciris_engine.logic.utils import open_services
from ciris_engine.logic.utils.open_services import SERVICES, NotAnswered, address_of, ask, user_agent
from tests.fixtures.open_services import OpenAnswers

MET = "https://api.met.no/weatherapi"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> List[float]:
    now = [1000.0]
    monkeypatch.setattr(open_services, "time", SimpleNamespace(monotonic=lambda: now[0]))
    return now


async def test_an_answer_is_good_as_long_as_the_service_says(open_answers: OpenAnswers, clock: List[float]) -> None:
    until = format_datetime(datetime.now(timezone.utc) + timedelta(hours=2), usegmt=True)
    open_answers.give(MET, {"n": 1}, expires=until, last_modified="Tue, 29 Dec 2026 01:15:40 GMT")
    assert (await ask("met_norway", "/x", {"lat": 1})).json_object() == {"n": 1}
    clock[0] += 7000
    await ask("met_norway", "/x", {"lat": 1})
    assert len(open_answers.asked) == 1

    # After that it is asked whether anything has changed, and nothing has.
    clock[0] += 400
    open_answers.give(MET, status=304)
    assert (await ask("met_norway", "/x", {"lat": 1})).json_object() == {"n": 1}
    assert open_answers.asked[-1].headers["if-modified-since"] == "Tue, 29 Dec 2026 01:15:40 GMT"


async def test_a_service_that_refuses_is_left_alone(open_answers: OpenAnswers, clock: List[float]) -> None:
    open_answers.give(MET, status=429, retry_after="600")
    with pytest.raises(NotAnswered, match="MET Norway takes no more questions"):
        await ask("met_norway", "/x")
    open_answers.give(MET, {"n": 2})
    clock[0] += 599
    with pytest.raises(NotAnswered):
        await ask("met_norway", "/y")
    assert len(open_answers.asked) == 1
    clock[0] += 2
    assert (await ask("met_norway", "/y")).json_object() == {"n": 2}


async def test_without_a_network_nobody_waits_again_and_again(open_answers: OpenAnswers, clock: List[float]) -> None:
    for _ in range(5):
        with pytest.raises(NotAnswered, match="can't be reached"):
            await ask("met_norway", "/x")
    assert len(open_answers.asked) == 2
    clock[0] += 61
    open_answers.give(MET, {"n": 1})
    assert (await ask("met_norway", "/x")).json_object() == {"n": 1}


async def test_what_it_said_earlier_is_handed_out_as_old(open_answers: OpenAnswers, clock: List[float]) -> None:
    open_answers.give(MET, {"n": 1})
    assert not (await ask("met_norway", "/x")).old
    clock[0] += SERVICES["met_norway"].keep + 1
    open_answers.give(MET, status=500)
    later = await ask("met_norway", "/x")
    assert later.old
    assert later.json_object() == {"n": 1}


async def test_the_pause_a_service_asks_for_is_kept(open_answers: OpenAnswers, clock: List[float]) -> None:
    open_answers.give("https://nominatim.openstreetmap.org", [])
    await ask("nominatim", "/search", {"q": "a"})
    await ask("nominatim", "/search", {"q": "b"})
    assert open_answers.waits == [pytest.approx(SERVICES["nominatim"].pause)]
    assert SERVICES["nominatim"].pause >= 1  # https://operations.osmfoundation.org/policies/nominatim/


async def test_nobody_is_told_who_asks(open_answers: OpenAnswers) -> None:
    open_answers.give(MET, {})
    await ask("met_norway", "/x")
    sent = open_answers.asked[0].headers
    assert re.fullmatch(r"CIRIS/\d+\.\d+\.\d+ \(\+https://ciris\.ai\)", sent["user-agent"])
    assert "@" not in user_agent()
    assert not {"cookie", "referer", "authorization"} & set(sent)


async def test_a_question_is_never_in_what_the_log_or_the_person_reads(open_answers: OpenAnswers) -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"no way to {request.url}")

    open_answers.give_by("https://photon.komoot.io", broken)
    with pytest.raises(NotAnswered) as refusal:
        await ask("photon", "/api/", {"q": "Ana's doctor"})
    assert str(refusal.value) == "Photon (komoot) can't be reached"


async def test_an_answer_without_an_end_is_not_read(open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(open_services, "_MOST_BYTES", 10)
    open_answers.give(MET, "x" * 11)
    with pytest.raises(NotAnswered, match="more than can be read"):
        await ask("met_norway", "/x")


def test_an_address_can_be_changed_or_switched_off(open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch) -> None:
    home = Path(open_services.os.environ["CIRIS_HOME"])
    (home / "open_services.json").write_text(json.dumps({"photon": "https://places.example.org/", "osrm": ""}))
    assert address_of("photon") == "https://places.example.org"
    assert address_of("osrm") == ""
    monkeypatch.setenv("CIRIS_OPEN_SERVICES", json.dumps({"photon": "http://192.168.1.9:2322"}))
    assert address_of("photon") == "http://192.168.1.9:2322"
    # Not encrypted, and not in this network either
    monkeypatch.setenv("CIRIS_OPEN_SERVICES", json.dumps({"photon": "http://places.example.org"}))
    assert address_of("photon") == ""
    monkeypatch.setenv("CIRIS_OPEN_SERVICES", "no json")
    assert address_of("photon") == "https://places.example.org"


async def test_one_that_is_off_says_so(open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CIRIS_OPEN_SERVICES", json.dumps({"photon": ""}))
    with pytest.raises(NotAnswered, match="Photon .* is switched off"):
        await ask("photon", "/api/")
    with pytest.raises(NotAnswered, match="your own SearXNG is not set up"):
        await ask("searxng", "/search")
    assert not open_answers.asked


def test_every_service_names_its_terms_and_its_credit() -> None:
    for service in SERVICES.values():
        assert service.credit
        assert not service.address or service.address.startswith("https://")
        assert service.terms or not service.address, service.name
