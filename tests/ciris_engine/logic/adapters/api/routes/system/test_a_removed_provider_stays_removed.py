"""What the list of AI providers shows after a removal is what the next start builds, and the key has left the file.

Up to 3.1.2 a removal of the main provider commented out the address of an old web page and nothing else. The key stayed
in the .env file, in plain text, and at the next start the provider was back and answering, with the person none the
wiser. Only a server on this very machine ("localhost") stayed away.

Everything here is the real thing: the file as setup writes it, the start that builds the providers from it, the route
the app calls, and then another start from what is left. Nothing is sent anywhere; no provider is ever asked.
"""

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List
from unittest.mock import patch

import pytest
from dotenv import dotenv_values
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ciris_engine.config.ciris_services import get_all_proxy_endpoints
from ciris_engine.logic.adapters.api.routes.system import llm_routes
from ciris_engine.logic.persistence import llm_providers
from ciris_engine.logic.registries.base import ServiceRegistry
from ciris_engine.logic.runtime.llm_order import is_hosted
from ciris_engine.logic.runtime.service_initializer import ServiceInitializer
from ciris_engine.logic.services.lifecycle.time import TimeService
from ciris_engine.logic.setup.wizard import render_env_file
from ciris_engine.logic.utils.env_file import env_line
from ciris_engine.schemas.runtime.enums import ServiceType
from tests.fixtures.node_models import NodeWithModels, node_in_this_process

KEY = "made-up-key-of-the-main-provider"
OTHER_KEY = "made-up-key-of-the-second-provider"
OLD_KEY = "made-up-key-of-a-provider-left-long-ago"
SIGNED_IN = env_line("CIRIS_BILLING_GOOGLE_ID_TOKEN", "made-up.id.token")
HOSTED = get_all_proxy_endpoints()[0].url.rstrip("/") + "/v1"
LLM_NAMES = ("LLM", "OPENAI", "ANTHROPIC", "GOOGLE", "GEMINI", "CIRIS_SERVICES", "CIRIS_PROXY", "BILLING")

#: The main provider as setup is given it (provider, address, model), and what the list calls it.
MAINS = {
    "a named one": (("groq", "https://api.groq.com/openai/v1", "a-model"), "openai_compatible_primary"),
    "OpenAI": (("openai", "", "gpt-4o-mini"), "openai_primary"),
    "Anthropic": (("anthropic", "", "a-model"), "anthropic_primary"),
    "Google": (("google", "", "a-model"), "google_primary"),
    "in the house": (("local", "http://192.168.7.7:11434/v1", "a-model"), "local_primary"),
    "on this machine": (("local", "http://localhost:11434/v1", "a-model"), "local_primary"),
}


class Graph:
    """What the graph keeps over a restart, as far as providers are in it."""

    def __init__(self) -> None:
        self.kept: Dict[str, Any] = {}

    async def get_config(self, key: str) -> Any:
        return SimpleNamespace(value=SimpleNamespace(dict_value=self.kept[key])) if key in self.kept else None

    async def set_config(self, key: str, value: Any, updated_by: str) -> None:
        self.kept[key] = value


class Home:
    """One home: its settings file, and the agent that is started from it."""

    def __init__(self, folder: Path) -> None:
        self.file = folder / ".env"
        self._outside = {name: value for name, value in os.environ.items() if not any(n in name for n in LLM_NAMES)}
        self.registry = ServiceRegistry()
        self.graph = Graph()

    def set_up(self, main: Any, more: str = "") -> None:
        provider, address, model = main
        self.file.write_text(render_env_file(provider, KEY, address, model)[1] + more, encoding="utf-8")

    def start(self) -> List[str]:
        """A new process: it knows what the file says and nothing of the one before."""
        os.environ.clear()
        os.environ.update(self._outside)
        os.environ.update({name: value for name, value in dotenv_values(self.file).items() if value is not None})
        initializer = ServiceInitializer.__new__(ServiceInitializer)
        parts: Dict[str, Any] = {
            "service_registry": ServiceRegistry(),
            "resource_monitor_service": None,
            "telemetry_service": None,
            "time_service": TimeService(),
            "config_service": self.graph,
            "llm_service": None,
            "_skip_llm_init": False,
            "_services_started_count": 0,
        }
        for name, value in parts.items():
            setattr(initializer, name, value)
        config = SimpleNamespace(services=SimpleNamespace(llm_endpoint=None, llm_model="", llm_max_retries=2))

        async def build() -> None:
            await initializer._initialize_llm_services(config)
            await initializer._add_the_providers_from_settings()

        asyncio.run(build())
        self.registry = parts["service_registry"]
        return self.providers()

    def providers(self) -> List[str]:
        return sorted(provider.name for provider in self.registry._services.get(ServiceType.LLM, []))

    def remove(self, name: str) -> Dict[str, Any]:
        """What the app does when the person presses the bin beside a provider."""
        return self._ask("DELETE", f"/llm/providers/{name}")

    def turn_the_hosted_ai_off(self) -> Dict[str, Any]:
        return self._ask("POST", "/llm/ciris-services/disable")

    def turn_the_hosted_ai_on(self) -> Dict[str, Any]:
        return self._ask("POST", "/llm/ciris-services/enable")

    def add(self, name: str) -> None:
        """As the app does: it files every one as "last resort" and offers no choice."""
        body = {"provider_id": "groq", "base_url": "https://api.groq.com/openai/v1", "model": "a-model", "name": name}
        self._ask("POST", "/llm/providers", {**body, "api_key": OTHER_KEY, "priority": "fallback"})

    def rank(self, name: str, priority: str) -> None:
        """The choice beside a provider in the list."""
        self._ask("PUT", f"/llm/providers/{name}/priority", {"priority": priority})

    def asked_first(self) -> List[str]:
        """Whom the next message goes to; more than one when the quicker of them gets it."""
        providers = self.registry._services.get(ServiceType.LLM, [])
        best = min(provider.priority.value for provider in providers)
        return sorted(provider.name for provider in providers if provider.priority.value == best)

    def _ask(self, method: str, path: str, body: Any = None) -> Dict[str, Any]:
        app = FastAPI()
        app.include_router(llm_routes.router)
        app.state.config_service, app.state.time_service = self.graph, TimeService()
        with patch.object(llm_routes, "get_global_registry", return_value=self.registry), patch.object(
            llm_routes, "_is_setup_allowed_without_auth", return_value=True
        ):
            answer = TestClient(app).request(method, path, json=body)
        assert answer.status_code == 200, answer.text
        data: Dict[str, Any] = answer.json()["data"]
        return data


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Home]:
    with patch.dict(os.environ):
        monkeypatch.setattr(llm_providers, "_get_env_path", lambda: tmp_path / ".env")
        yield Home(tmp_path)


@pytest.mark.parametrize("main, name", MAINS.values(), ids=list(MAINS))
def test_the_main_provider_stays_removed_and_its_key_is_gone(home: Home, main: Any, name: str) -> None:
    home.set_up(main)
    assert home.start() == [name]

    assert "until the next start" not in home.remove(name)["message"]

    assert KEY not in home.file.read_text(encoding="utf-8"), "not in a comment either"
    assert KEY not in os.environ.values(), "nor where a reload would read it back from"
    assert home.providers() == []
    assert home.start() == []


@pytest.mark.parametrize("main, name", MAINS.values(), ids=list(MAINS))
def test_what_stands_beside_it_stays(home: Home, main: Any, name: str) -> None:
    second = (
        env_line("CIRIS_OPENAI_API_KEY_2", OTHER_KEY)
        + env_line("CIRIS_OPENAI_API_BASE_2", "https://api.together.xyz/v1")
        + env_line("CIRIS_OPENAI_MODEL_NAME_2", "another-model")
    )
    home.set_up(main, second + SIGNED_IN)
    before = home.start()
    assert "ciris_secondary" in before

    home.remove(name)

    left = home.providers()
    assert left == [other for other in before if other != name]
    assert home.start() == left, "the hosted AI is there after a restart if, and only if, it was in the list before"


def test_a_second_key_for_the_same_provider_keeps_its_address(home: Home) -> None:
    """It has none written down, and used to take the main provider's. Without it, it would be sent to nobody."""
    home.set_up(MAINS["a named one"][0], env_line("CIRIS_OPENAI_API_KEY_2", OTHER_KEY))
    assert home.start() == ["ciris_secondary", "openai_compatible_primary"]

    home.remove("openai_compatible_primary")

    assert home.start() == ["ciris_secondary"]
    second = home.registry.get_provider_by_name("ciris_secondary", ServiceType.LLM)
    assert second is not None and second.instance.openai_config.base_url == "https://api.groq.com/openai/v1"


def test_the_second_provider_stays_removed(home: Home) -> None:
    home.set_up(MAINS["a named one"][0], env_line("CIRIS_OPENAI_API_KEY_2", OTHER_KEY))
    home.start()

    home.remove("ciris_secondary")

    assert OTHER_KEY not in home.file.read_text(encoding="utf-8")
    assert home.start() == ["openai_compatible_primary"], "and the main one is not touched"


@pytest.mark.parametrize(
    "main, name",
    [(("other", HOSTED, "default"), "ciris_primary"), (MAINS["a named one"][0], "ciris_proxy_fallback")],
    ids=["as the main one", "beside another"],
)
def test_the_hosted_ai_stays_removed(home: Home, main: Any, name: str) -> None:
    """It has a switch, and the bin beside it in the list turns that off. Signed in as before: the credits stay."""
    home.set_up(main, SIGNED_IN)
    others = [other for other in home.start() if other != name]

    home.remove(name)

    assert home.providers() == others
    assert home.start() == others
    assert "made-up.id.token" in home.file.read_text(encoding="utf-8")


@pytest.mark.parametrize("by", ["the bin", "the switch"])
def test_a_second_provider_of_ones_own_outlives_the_hosted_ai(home: Home, by: str) -> None:
    """It is called "ciris_secondary", and was taken for CIRIS's own by that name; after a restart it was gone too."""
    second = env_line("CIRIS_OPENAI_API_KEY_2", OTHER_KEY) + env_line(
        "CIRIS_OPENAI_API_BASE_2", "http://192.168.7.7/v1"
    )
    home.set_up(("other", HOSTED, "default"), SIGNED_IN + second)
    assert home.start() == ["ciris_primary", "ciris_secondary"]

    home.remove("ciris_primary") if by == "the bin" else home.turn_the_hosted_ai_off()

    assert home.providers() == ["ciris_secondary"]
    assert home.start() == ["ciris_secondary"]


def test_a_key_left_from_an_earlier_provider_does_not_become_the_main_one(home: Home) -> None:
    """Who moved from Anthropic to Groq still has the Anthropic key in the file, and is not to go back by a removal."""
    home.set_up(MAINS["a named one"][0], env_line("ANTHROPIC_API_KEY", OLD_KEY))
    assert home.start() == ["openai_compatible_primary"]

    home.remove("openai_compatible_primary")

    assert home.start() == []
    assert OLD_KEY in home.file.read_text(encoding="utf-8"), "it is another provider's, and nobody asked to remove it"


def test_the_copies_a_provider_shares_its_load_with_go_with_it(home: Home) -> None:
    home.set_up(MAINS["a named one"][0], env_line("CIRIS_LLM_REPLICAS", 3))
    assert len(home.start()) == 3

    home.remove("openai_compatible_primary")

    assert home.providers() == [] and home.start() == []


def test_one_added_while_the_agent_runs_does_not_take_the_main_one_along(home: Home) -> None:
    """Whatever it is called."""
    home.set_up(MAINS["a named one"][0])
    home.start()
    home.registry.register_service(
        service_type=ServiceType.LLM,
        provider=SimpleNamespace(service_name="my_primary"),
        metadata={"added_at_runtime": True, "provider": "openai"},
    )
    assert home.providers() == ["my_primary", "openai_compatible_primary"]

    home.remove("my_primary")

    assert home.start() == ["openai_compatible_primary"]


def test_who_removes_what_the_deployment_sets_is_told(home: Home) -> None:
    """A container's own environment sets the provider and there is no file to change: it will be back, and we say so."""
    home.set_up(MAINS["a named one"][0])
    home.start()
    home.file.unlink()

    assert "until the next start" in home.remove("openai_compatible_primary")["message"]


@pytest.mark.parametrize("first", ["the bin", "the switch"])
def test_who_moves_from_their_own_to_the_hosted_ai_has_it_after_the_restart(home: Home, first: str) -> None:
    """The app says "registered on next restart", and until then the hosted AI is not in the list."""
    home.set_up(MAINS["a named one"][0], SIGNED_IN + env_line("CIRIS_SERVICES_DISABLED", "true"))
    assert home.start() == ["openai_compatible_primary"]

    steps = [lambda: home.remove("openai_compatible_primary"), home.turn_the_hosted_ai_on]
    for step in steps if first == "the bin" else reversed(steps):
        step()

    assert home.start() == ["ciris_proxy_fallback"]


HOSTED_AS_MAIN = ("other", HOSTED, "default")


@pytest.mark.parametrize("by", ["the bin", "the bin beside the hosted AI", "the switch"])
def test_its_key_leaves_the_node_as_well(home: Home, by: str) -> None:
    """The node asks for the agent, and was told the key for that."""
    main, name = MAINS["a named one"] if by == "the bin" else (HOSTED_AS_MAIN, "ciris_primary")
    near = "http://192.168.7.7/v1"
    second = env_line("CIRIS_OPENAI_API_KEY_2", OTHER_KEY) + env_line("CIRIS_OPENAI_API_BASE_2", near)
    home.set_up(main, second + ("" if by == "the bin" else SIGNED_IN))
    assert home.start() == sorted([name, "ciris_secondary"])
    beside = home.registry.get_provider_by_name("ciris_secondary", ServiceType.LLM)
    assert beside is not None
    node = NodeWithModels()
    node.models = {
        "the-removed-one": ({"address": main[1], "model": main[2]}, KEY),
        "the-other": ({"address": near, "model": beside.instance.model_name}, OTHER_KEY),
    }

    with node_in_this_process(node):
        home.turn_the_hosted_ai_off() if by == "the switch" else home.remove(name)

    assert list(node.models) == ["the-other"]


def test_ones_own_added_beside_the_hosted_ai_is_asked_first(home: Home) -> None:
    """Else every message costs credits, and who added a key of their own did it to save them."""
    home.set_up(HOSTED_AS_MAIN, SIGNED_IN)
    assert home.start() == ["ciris_primary"] and home.asked_first() == ["ciris_primary"]

    home.add("groq")

    assert home.asked_first() == ["groq"]
    home.start()
    assert home.asked_first() == ["groq"]
    assert [p.name for p in home.registry._services[ServiceType.LLM] if is_hosted(p)] == ["ciris_primary"]


@pytest.mark.parametrize("name, priority", [("ciris_primary", "critical"), ("groq", "fallback")])
def test_the_order_set_by_hand_is_followed_and_outlives_a_restart(home: Home, name: str, priority: str) -> None:
    """Either way the hosted AI is to come first: its rank raised, or the own one's lowered on purpose."""
    home.set_up(HOSTED_AS_MAIN, SIGNED_IN)
    home.start()
    home.add("groq")

    home.rank(name, priority)

    assert home.asked_first() == ["ciris_primary"]
    home.start()
    assert home.asked_first() == ["ciris_primary"]


def test_the_main_providers_rank_outlives_a_restart(home: Home) -> None:
    """It is built from the settings file, which holds no rank: it was HIGH again after every start."""
    home.set_up(MAINS["a named one"][0], env_line("CIRIS_LLM_REPLICAS", 2))
    home.start()
    home.add("groq")
    assert "groq" not in home.asked_first()

    home.rank("openai_compatible_primary", "fallback")
    home.rank("groq", "high")

    home.start()
    assert home.asked_first() == ["groq"], "nor does its copy keep the old rank"


def test_a_rank_goes_with_its_provider(home: Home) -> None:
    home.set_up(MAINS["a named one"][0])
    home.start()
    home.add("groq")
    home.rank("groq", "critical")
    home.remove("groq")

    home.add("groq")

    assert home.asked_first() == ["openai_compatible_primary"]
