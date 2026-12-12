"""The 4.0.0 stamp is passed to the server's trace client only where the server lists the version."""

import sys
from types import SimpleNamespace
from typing import Any

import pytest

from ciris_adapters.ciris_accord_metrics import services


def _server(monkeypatch: pytest.MonkeyPatch, **members: Any) -> None:
    monkeypatch.setitem(sys.modules, "ciris_server", SimpleNamespace(**members))


def test_a_server_that_lists_the_version_gets_the_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    _server(monkeypatch, trace_capabilities=lambda: {"supported_trace_schema_versions": ["3.0.0", "3.2.0", "4.0.0"]})
    assert services.TRACE_FORMAT_VERSION == "4.0.0"
    assert services._server_seals_trace_format() is True


@pytest.mark.parametrize(
    "members",
    [
        {},  # server 0.5.255: no trace_capabilities at all
        {"trace_capabilities": lambda: {"supported_trace_schema_versions": ["3.0.0", "3.2.0"]}},  # persist 62.0.4
        {"trace_capabilities": lambda: {}},
        {"trace_capabilities": lambda: {"supported_trace_schema_versions": None}},
        {"trace_capabilities": lambda: (_ for _ in ()).throw(RuntimeError("no engine"))},
    ],
)
def test_any_other_server_is_left_as_it_was(monkeypatch: pytest.MonkeyPatch, members: Any) -> None:
    """LensClient raises ValueError for a version the server does not list, so nothing is passed."""
    _server(monkeypatch, **members)
    assert services._server_seals_trace_format() is False
