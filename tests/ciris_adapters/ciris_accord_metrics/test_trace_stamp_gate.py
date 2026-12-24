"""The stamp is the newest of our formats that this process's server lists, and none where it lists neither."""

import sys
from types import SimpleNamespace
from typing import Any, List, Optional

import pytest

from ciris_adapters.ciris_accord_metrics import services


def _server(monkeypatch: pytest.MonkeyPatch, **members: Any) -> None:
    monkeypatch.setitem(sys.modules, "ciris_server", SimpleNamespace(**members))


@pytest.mark.parametrize(
    "listed, written",
    [
        (["3.0.0", "4.0.0", "4.1.0"], "4.1.0"),
        (["3.0.0", "3.2.0", "4.0.0"], "4.0.0"),  # server 0.7.8: as agent 3.1.2 wrote it
        (["3.0.0", "3.2.0"], None),
    ],
)
def test_the_newest_format_the_server_lists_is_written(
    monkeypatch: pytest.MonkeyPatch, listed: List[str], written: Optional[str]
) -> None:
    _server(monkeypatch, trace_capabilities=lambda: {"supported_trace_schema_versions": listed})
    assert (services.TRACE_FORMAT_VERSION, services.TRACE_FORMAT_BEFORE) == ("4.1.0", "4.0.0")
    assert services.format_to_write() == written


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
    assert services.format_to_write() is None
