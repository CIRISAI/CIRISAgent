"""What the QA report says about a check, and what counts as an answered chat.

CIRISHarness reads the runner's JSON report and judges each entry by its `status`. Plain HTTP checks had none, so all
54 of a passing run read as failed. And POST /v1/agent/interact answers HTTP 200 even when the model was unreachable:
the chat checks looked only at that 200, or at whether the SDK had returned an object, and passed without an answer.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest

from ciris_sdk.resources.agent import InteractResponse
from tools.qa_runner.config import QAConfig, QAModule, QATestCase
from tools.qa_runner.modules import multi_occurrence_tests
from tools.qa_runner.modules.accord_halt_tests import AccordHaltTests
from tools.qa_runner.modules.accord_metrics_tests import AccordMetricsTests
from tools.qa_runner.modules.air_tests import AIRTests
from tools.qa_runner.modules.api_tests import APITestModule
from tools.qa_runner.modules.comprehensive_single_step_tests import ComprehensiveSingleStepTestModule
from tools.qa_runner.modules.dsar_ticket_workflow_tests import DSARTicketWorkflowTests
from tools.qa_runner.modules.hosted_tools_tests import HostedToolsTests
from tools.qa_runner.modules.interact_outcome import reply_problem, require_reply
from tools.qa_runner.modules.parallel_locales_tests import ParallelLocalesTests
from tools.qa_runner.modules.sdk_tests import SDKTestModule
from tools.qa_runner.modules.sql_external_data_tests import SQLExternalDataTests
from tools.qa_runner.runner import QARunner

pytestmark = pytest.mark.timeout(60)

NOTICE = "I encountered an issue processing your request. Please try again."
REPLY = {"message_id": "m1", "state": "WORK", "processing_time_ms": 5, "outcome": "complete", "response": "Hello!"}
FAILED = {**REPLY, "outcome": "failed", "response": NOTICE}
PAUSED = {**REPLY, "outcome": "paused", "response": "Processor paused"}
NO_REPLY = [
    FAILED,
    PAUSED,
    {**REPLY, "outcome": "timeout", "response": "Still processing."},
    {**REPLY, "outcome": "completed_without_reply", "response": "Done."},
    {**REPLY, "response": " "},
]


class _Agent(ThreadingHTTPServer):
    """An agent that answers every chat with `answer`."""

    answer: Dict[str, Any] = REPLY


class _Handler(BaseHTTPRequestHandler):
    server: _Agent

    def _send(self, status: int, data: Dict[str, Any]) -> None:
        body = json.dumps({"data": data}).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._send(500 if self.path == "/v1/broken" else 200, {"path": self.path})

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._send(200, self.server.answer)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def agent() -> Iterator[_Agent]:
    server = _Agent(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def _url(agent: _Agent) -> str:
    return f"http://127.0.0.1:{agent.server_port}"


@pytest.fixture
def runner(agent: _Agent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> QARunner:
    monkeypatch.chdir(tmp_path)  # the runner reads logs/ and writes its report below the current folder
    config = QAConfig(api_port=agent.server_port, retry_count=1, json_output=True, report_dir=tmp_path / "reports")
    made = QARunner(config)
    made.token = "token"
    return made


def _report(runner: QARunner) -> Dict[str, Dict[str, Any]]:
    runner._generate_reports()
    (path,) = runner.config.report_dir.glob("qa_report_*.json")
    results: Dict[str, Dict[str, Any]] = json.loads(path.read_text())["results"]
    return results


def _harness_verdict(result: Dict[str, Any]) -> str:
    """`ingest_agent` in CIRISHarness's suite.py."""
    status = str(result.get("status") or "")
    if "PASS" in status:
        return "fail" if result.get("success") is False else "pass"
    return "unimplemented" if "SKIP" in status else "fail"


def _check(name: str, endpoint: str, **extra: Any) -> QATestCase:
    return QATestCase(name=name, module=QAModule.SYSTEM, endpoint=endpoint, **extra)


# ------------------------------------------------------------------ the report


@pytest.mark.parametrize("how", ["_run_sequential", "_run_parallel"])
def test_every_plain_http_check_can_be_judged_from_the_report(runner: QARunner, how: str) -> None:
    checks = [
        _check("good", "/v1/good"),
        _check("good twice", "/v1/good", repeat_count=2),
        _check("broken", "/v1/broken"),
        _check("wrong body", "/v1/good", validation_rules={"has a version": lambda body: "version" in body}),
        _check("wrong body twice", "/v1/good", repeat_count=2, validation_rules={"has a version": lambda body: False}),
    ]
    assert getattr(runner, how)(checks) is False
    results = _report(runner)

    assert {name.split("::")[1]: _harness_verdict(r) for name, r in results.items()} == {
        "good": "pass",
        "good twice": "pass",
        "broken": "fail",
        "wrong body": "fail",
        "wrong body twice": "fail",
    }
    for name in ("wrong body", "wrong body twice"):
        assert results[f"system::{name}"]["error"] == "Rule 'has a version' failed"


# ------------------------------------------------------------ plain HTTP chats


def _chats() -> list[QATestCase]:
    cases = APITestModule.get_agent_tests() + SDKTestModule.get_sdk_tests()
    return [c for c in cases if c.endpoint == "/v1/agent/interact" and c.expected_status == 200]


def test_the_standard_chats_pass_on_a_reply(runner: QARunner) -> None:
    assert len(_chats()) == 3
    assert runner._run_sequential(_chats()) is True


@pytest.mark.parametrize("answer", NO_REPLY, ids=lambda a: a["outcome"] if a["response"].strip() else "empty")
def test_the_standard_chats_fail_without_a_reply(runner: QARunner, agent: _Agent, answer: Dict[str, Any]) -> None:
    agent.answer = answer
    assert runner._run_sequential(_chats()) is False
    results = _report(runner)
    assert {_harness_verdict(r) for r in results.values()} == {"fail"}
    assert {r["error"] for r in results.values()} == {reply_problem(answer)}


@pytest.mark.parametrize("answer, passes", [(PAUSED, True), (FAILED, False), (REPLY, False)])
def test_a_chat_with_a_paused_processor_expects_to_hear_that(
    runner: QARunner, agent: _Agent, answer: Dict[str, Any], passes: bool
) -> None:
    cases = ComprehensiveSingleStepTestModule.get_comprehensive_single_step_tests()
    paused = [c for c in cases if c.endpoint == "/v1/agent/interact"]
    assert len(paused) == 1
    agent.answer = answer
    assert runner._run_sequential(paused) is passes


# ------------------------------------------------------------- the reply helper


@pytest.mark.parametrize("answer", NO_REPLY, ids=lambda a: a["outcome"] if a["response"].strip() else "empty")
def test_the_sdk_object_and_the_raw_body_are_judged_alike(answer: Dict[str, Any]) -> None:
    assert reply_problem(InteractResponse(**answer)) == reply_problem(answer) is not None
    with pytest.raises(AssertionError):
        require_reply(InteractResponse(**answer))


def test_a_reply_is_returned() -> None:
    assert require_reply(REPLY) == require_reply(InteractResponse(**REPLY)) == "Hello!"


def test_a_server_without_outcomes_is_judged_by_its_placeholder() -> None:
    old = {k: v for k, v in REPLY.items() if k != "outcome"}
    late = {**old, "response": "Still processing. Check back later. Agent response is not guaranteed."}
    assert reply_problem(InteractResponse(**old)) is None
    assert "interact timeout" in str(reply_problem(InteractResponse(**late)))


# -------------------------------------------------- modules with their own chats


def _client(agent: _Agent) -> Any:
    chat = AsyncMock(side_effect=lambda *a, **k: InteractResponse(**agent.answer))
    return SimpleNamespace(
        agent=SimpleNamespace(interact=chat), _transport=SimpleNamespace(base_url=_url(agent), api_key="t")
    )


@pytest.fixture
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("asyncio.sleep", AsyncMock())


SQL_CHECKS = (
    "_test_service_initialization",
    "_test_metadata_discovery",
    "_test_find_user_data",
    "_test_export_user_data",
    "_test_anonymize_user_data",
    "_test_delete_user_data",
    "_test_verify_deletion",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, status", [(REPLY, "✅ PASS"), (FAILED, "❌ FAIL")], ids=["reply", "failed"])
@pytest.mark.parametrize(
    "module, check",
    [(SQLExternalDataTests, c) for c in SQL_CHECKS]
    + [(HostedToolsTests, "_test_balance_check"), (HostedToolsTests, "_test_web_search")],
    ids=lambda v: v if isinstance(v, str) else v.__name__,
)
async def test_tool_checks_need_a_reply(
    agent: _Agent, no_waiting: None, monkeypatch: pytest.MonkeyPatch, module: Any, check: str, answer: Any, status: str
) -> None:
    agent.answer = answer
    made = module(_client(agent), MagicMock())
    # a user who is there before and after, so nothing but the reply can decide
    monkeypatch.setattr(made, "_get_user_data", lambda table, user: [{"email": "a@example.com"}], raising=False)
    monkeypatch.setattr(made, "_get_db_row_count", lambda table: 1, raising=False)

    result = await getattr(made, check)()

    assert result["status"] == status, result
    if answer is FAILED:
        assert result["error"] == reply_problem(FAILED)


@pytest.mark.asyncio
async def test_the_ticket_check_needs_a_reply(agent: _Agent, no_waiting: None) -> None:
    module = DSARTicketWorkflowTests(_client(agent), MagicMock())
    await module.test_observe_check_ticket()
    agent.answer = FAILED
    with pytest.raises(AssertionError, match="interact failed"):
        await module.test_observe_check_ticket()


@pytest.mark.asyncio
async def test_the_trace_check_needs_a_reply(
    agent: _Agent, no_waiting: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = AccordMetricsTests(_client(agent), MagicMock(), qa_reports_dir=tmp_path)
    monkeypatch.setattr(module, "_load_trace_dicts", lambda: [("one", {})])
    assert (await module._test_interaction_triggers_trace())[0] is True
    agent.answer = FAILED
    assert await module._test_interaction_triggers_trace() == (False, reply_problem(FAILED))


@pytest.mark.asyncio
async def test_the_air_check_needs_a_reply(agent: _Agent) -> None:
    module = AIRTests(_client(agent), MagicMock())
    await module.test_air_wired_into_interact_api()
    agent.answer = FAILED
    with pytest.raises(AssertionError, match="interact failed"):
        await module.test_air_wired_into_interact_api()


@pytest.mark.asyncio
async def test_a_locale_that_got_no_reply_has_none(agent: _Agent) -> None:
    module = ParallelLocalesTests(_client(agent), MagicMock())
    assert await module._send_question(_url(agent), "t", "channel", "am") == "Hello!"
    agent.answer = FAILED
    assert await module._send_question(_url(agent), "t", "channel", "am") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, status", [(REPLY, "✅ PASS"), (FAILED, "❌ FAIL")], ids=["reply", "failed"])
async def test_the_halt_module_needs_a_reply_before_it_halts(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: Dict[str, Any], status: str
) -> None:
    class Enough(Exception):
        """Raised right after the check under test, before anything is halted."""

    agent.answer = answer
    module = AccordHaltTests(_client(agent), MagicMock())
    monkeypatch.setenv("CIRIS_QA_THROWAWAY_HOME", str(tmp_path))
    at_start = {"latch_path": str(tmp_path / "HUMANITY_ACCORD_HALT"), "halted": False}
    monkeypatch.setattr(module, "_halt_status", AsyncMock(return_value=at_start))
    monkeypatch.setattr(module, "_history_agent_messages", AsyncMock(side_effect=Enough))
    monkeypatch.setattr("tools.qa_runner.modules.accord_halt_tests.installed_server_version", lambda: "9.9.9")

    with pytest.raises(Enough):
        await module.run()

    assert {r["test"]: r["status"] for r in module.results}["Agent answers before the halt"] == status


@pytest.mark.parametrize("silent", [None, 9000, 9001], ids=["both_reply", "first_silent", "second_silent"])
def test_both_occurrences_must_reply(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, silent: Any) -> None:
    def post(url: str, **kwargs: Any) -> Any:
        body = {"access_token": "t", "data": FAILED if f":{silent}/" in url else REPLY}
        return SimpleNamespace(status_code=200, json=lambda: body, text="")

    monkeypatch.chdir(tmp_path)
    for name in ("occurrence_1", "occurrence_2"):
        folder = tmp_path / "logs" / f"occurrence_{name}"
        folder.mkdir(parents=True)
        (folder / "ciris_agent_1.log").touch()
    monkeypatch.setattr("requests.post", post)
    monkeypatch.setattr(multi_occurrence_tests.time, "sleep", lambda seconds: None)
    runner = MagicMock()
    runner.spawn_multi_occurrence_servers.return_value = {"occurrence_1": MagicMock(), "occurrence_2": MagicMock()}
    runner.query_all_wakeup_tasks_db.return_value = []
    runner.query_shared_tasks_db.return_value = []
    runner.query_thoughts_by_occurrence_db.return_value = {"occurrence_1": 1, "occurrence_2": 1}

    result = multi_occurrence_tests.MultiOccurrenceTestModule.run_true_multi_occurrence_integration_test(runner)

    assert result["success"] is (silent is None), result
    assert len(result["errors"]) == (0 if silent is None else 1)
