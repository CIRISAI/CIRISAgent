"""What a second reader found in the routes, after the list of who may ask for what was written.

Through the whole application: its middleware, its sessions, its routes. Only the services behind them are stood in for.
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, Tuple
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from ciris_engine.logic.adapters.api.app import create_app
from ciris_engine.logic.adapters.api.config import APIAdapterConfig
from ciris_engine.logic.adapters.api.routes import dsar, system_extensions, tickets
from ciris_engine.schemas.api.auth import UserRole
from ciris_engine.schemas.config.default_dsar_sops import DEFAULT_DSAR_SOPS
from ciris_engine.schemas.config.tickets import TicketsConfig
from ciris_engine.schemas.runtime.api import APIRole
from ciris_engine.schemas.services.budget_envelope import is_unapproved_proposal


class World:
    def __init__(self, **config: Any) -> None:
        settings = APIAdapterConfig(**{"rate_limit_enabled": False, **config})
        settings.host = "0.0.0.0"
        self.app = create_app(runtime=SimpleNamespace(agent_identity=None), adapter_config=settings)
        self.accounts = self.app.state.auth_service
        self.accounts._users_loaded = True
        self.people: Dict[str, Any] = {}
        for name, role in (("ana", "OBSERVER"), ("eve", "ADMIN"), ("own", "SYSTEM_ADMIN")):
            person = asyncio.run(self.accounts.create_user(name, f"{name}-password-1", APIRole(role)))
            self.accounts.store_api_key(f"ciris_{name}_key", person.wa_id, UserRole(role))
            self.people[name] = person
        self.client = TestClient(self.app, base_url="http://192.168.1.5:8080", raise_server_exceptions=False)

    def ask(self, who: str, method: str, path: str, body: Any = None) -> Any:
        return self.client.request(method, path, json=body, headers={"Authorization": f"Bearer ciris_{who}_key"})


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One that is set up, so that every route asks who is calling."""
    monkeypatch.setenv("CIRIS_HOME", str(tmp_path))
    monkeypatch.setenv("CIRIS_CONFIGURED", "true")
    monkeypatch.delenv("CIRIS_FORCE_FIRST_RUN", raising=False)
    (tmp_path / ".env").write_text('CIRIS_CONFIGURED="true"\n')


@pytest.fixture
def world(home: None) -> World:
    return World()


@pytest.mark.parametrize("who", ["ana", "eve"])
def test_who_was_removed_stays_out(world: World, who: str) -> None:
    """The answer said "deactivated", and a removed admin went on as an admin."""
    person = world.people[who]
    before = world.ask(who, "GET", "/v1/users/me/settings").status_code
    assert asyncio.run(world.accounts.verify_user_password(who, f"{who}-password-1"))

    assert world.ask("own", "DELETE", f"/v1/users/{person.wa_id}").status_code == 200

    assert before != 401 and world.ask(who, "GET", "/v1/users/me/settings").status_code == 401
    assert not asyncio.run(world.accounts.verify_user_password(who, f"{who}-password-1"))


def test_a_name_and_a_password_are_no_session(world: World) -> None:
    """They were taken on every route: a way to guess that no sign-in page could slow down."""
    headers = {"Authorization": "Bearer own:own-password-1"}
    assert world.client.get("/v1/users", headers=headers).status_code == 401


@pytest.mark.parametrize("current", ["", None, "wrong"])
def test_a_new_password_needs_the_present_one(world: World, current: Any) -> None:
    """Else a session somebody left open becomes an account of one's own."""
    ana = world.people["ana"].wa_id
    body = {"new_password": "another-password-1"}
    if current is not None:
        body["current_password"] = current
    assert world.ask("ana", "PUT", f"/v1/users/{ana}/password", body).status_code in (400, 422)
    right = {"new_password": "another-password-1", "current_password": "ana-password-1"}
    assert world.ask("ana", "PUT", f"/v1/users/{ana}/password", right).status_code == 200


def test_where_the_owner_lives_is_not_in_the_setup_page_for_everybody(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CIRIS_USER_CITY", "Lisbon")
    monkeypatch.setenv("CIRIS_USER_LATITUDE", "38.7")
    monkeypatch.setenv("CIRIS_USER_LONGITUDE", "-9.1")
    monkeypatch.setenv("CIRIS_USER_TIMEZONE", "Europe/Lisbon")
    monkeypatch.setenv("OPENAI_API_BASE", "http://ana:pw@192.168.7.7:11434/v1")
    monkeypatch.setenv("OPENAI_MODEL", "a-model")

    everybody = world.ask("ana", "GET", "/v1/setup/config").json()["data"]
    admin = world.ask("eve", "GET", "/v1/setup/config").json()["data"]

    assert everybody["llm_model"] == admin["llm_model"] == "a-model", "the app's badge needs it"
    told = {
        name for name, value in everybody.items() if name.startswith(("location", "timezone")) or "url" in name if value
    }
    assert told == set() and everybody["has_coordinates"] is False
    assert (admin["location_city"], admin["has_coordinates"]) == ("Lisbon", True)


def test_whether_a_message_costs_credits_is_told_to_everybody(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The app saw it by the address, which only an admin is told now."""
    from ciris_engine.config.ciris_services import get_all_proxy_endpoints

    monkeypatch.setenv("OPENAI_API_BASE", get_all_proxy_endpoints()[0].url + "/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "made-up")
    assert world.ask("ana", "GET", "/v1/setup/config").json()["data"]["llm_provider"] == "ciris_proxy"
    monkeypatch.setenv("OPENAI_API_BASE", "https://api.groq.com/openai/v1")
    assert world.ask("ana", "GET", "/v1/setup/config").json()["data"]["llm_provider"] != "ciris_proxy"


def test_the_prompts_are_not_in_an_observers_stream() -> None:
    """The snapshot was cleaned, and stood in the prompt of the same event as text."""
    home = "Front door: unlocked. 12 Harbour Street"
    events = [
        {"event_type": "llm_call", "prompt": home, "response_text": home, "prompt_tokens": 5, "model": "m"},
        {"event_type": "aspdma_result", "aspdma_prompt": home, "aspdma_system_prompt": home, "action_rationale": "why"},
        {"event_type": "snapshot_and_context", "system_snapshot": {"context_enrichment_results": {"home": home}}},
    ]
    shown = system_extensions._redact_observer_sensitive_data(events, {"ana"})
    assert "Harbour" not in repr(shown)
    assert (shown[0]["prompt_tokens"], shown[0]["model"], shown[1]["action_rationale"]) == (5, "m", "why")
    assert "Harbour" in repr(events), "the admins' stream is the same list"


@pytest.fixture
def requests(world: World, monkeypatch: pytest.MonkeyPatch) -> Iterator[Tuple[World, Dict[str, Dict[str, Any]]]]:
    """The rows of the tickets, as the store would get them."""
    rows: Dict[str, Dict[str, Any]] = {}

    def create(**row: Any) -> bool:
        rows[row["ticket_id"]] = {**row, "submitted_at": "2026-12-25T00:00:00+00:00", "deadline": None,
                                  "last_updated": "2026-12-25T00:00:00+00:00", "completed_at": None,
                                  "correlation_id": None, "agent_occurrence_id": "__shared__"}  # fmt: skip
        return True

    for module in (dsar, tickets):
        monkeypatch.setattr(module, "create_ticket", create)
        monkeypatch.setattr(module, "get_ticket", rows.get)
    monkeypatch.setattr(dsar, "_initialize_services", lambda _req: (None, None))
    monkeypatch.setattr(dsar, "_handle_delete_request", AsyncMock(return_value=None))
    sops = TicketsConfig(enabled=True, sops=DEFAULT_DSAR_SOPS).model_dump()
    entry = SimpleNamespace(value=SimpleNamespace(dict_value=sops))
    world.app.state.config_service = SimpleNamespace(get_config=AsyncMock(return_value=entry))
    yield world, rows


@pytest.mark.parametrize("door", ["/v1/dsar", "/v1/tickets"])
@pytest.mark.parametrize(
    "who, address, waits",
    [
        ("ana", "ben@example.org", True),
        ("ana", "Ana@Example.org ", False),  # what her sign-in says of her
        ("eve", "ben@example.org", False),
    ],
)
def test_a_request_in_somebody_elses_address_waits_for_the_owner(
    requests: Tuple[World, Dict[str, Dict[str, Any]]], door: str, who: str, address: str, waits: bool
) -> None:
    """The tools that look into connected databases find a person by the address."""
    world, rows = requests
    world.people["ana"].oauth_email = "ana@example.org"
    body: Dict[str, Any] = {"email": address}
    if door == "/v1/dsar":
        body.update(request_type="delete", user_identifier=world.people[who].wa_id)
    else:
        body.update(sop="DSAR_DELETE", metadata={"current_stage": "external_data_deletion", "__proposal__": None})

    answer = world.ask(who, "POST", door, body)

    assert answer.status_code in (200, 201), answer.text
    (row,) = rows.values()
    assert is_unapproved_proposal(row) is waits and (row["status"] == "blocked") is waits
    if waits:
        assert row["metadata"]["__proposal__"]["proposed_by"] == "signed_in_person"
        assert row["metadata"].get("current_stage") != "external_data_deletion", "nor does it begin at the end"


def test_a_number_tells_how_far_a_request_is_and_no_more(requests: Tuple[World, Dict[str, Dict[str, Any]]]) -> None:
    world, rows = requests
    world.ask("eve", "POST", "/v1/tickets", {"sop": "DSAR_ACCESS", "email": "ben@example.org", "notes": "Ben's words"})
    (number,) = rows
    assert len(number.rsplit("-", 1)[-1]) == 12

    answer = world.client.get(f"/v1/dsar/{number}")
    assert answer.status_code == 200 and "Ben's words" not in answer.text and "ben@" not in answer.text

    rows["SUPPORT-20261225-A1B2C3"] = {**rows[number], "ticket_id": "SUPPORT-20261225-A1B2C3", "ticket_type": "support"}
    assert world.client.get("/v1/dsar/SUPPORT-20261225-A1B2C3").status_code == 404


def test_a_path_that_ends_like_a_file_is_counted_too(home: None) -> None:
    """Anything after /v1/ is the interface: `/v1/memory/x.js` took as many guesses as somebody could send."""
    limited = World(rate_limit_enabled=True, rate_limit_per_minute=5)
    for path, stops in (("/v1/memory/x.js", True), ("/assets/app.js", False)):
        seen = {limited.client.get(path, headers={"Authorization": "Bearer nobody"}).status_code for _ in range(12)}
        assert (429 in seen) is stops, path
