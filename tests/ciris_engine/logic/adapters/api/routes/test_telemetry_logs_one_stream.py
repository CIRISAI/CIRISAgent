"""GET /v1/telemetry/logs is ONE stream: the agent's lines and the node's, newest first.

Ruling: "download always available, logs are one stream, that is what filter is for". There is no source to pick.
Each entry says who wrote it in `service`, and the level, service, time and limit filters apply across both.

Where the node's lines are depends on the platform, and the endpoint has to cover both:

  * a phone: the node is inside the agent's process and logs through Python logging, so its lines are in the
    agent's own log file under `ciris_node.<crate>`;
  * a desktop: the app's node is its own process and writes `ciris-server.log.<date>` beside the agent's log,
    in its own format and in UTC. The endpoint did not read that file at all.

Two more things stood between the old endpoint and one ordered stream, and are pinned here: the agent's log is
written in local time and was stamped as UTC, and the page was filled from the audit trail before any log line.
"""

from __future__ import annotations

import gzip
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator, List, Optional
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ciris_engine.logic.adapters.api.dependencies.auth import require_observer
from ciris_engine.logic.adapters.api.routes import telemetry_logs_reader as reader_module
from ciris_engine.logic.adapters.api.routes.telemetry import router
from ciris_engine.logic.adapters.api.routes.telemetry_logs_reader import NODE_SERVICE, LogFileReader

T0 = datetime(2026, 12, 13, 23, 10, 0, tzinfo=timezone.utc)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def agent_line(when: datetime, logger: str, level: str, message: str) -> str:
    """A line as the agent's file handler writes it: LOCAL wall-clock time, no zone."""
    local = when.astimezone()
    return f"{local:%Y-%m-%d %H:%M:%S}.{local.microsecond // 1000:03d} - {logger} - {level} - {message}\n"


def node_line(when: datetime, level: str, message: str) -> str:
    """A line as the node's own file sink writes it: UTC, microseconds, five-wide level."""
    return f"{when:%Y-%m-%dT%H:%M:%S}.{when.microsecond:06d}Z {level:>5} {message}\n"


@pytest.fixture(params=["UTC", "America/Chicago", "Asia/Kolkata"])
def zone(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """The machine's zone. The agent's log is local time, so the stream has to come out right in any of them."""
    monkeypatch.setenv("TZ", request.param)
    time.tzset()
    yield request.param
    monkeypatch.undo()
    time.tzset()


class Logs:
    """A logs directory, and a reader looking at it."""

    def __init__(self, directory: Path) -> None:
        self.dir = directory
        self.main = directory / "ciris_agent_20261213_231000.log"
        self.incidents = directory / "incidents_20261213_231000.log"
        self.main.write_text("")
        self.reader = LogFileReader(str(directory))
        self.reader._get_actual_log_files = lambda: (  # type: ignore[method-assign]
            self.main,
            self.incidents if self.incidents.exists() else None,
        )

    def node_file(self, day: str = "2026-12-13") -> Path:
        return self.dir / f"ciris-server.log.{day}"


@pytest.fixture
def logs(tmp_path: Path) -> Logs:
    return Logs(tmp_path)


def _desktop(logs: Logs) -> None:
    """An agent and a separate node process, writing in turn."""
    logs.main.write_text(
        agent_line(at(1), "ciris_engine.logic.runtime.ciris_runtime", "INFO", "agent one")
        + agent_line(at(3), "ciris_engine.logic.buses.llm_bus", "WARNING", "agent three")
        + agent_line(at(5), "ciris_adapters.home_assistant.service", "INFO", "agent five")
    )
    logs.node_file().write_text(
        node_line(at(2), "INFO", "ciris_server::compose: node two")
        + node_line(at(4), "WARN", "leviculum_std::interfaces::tcp: node four")
        + node_line(at(6), "ERROR", "ciris_edge::transport: node six")
    )


# ── a desktop: the node's own file is part of the stream ────────────────────


def test_a_desktop_nodes_file_is_read_with_the_agents_log(logs: Logs, zone: str) -> None:
    _desktop(logs)
    entries = logs.reader.read_logs(limit=100)
    assert [e.message for e in entries] == [
        "agent one",
        "ciris_server::compose: node two",
        "agent three",
        "leviculum_std::interfaces::tcp: node four",
        "agent five",
        "ciris_edge::transport: node six",
    ], f"in {zone}: the two writers interleave by the time each line was written"
    assert [e.timestamp for e in entries] == [at(n) for n in range(1, 7)]
    assert [e.service for e in entries] == ["ciris_engine", NODE_SERVICE, "ciris_engine", NODE_SERVICE] + [
        "ciris_adapters",
        NODE_SERVICE,
    ]


def test_the_agents_local_time_is_carried_as_the_instant_it_was(logs: Logs, zone: str) -> None:
    """The agent writes local wall-clock time. Stamped as UTC it was off by the zone's offset."""
    logs.main.write_text(agent_line(at(0), "ciris_engine.x", "INFO", "written at T0"))
    (entry,) = logs.reader.read_logs(limit=10)
    assert entry.timestamp == T0, f"in {zone}"
    # ...so the time window means what it says.
    assert logs.reader.read_logs(limit=10, start_time=T0 - timedelta(minutes=1), end_time=T0 + timedelta(minutes=1))
    assert not logs.reader.read_logs(limit=10, start_time=T0 + timedelta(minutes=1))


# ── a phone: the node's lines are already in the agent's log ────────────────


def test_a_phones_node_lines_come_from_the_agents_log(logs: Logs) -> None:
    logs.main.write_text(
        agent_line(at(1), "ciris_engine.logic.runtime.ciris_runtime", "INFO", "agent one")
        + agent_line(at(2), "ciris_node.ciris_server", "INFO", "ciris_server::compose: node two")
        + agent_line(at(3), "ciris_node.leviculum_std", "WARNING", "leviculum_std::interfaces::tcp: node three")
    )
    assert not logs.reader._node_log_files(logs.dir)
    entries = logs.reader.read_logs(limit=100)
    assert [(e.service, e.message) for e in entries] == [
        ("ciris_engine", "agent one"),
        (NODE_SERVICE, "ciris_server::compose: node two"),
        (NODE_SERVICE, "leviculum_std::interfaces::tcp: node three"),
    ]


def test_the_node_is_named_the_same_on_a_phone_and_on_a_desktop(logs: Logs) -> None:
    """`service=ciris_node` is the filter for the node's lines wherever they were written."""
    _desktop(logs)
    with logs.main.open("a") as f:
        f.write(agent_line(at(7), "ciris_node.ciris_persist", "INFO", "ciris_persist::ffi: in-process seven"))
    node = logs.reader.read_logs(limit=100, service="ciris_node")
    assert [e.message.split(": ")[1] for e in node] == ["node two", "node four", "node six", "in-process seven"]
    assert {e.service for e in node} == {NODE_SERVICE}
    agent = logs.reader.read_logs(limit=100, service="ciris_engine")
    assert [e.message for e in agent] == ["agent one", "agent three"]


# ── the filters apply across both ───────────────────────────────────────────


def test_level_applies_across_both_writers(logs: Logs) -> None:
    _desktop(logs)
    warnings = logs.reader.read_logs(limit=100, level="warning")
    assert [e.message for e in warnings] == ["agent three", "leviculum_std::interfaces::tcp: node four"]
    assert {e.level for e in warnings} == {"WARNING"}, "the node writes WARN; the stream has one name for it"
    assert [e.message for e in logs.reader.read_logs(limit=100, level="ERROR")] == ["ciris_edge::transport: node six"]


def test_the_time_window_applies_across_both_writers(logs: Logs, zone: str) -> None:
    _desktop(logs)
    window = logs.reader.read_logs(limit=100, start_time=at(2.5), end_time=at(4.5))
    assert [e.message for e in window] == ["agent three", "leviculum_std::interfaces::tcp: node four"], zone


def test_the_limit_keeps_the_newest_across_both_writers(logs: Logs) -> None:
    _desktop(logs)
    newest = logs.reader.read_logs(limit=3)
    assert [e.message for e in newest] == [
        "leviculum_std::interfaces::tcp: node four",
        "agent five",
        "ciris_edge::transport: node six",
    ]


def test_a_line_in_the_main_log_and_the_incidents_log_is_one_entry(logs: Logs) -> None:
    warning = agent_line(at(3), "ciris_engine.logic.buses.llm_bus", "WARNING", "written to both files")
    logs.main.write_text(agent_line(at(1), "ciris_engine.x", "INFO", "agent one") + warning)
    logs.incidents.write_text(warning)
    entries = logs.reader.read_logs(limit=100)
    assert [e.message for e in entries] == ["agent one", "written to both files"]


# ── the node's file is read as a bounded tail ───────────────────────────────


def test_a_large_node_file_is_tailed_not_loaded(logs: Logs, monkeypatch: pytest.MonkeyPatch) -> None:
    lines = 60_000
    with logs.node_file().open("w") as f:
        for n in range(lines):
            f.write(node_line(at(n / 1000), "INFO", f"ciris_server::compose: line {n} " + "x" * 80))
    size = logs.node_file().stat().st_size

    read = 0
    asked: List[int] = []
    real_tail = logs.reader._tail

    def counting_tail(file_obj, num_lines):  # type: ignore[no-untyped-def]
        nonlocal read
        asked.append(num_lines)
        result = real_tail(file_obj, num_lines)
        read += sum(len(line) for line in result)
        return result

    monkeypatch.setattr(logs.reader, "_tail", counting_tail)
    entries = logs.reader.read_logs(limit=10)
    assert [e.message.split()[2] for e in entries] == [str(n) for n in range(lines - 10, lines)]
    assert max(asked) <= 10_000, "a read asks for a bounded number of lines, whatever the file holds"
    assert read < size / 20, f"kept {read} of {size} bytes: the file was loaded, not tailed"


def test_only_the_newest_node_files_are_read_and_never_the_compressed_ones(logs: Logs) -> None:
    for offset, day in enumerate(["2026-12-10", "2026-12-11", "2026-12-12", "2026-12-13"]):
        path = logs.node_file(day)
        path.write_text(node_line(at(offset), "INFO", f"ciris_server::compose: day {day}"))
        os.utime(path, (1_800_000_000 + offset, 1_800_000_000 + offset))
    with gzip.open(logs.dir / "ciris-server.log.2026-12-09.gz", "wt") as f:
        f.write(node_line(at(-1), "INFO", "ciris_server::compose: compressed"))
    (logs.dir / "ciris-server.log").write_text(node_line(at(9), "INFO", "ciris_server::compose: current"))
    os.utime(logs.dir / "ciris-server.log", (1_800_000_009, 1_800_000_009))

    picked = [p.name for p in logs.reader._node_log_files(logs.dir)]
    assert picked == ["ciris-server.log", "ciris-server.log.2026-12-13"]
    messages = [e.message for e in logs.reader.read_logs(limit=100)]
    assert messages == ["ciris_server::compose: day 2026-12-13", "ciris_server::compose: current"]


def test_a_line_that_is_not_a_node_log_line_is_skipped(logs: Logs) -> None:
    logs.node_file().write_text(
        "   at ciris_server::compose (a continuation line)\n"
        + node_line(at(1), "INFO", "ciris_server::compose: kept")
        + "2026-13-45T99:99:99Z  INFO not a real time\n"
        + "\x1b[2m2026-12-13T23:10:02.000001Z\x1b[0m \x1b[32m INFO\x1b[0m ciris_server::compose: coloured\n"
    )
    assert [e.message for e in logs.reader.read_logs(limit=100)] == [
        "ciris_server::compose: kept",
        "ciris_server::compose: coloured",
    ]


# ── the endpoint: newest first, one page across every writer ────────────────


class _Audit:
    """An audit trail with `count` entries, the newest at `newest`."""

    def __init__(self, count: int, newest: datetime) -> None:
        self.entries = [
            SimpleNamespace(
                action="speak",
                actor="agent",
                timestamp=newest - timedelta(seconds=n),
                context=SimpleNamespace(
                    additional_data={"description": f"audit {n}"}, correlation_id=None, user_id=None
                ),
            )
            for n in range(count)
        ]

    async def query_audit_trail(self, query: object) -> List[SimpleNamespace]:
        return self.entries[: getattr(query, "limit", len(self.entries))]


def _get(logs: Logs, audit: _Audit, query: str = "") -> dict:
    app = FastAPI()
    app.dependency_overrides[require_observer] = lambda: SimpleNamespace(user_id="observer")
    app.include_router(router)
    app.state.audit_service = audit
    with patch.object(reader_module, "log_reader", logs.reader):
        response = TestClient(app).get(f"/telemetry/logs{query}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _when(entry: dict) -> datetime:
    return datetime.fromisoformat(entry["timestamp"])


def test_the_endpoint_returns_one_stream_newest_first(logs: Logs, zone: str) -> None:
    _desktop(logs)
    data = _get(logs, _Audit(count=1, newest=at(3.5)))
    assert [e["message"] for e in data["logs"]] == [
        "ciris_edge::transport: node six",
        "agent five",
        "leviculum_std::interfaces::tcp: node four",
        "speak: audit 0",
        "agent three",
        "ciris_server::compose: node two",
        "agent one",
    ], zone
    times = [_when(e) for e in data["logs"]]
    assert times == sorted(times, reverse=True)
    assert data["total"] == 7 and data["has_more"] is False
    assert [e["service"] for e in data["logs"]].count(NODE_SERVICE) == 3


def test_a_busy_audit_trail_does_not_crowd_the_log_lines_out(logs: Logs) -> None:
    """The page used to be filled from the audit trail first: 100 audit entries meant not one log line."""
    _desktop(logs)
    data = _get(logs, _Audit(count=500, newest=at(-60)), "?limit=100")
    messages = [e["message"] for e in data["logs"]]
    assert messages[:6] == [
        "ciris_edge::transport: node six",
        "agent five",
        "leviculum_std::interfaces::tcp: node four",
        "agent three",
        "ciris_server::compose: node two",
        "agent one",
    ]
    assert len(messages) == 100 and data["has_more"] is True


def test_the_endpoints_filters_reach_the_nodes_file(logs: Logs) -> None:
    _desktop(logs)
    audit = _Audit(count=0, newest=at(0))
    assert [e["message"] for e in _get(logs, audit, "?service=ciris_node&level=ERROR")["logs"]] == [
        "ciris_edge::transport: node six"
    ]
    assert [e["message"] for e in _get(logs, audit, "?limit=2")["logs"]] == [
        "ciris_edge::transport: node six",
        "agent five",
    ]


def test_a_full_page_says_that_there_is_more_and_end_time_reads_on(logs: Logs) -> None:
    """One writer with more than a page: it was asked for a page only, so the answer said there was no more (#1223)."""
    from urllib.parse import quote

    logs.main.write_text("".join(agent_line(at(n), "ciris_engine.x", "INFO", f"line {n}") for n in range(700)))
    audit = _Audit(count=0, newest=at(0))
    read: List[str] = []
    query = "?limit=10"
    for _ in range(80):
        data = _get(logs, audit, query)
        read += [e["message"] for e in data["logs"] if e["message"] not in read]
        if not data["has_more"]:
            break
        assert data["total"] > 10
        query = "?limit=10&end_time=" + quote((_when(data["logs"][-1]) - timedelta(microseconds=1)).isoformat())
    assert read == [f"line {n}" for n in reversed(range(700))], "every line, to the oldest, past the first tail of 200"


def test_the_endpoints_take_no_source() -> None:
    """Neither /logs nor /logs/download has a parameter that picks the agent or the node."""
    from ciris_engine.logic.adapters.api.routes import telemetry

    for path in ("/telemetry/logs", "/telemetry/logs/download"):
        (route,) = [r for r in telemetry.router.routes if getattr(r, "path", None) == path]
        names = {p.name for p in route.dependant.query_params}  # type: ignore[attr-defined]
        assert not {"source", "component", "origin", "node", "agent"} & names, f"{path} takes {sorted(names)}"
    logs_route = [r for r in telemetry.router.routes if getattr(r, "path", None) == "/telemetry/logs"][0]
    assert {p.name for p in logs_route.dependant.query_params} == {  # type: ignore[attr-defined]
        "start_time",
        "end_time",
        "level",
        "service",
        "limit",
    }
