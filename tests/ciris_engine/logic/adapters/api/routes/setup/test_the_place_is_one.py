"""Where the person is stands in the settings, in the tools that run and in what the assistant has noted of them.

Up to 3.1.5 a new place went into the settings alone: tools that had come with the start went on speaking of the old one
until the next start, and the assistant was told of the old one for good. And it could not be taken back (CIRISAgent#1525).
"""

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional

import pytest
from dotenv import dotenv_values
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ciris_adapters.navigation.adapter import NavigationAdapter
from ciris_adapters.weather.adapter import WeatherAdapter
from ciris_engine.logic.adapters.api.dependencies import auth as auth_deps
from ciris_engine.logic.adapters.api.routes.setup import complete, llm_routes, location
from ciris_engine.logic.adapters.api.routes.setup.models import SetupCompleteRequest
from ciris_engine.logic.context import system_snapshot_helpers as helpers
from ciris_engine.logic.persistence import add_graph_node, get_graph_node
from ciris_engine.logic.persistence.models import graph
from ciris_engine.logic.registries.base import ServiceRegistry
from ciris_engine.logic.services.graph.memory_service import LocalGraphMemoryService
from ciris_engine.logic.services.lifecycle.time.service import TimeService
from ciris_engine.logic.utils import node_ownership
from ciris_engine.schemas.api.auth import AuthContext, UserRole
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.runtime.node_ownership import NodeOwnerRecord
from ciris_engine.schemas.runtime.system_context import UserProfile
from ciris_engine.schemas.services.authority_core import WARole
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType

OWNER, ADMIN = "wa-root-owner", "wa-2026-12-31-ADMIN1"
MUNICH: Dict[str, Any] = {"city": "Munich", "region": "Bavaria", "country": "Germany"}
MUNICH_AT = {"latitude": 48.1374, "longitude": 11.5755, "timezone": "Europe/Berlin"}
# Without a region: nothing of the one before may stay behind.
SINGAPORE: Dict[str, Any] = {
    "city": "Singapore",
    "country": "Singapore",
    "country_code": "SG",
    "latitude": 1.2897,
    "longitude": 103.8501,
    "timezone": "Asia/Singapore",
}
SETTINGS = [f"CIRIS_USER_{part}" for part in "CITY REGION COUNTRY LOCATION LATITUDE LONGITUDE TIMEZONE".split()]


class Home:
    """An assistant that was set up in Munich, with its tools running, and the app in front of it."""

    def __init__(
        self, env: Path, client: TestClient, runtime: SimpleNamespace, memory: LocalGraphMemoryService
    ) -> None:
        self.env, self.client, self.runtime, self.memory = env, client, runtime, memory

    def says(self, method: str, who: str = OWNER, place: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        answer = self.client.request(
            method, "/v1/setup/location", json=place, headers={"Authorization": f"Bearer {who}"}
        )
        assert answer.status_code == 200, answer.text
        said: Dict[str, Any] = answer.json()
        return said

    def services(self) -> List[Any]:
        return [p.instance for p in self.runtime.service_registry._services[ServiceType.TOOL]]

    async def noted(self, person: str = OWNER) -> Dict[str, Any]:
        """As the context of a thought reads it."""
        return dict(await helpers._query_user_preferences(person, self.memory))

    async def believed(self, person: str = OWNER) -> List[str]:
        """What each part takes for the person's place; empty for nothing."""
        tools = []
        for service in self.services():
            about = [t for t in await service.get_all_tool_info() if t.name.endswith(":my_location")]
            tools.append(about[0].description if about else "")
        profile = UserProfile(user_id=person, display_name="x", created_at=datetime.now(timezone.utc))
        known = get_graph_node(f"user/{person}", GraphScope.LOCAL)
        if known is not None:
            profile.location = helpers.extract_node_attributes(known).get("location")
        noted = helpers._merge_preferences_into_profile(profile, await self.noted(person))
        said = self.says("GET")
        return [said.get("display_name") or "", dotenv_values(self.env).get("CIRIS_USER_LOCATION") or "", *tools] + [
            noted.location or ""
        ]


def _note_of(node_id: str) -> Optional[Dict[str, Any]]:
    node = get_graph_node(node_id, GraphScope.LOCAL)
    return None if node is None else dict(helpers.extract_node_attributes(node))


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, test_db: str) -> Iterator[Home]:
    env, memory = tmp_path / ".env", LocalGraphMemoryService(db_path=test_db, time_service=TimeService())
    for key in SETTINGS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(location, "get_env_file_path", lambda: env)

    async def who(_request: Any, authorization: Optional[str], _service: Any) -> AuthContext:
        user = (authorization or "").removeprefix("Bearer ")
        if user not in (OWNER, ADMIN):
            raise HTTPException(status_code=401, detail="Missing authorization header")
        role = UserRole.SYSTEM_ADMIN if user == OWNER else UserRole.ADMIN
        return AuthContext(user_id=user, role=role, permissions=set(), authenticated_at=datetime.now(timezone.utc))

    monkeypatch.setattr(auth_deps, "get_auth_context", who)
    monkeypatch.setattr(auth_deps, "get_auth_service", lambda _request: None)
    monkeypatch.setattr(llm_routes, "_is_setup_allowed_without_auth", lambda: False)

    setup = SetupCompleteRequest(
        llm_provider="openai",
        llm_api_key="sk-test",
        admin_username="ana",
        preferred_language="de",
        **{f"location_{key}": value for key, value in {**MUNICH, **MUNICH_AT}.items() if key != "timezone"},
        timezone=MUNICH_AT["timezone"],
    )
    with env.open("w", encoding="utf-8") as file:
        file.write('CIRIS_CONFIGURED="true"\n')
        complete._write_location_config(file, setup)
    for key, value in dotenv_values(env).items():
        if key in SETTINGS:
            monkeypatch.setenv(key, value or "")
    complete._store_user_preferences(OWNER, setup)

    registry = ServiceRegistry()
    for tools in (
        *WeatherAdapter(None).get_services_to_register(),
        *NavigationAdapter(None).get_services_to_register(),
    ):
        registry.register_service(tools.service_type, tools.provider, tools.priority, tools.capabilities)
    runtime = SimpleNamespace(service_registry=registry)
    app = FastAPI()
    app.state.runtime = runtime
    app.include_router(location.router, prefix="/v1/setup")
    cache = helpers.get_enrichment_cache()
    cache.clear()
    for key in ("weather:weather:my_location", "navigation:navigation:my_location", "home_assistant:ha_list_entities"):
        cache.set(key, {"place": "Munich"})
    # What a test puts into the environment through the route is gone after it: monkeypatch has noted these names.
    yield Home(env, TestClient(app), runtime, memory)
    cache.clear()


@pytest.mark.asyncio
async def test_a_new_place_is_the_place_everywhere(home: Home) -> None:
    assert all("Munich" in place for place in await home.believed())
    assert home.says("POST", place=SINGAPORE)["success"] is True

    believed = await home.believed()
    assert all("Singapore" in place and "Munich" not in place for place in believed), believed
    noted = _note_of(f"preferences/{OWNER}")
    assert noted is not None, "the rest of the note stays"
    assert noted["preferred_language"] == "de", "the rest of the note stays"
    assert noted["location"] == "Singapore, Singapore"
    assert noted["location_region"] is None
    assert (noted["location_latitude"], noted["timezone"]) == (1.2897, "Asia/Singapore")
    assert list(helpers.get_enrichment_cache().get_all_entries()) == ["home_assistant:ha_list_entities"]


@pytest.mark.asyncio
async def test_it_can_be_taken_back(home: Home) -> None:
    said = home.says("DELETE")
    assert (said["success"], said["location_display"]) == (True, "")

    assert await home.believed() == ["", "", "", "", ""]
    assert home.says("GET")["configured"] is False
    settings = dotenv_values(home.env)
    assert settings["CIRIS_CONFIGURED"] == "true"
    assert not any(settings.get(key) for key in SETTINGS)
    noted = _note_of(f"preferences/{OWNER}")
    assert noted is not None, noted
    assert noted.pop("preferred_language") == "de", noted
    assert not any(noted.values()), noted
    assert list(helpers.get_enrichment_cache().get_all_entries()) == ["home_assistant:ha_list_entities"]

    assert home.says("DELETE")["success"] is True, "that there is none is no error"
    assert home.says("POST", place=SINGAPORE)["success"] is True
    assert all("Singapore" in place for place in await home.believed())


@pytest.mark.asyncio
async def test_what_the_person_has_said_in_their_own_settings_goes_with_it(home: Home) -> None:
    person = GraphNode(
        id=f"user/{OWNER}",
        type=NodeType.USER,
        scope=GraphScope.LOCAL,
        attributes={"location": "Munich", "user_preferred_name": "Ana"},
    )
    add_graph_node(person, TimeService())
    home.says("DELETE")
    assert (await home.believed())[-1] == ""
    known = _note_of(f"user/{OWNER}")
    assert known is not None
    assert known["user_preferred_name"] == "Ana"


@pytest.mark.asyncio
async def test_taking_back_what_was_never_said_makes_no_note(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    async def not_the_owner(_user: str) -> bool:
        return True

    monkeypatch.setattr(node_ownership, "is_node_owner", not_the_owner)
    assert home.says("DELETE", who=ADMIN)["success"] is True
    assert _note_of(f"preferences/{ADMIN}") is None
    assert _note_of(f"user/{ADMIN}") is None


@pytest.mark.asyncio
async def test_an_admin_sets_the_owners_place_and_not_their_own(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    async def is_owner(user: str) -> bool:
        return user == OWNER

    async def record() -> NodeOwnerRecord:
        now = datetime.now(timezone.utc)
        return NodeOwnerRecord(
            wa_id=OWNER, name="ana", role=WARole.ROOT, created_at=now, auth_type="standard", has_password=True
        )

    monkeypatch.setattr(node_ownership, "is_node_owner", is_owner)
    monkeypatch.setattr(node_ownership, "read_owner_record", record)
    assert home.says("POST", who=ADMIN, place=SINGAPORE)["success"] is True
    assert all("Singapore" in place for place in await home.believed())
    assert _note_of(f"preferences/{ADMIN}") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("method,place", [("POST", SINGAPORE), ("DELETE", None)])
async def test_a_no_leaves_everything_as_it_was(
    home: Home, monkeypatch: pytest.MonkeyPatch, method: str, place: Optional[Dict[str, Any]]
) -> None:
    """Not half of it: a person who hears "done" may rely on it, and one who hears a no asks again."""
    before = home.env.read_text(encoding="utf-8")

    def full(*_: Any) -> bool:
        raise OSError("database or disk is full")

    with monkeypatch.context() as broken:
        broken.setattr(graph, "_write_node", full)
        said = home.says(method, place=place)
    assert said["success"] is False
    assert "full" not in said["message"]
    assert home.env.read_text(encoding="utf-8") == before
    assert all("Munich" in where for where in await home.believed())
    assert home.says(method, place=place)["success"] is True


@pytest.mark.asyncio
async def test_a_home_whose_place_was_changed_before_the_update(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its settings say Singapore, the note of the setup still Munich."""
    monkeypatch.setenv("CIRIS_USER_LOCATION", "Singapore, Singapore")
    monkeypatch.setenv("CIRIS_USER_TIMEZONE", "Asia/Singapore")
    noted = await home.noted()
    assert (noted["location"], noted["timezone"]) == ("Singapore, Singapore", "Asia/Singapore")

    # A note written since is as new as the settings, and it can come from another device of the person's.
    home.says("POST", place=SINGAPORE)
    monkeypatch.setenv("CIRIS_USER_LOCATION", "Munich, Bavaria, Germany")
    assert (await home.noted())["location"] == "Singapore, Singapore"


@pytest.mark.asyncio
async def test_somebody_who_gave_no_place_in_the_setup_is_told_nothing(home: Home) -> None:
    """The settings are the owner's: their place is never another person's."""
    note = GraphNode(
        id="preferences/ben",
        type=NodeType.CONCEPT,
        scope=GraphScope.LOCAL,
        attributes={"preferred_language": "it"},
        updated_by="setup_wizard",
    )
    add_graph_node(note, TimeService())
    assert await home.noted("ben") == {"preferred_language": "it"}
