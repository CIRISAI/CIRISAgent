"""Somebody who adds an adapter of their own keeps the ones CIRIS came with.

The app builds and imports skills into ~/ciris/adapters. An installed CIRIS has its own adapters inside its package,
where they were looked for only when no folder held any adapter. So one skill of one's own hid all the others: the
assistant no longer knew what could be installed, and the list of available adapters held that one.
"""

import json
import logging
from pathlib import Path
from typing import Any

import pytest

import ciris_adapters
from ciris_engine.logic.services.tool.discovery_service import AdapterDiscoveryService

SHIPPED = Path(ciris_adapters.__path__[0])


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """CIRIS as pip installs it: not run from its source. Returns the folder for adapters of one's own."""
    own = tmp_path / "ciris" / "adapters"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(AdapterDiscoveryService, "DISCOVERY_PATHS", [Path("ciris_adapters"), own])
    return own


def _add_ones_own(folder: Path, name: str) -> None:
    manifest: Any = json.loads((SHIPPED / "weather" / "manifest.json").read_text(encoding="utf-8"))
    manifest["module"].update(name=name, description="mine")
    (folder / name).mkdir(parents=True)
    (folder / name / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_one_of_ones_own_hides_none_of_the_others(installed: Path) -> None:
    before = {m.module.name for m in AdapterDiscoveryService().discover_adapters()}
    _add_ones_own(installed, "my_tool")
    assert {m.module.name for m in AdapterDiscoveryService().discover_adapters()} == before | {"my_tool"}
    assert {"weather", "ciris_verify"} <= before


def test_one_of_ones_own_does_not_take_the_place_of_one_that_came_with_ciris(installed: Path) -> None:
    _add_ones_own(installed, "weather")
    (weather,) = [m for m in AdapterDiscoveryService().discover_adapters() if m.module.name == "weather"]
    assert weather.module.description != "mine"


def test_an_adapter_from_the_package_loads_without_a_warning(installed: Path, caplog: pytest.LogCaptureFixture) -> None:
    """The log of incidents, which people are asked to read first, had one for each of some 60 adapters."""
    service = AdapterDiscoveryService()
    (weather,) = [m for m in service.discover_adapters() if m.module.name == "weather"]
    with caplog.at_level(logging.WARNING):
        loaded = service.load_service_class(weather, weather.services[0].class_path)
    assert loaded is not None and loaded.__module__ == "ciris_adapters.weather.service"
    assert not [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


def test_run_from_its_source_each_is_found_once_in_the_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(SHIPPED.parent)
    monkeypatch.setattr(AdapterDiscoveryService, "DISCOVERY_PATHS", [Path("ciris_adapters")])
    monkeypatch.setattr(AdapterDiscoveryService, "_discover_via_importlib", lambda _: pytest.fail("looked for twice"))
    names = [m.module.name for m in AdapterDiscoveryService().discover_adapters()]
    assert "weather" in names and len(names) == len(set(names))
