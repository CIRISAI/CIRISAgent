"""A key somebody writes into a chat: found, hidden from the model and the logs, usable by a tool for its writer only.

From 2.9.7 to 3.1.2 the store's list of patterns was empty, so nothing was ever found. These tests run against the real
store. The sample keys are put together here, so that no scanner takes them for real ones.
"""

import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Tuple
from unittest.mock import AsyncMock, Mock, patch

import pytest

from ciris_engine.logic.secrets import in_chat
from ciris_engine.logic.secrets.service import _MASTER_KEY_ENDED_WITH_ITS_PROCESS, _NO_MASTER_KEY_YET, SecretsService
from ciris_engine.schemas.runtime.enums import SensitivityLevel
from ciris_engine.schemas.secrets.core import SecretsDetectionConfig
from ciris_engine.schemas.secrets.service import FilterUpdateRequest, PatternConfig
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType
from tests.ciris_engine.logic.infrastructure.authorization.test_review_integrity import handler_env  # noqa: F401

R = "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8s9T0"  # 40 characters that belong to nobody
OPENAI = "sk-" + "proj-" + R

KEYS: List[Tuple[str, str, str]] = [
    ("openai", OPENAI, OPENAI),
    ("old openai", "sk-" + R, "sk-" + R),
    ("anthropic", "sk-" + "ant-api03-" + R, "sk-" + "ant-api03-" + R),
    ("openrouter", "sk-" + "or-v1-" + R, "sk-" + "or-v1-" + R),
    ("groq", "gsk" + "_" + R, "gsk" + "_" + R),
    ("google", "AIza" + "Sy" + R[:33], "AIza" + "Sy" + R[:33]),
    ("github", "gh" + "p_" + R, "gh" + "p_" + R),
    ("gitlab", "glpat" + "-" + R[:20], "glpat" + "-" + R[:20]),
    ("aws", "AK" + "IA" + "ABCDEFGH12345678", "AK" + "IA" + "ABCDEFGH12345678"),
    ("slack", "xox" + "b-123456789012-" + R, "xox" + "b-123456789012-" + R),
    ("stripe", "sk" + "_live_" + R, "sk" + "_live_" + R),
    ("telegram bot", "1234567890" + ":AA" + R[:33], "1234567890" + ":AA" + R[:33]),
    ("discord bot", "M" + R[:23] + "." + R[:6] + "." + R[:30], "M" + R[:23] + "." + R[:6] + "." + R[:30]),
    ("sign-in token", "eyJ" + R + ".eyJ" + R + "." + R, "eyJ" + R + ".eyJ" + R + "." + R),
    ("named", "my API key is " + R + ", thanks", R),
    ("named with a colon", 'api_key: "' + R + '"', R),
    ("named token", "access token = " + R, R),
    ("a longer name", "WEATHER_API_KEY=" + R, R),
    ("amazon's two names", "AWS_SECRET_ACCESS_KEY=" + R, R),
    ("a client secret", "GITHUB_CLIENT_SECRET=" + R, R),
    ("is and a colon", "My API key is: " + R, R),
    ("as code", "My API key is `" + R + "`", R),
    ("in bold", "API key is **" + R + "**", R),
    ("at the end of a sentence", "My API key is " + R + ".", R),
    ("Chinese", "我的密钥是" + OPENAI + "请检查", OPENAI),
    ("Thai", "คีย์คือ" + OPENAI, OPENAI),
    ("Korean", "키는" + OPENAI + "입니다", OPENAI),
    ("Japanese", "キーは" + OPENAI, OPENAI),
    ("address", "postgres://bob:" + "hunter22" + "@db.example.com/x", "postgres://bob:" + "hunter22" + "@"),
    (
        "private key",
        "-----BEGIN " + "PRIVATE KEY-----\n" + R + "\n-----END " + "PRIVATE KEY-----",
        "-----BEGIN " + "PRIVATE KEY-----\n" + R + "\n-----END " + "PRIVATE KEY-----",
    ),
]

ORDINARY = [
    "What is an API key, and is the access token required for this endpoint?",
    "In the code it says api_key = process.env.OPENAI_API_KEY and access_token: settings.accessToken",
    "He is the bearer of bad news, and the bearer token is missing.",
    "Use <div class='sk-circle-fade-dot sk-cube-grid-animation'> for the spinner.",
    "My node id is eric-example-v2-portable-3f9a1c2b7d8e and the task is task-0123456789abcdef0123456789abcdef.",
    "sha256: 6f5c9938512e9e454db76ee8c5fd550ce178feec9a8ef09118122d939fbc762e",
    "Channel 1234567890123456789, message 9876543210987654321, id 0b7fa271-6eb7-4b71-8cac-151778a9fba1",
    "See https://user.example.com:8443/path?x=1 and mailto:someone@example.com, call +43 660 1234567 at 10:30.",
    "-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEA\n-----END PUBLIC KEY-----",
    "Mein Passwort ist geheim. パスワードを忘れました。 كلمة المرور غير صحيحة. Мой пароль не работает.",
    "The secret key to a good stew is patience; the access key is under the mat.",
    "What does -----BEGIN PRIVATE KEY----- mean and how do I convert such a file to DER on Windows?",
]


@pytest.fixture
async def service(persist_engine: Any) -> SecretsService:
    made = SecretsService(time_service=Mock())
    await made._on_start()
    return made


@pytest.mark.asyncio
@pytest.mark.parametrize("text,value", [(t, v) for _, t, v in KEYS], ids=[n for n, _, _ in KEYS])
async def test_a_key_is_hidden_and_a_tool_gets_exactly_its_value(
    service: SecretsService, text: str, value: str
) -> None:
    hidden, refs = await service.process_incoming_text(f"Here it is: {text} - can you check it?", "m1", person="anna")

    assert len(refs) == 1
    assert value not in hidden and hidden.startswith("Here it is: ") and hidden.endswith(" - can you check it?")
    assert f"{{SECRET:{refs[0].uuid}:" in hidden
    # Python and the store find the same thing.
    assert in_chat.holds_key(text) and value not in in_chat.hide_keys(text)

    filled, used = await service.fill_in("tool", {"name": "x", "parameters": {"key": hidden}}, "anna")
    assert value in filled["parameters"]["key"]
    assert value in used


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ORDINARY)
async def test_ordinary_text_is_left_alone(service: SecretsService, text: str) -> None:
    assert await service.process_incoming_text(text, "m1", person="anna") == (text, [])
    assert not in_chat.holds_key(text)
    assert in_chat.hide_keys(text) == text


@pytest.mark.asyncio
async def test_a_start_fills_the_list_and_keeps_what_people_added(persist_engine: Any) -> None:
    service = SecretsService(time_service=Mock())
    await service.update_filter_config(
        FilterUpdateRequest(
            patterns=[PatternConfig(name="badge", pattern="BADGE-[0-9]{6}", sensitivity=SensitivityLevel.HIGH)]
        )
    )
    await service._on_start()
    listed, version = service._read_substrate_catalog(persist_engine)
    assert [p["pattern_id"] for p in listed] == [in_chat.BUILT_IN + p.name for p in in_chat.BUILT_IN_PATTERNS] + [
        "badge"
    ]

    await SecretsService(time_service=Mock())._on_start()
    assert service._read_substrate_catalog(persist_engine) == (listed, version)  # nothing to write the second time


@pytest.mark.asyncio
async def test_a_key_goes_to_a_tool_and_only_for_the_person_who_wrote_it(service: SecretsService) -> None:
    hidden, _ = await service.process_incoming_text(OPENAI, "m1", person="anna")
    params = {"name": "http_get", "parameters": {"headers": {"Authorization": f"Bearer {hidden}"}, "list": [hidden]}}

    filled, used = await service.fill_in("tool", params, "anna")
    assert filled["parameters"] == {"headers": {"Authorization": f"Bearer {OPENAI}"}, "list": [OPENAI]}
    assert used[OPENAI] == hidden

    for action, person in (("tool", "bob"), ("tool", None), ("speak", "anna"), ("memorize", "anna")):
        assert await service.fill_in(action, params, person) == (params, {}), (action, person)
    assert await service.reference_for(hidden[8:44], "anna") == hidden
    assert await service.reference_for(hidden[8:44], "bob") is None

    # Bob sends the same key: it is his as well, and stays Anna's.
    await service.process_incoming_text(OPENAI, "m2", person="bob")
    assert (await service.fill_in("tool", params, "bob"))[1] and (await service.fill_in("tool", params, "anna"))[1]


@pytest.mark.asyncio
async def test_a_header_gets_its_word_bearer_exactly_once(service: SecretsService) -> None:
    hidden, _ = await service.process_incoming_text(f"Authorization: Bearer {R}", "m1", person="anna")
    reference = hidden.removeprefix("Authorization: ")
    for given in (reference, f"Bearer {reference}"):
        filled, _ = await service.fill_in("tool", {"Authorization": given}, "anna")
        assert filled == {"Authorization": f"Bearer {R}"}


def test_people_read_what_a_reference_stands_for() -> None:
    said = "I checked {SECRET:0b7fa271-6eb7-4b71-8cac-151778a9fba1:API key} and it works."
    assert in_chat.for_people(said) == "I checked [API key, hidden] and it works."


def test_no_log_line_holds_a_key() -> None:
    from ciris_engine.logic.utils.logging_config import KeysHiddenFormatter

    formatter = KeysHiddenFormatter("%(levelname)s %(message)s")
    try:
        raise ValueError(f"401: Incorrect API key provided: {OPENAI}")
    except ValueError:
        import sys

        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "tool said %s", (OPENAI,), sys.exc_info())
    line = formatter.format(record)
    assert R not in line
    assert line.count("[API key, hidden]") == 2 and "Incorrect API key provided" in line


@pytest.mark.asyncio
async def test_memory_keeps_the_reference_and_leaves_settings_alone(
    persist_engine: Any, service: SecretsService
) -> None:
    from ciris_engine.logic.services.graph.memory_service import LocalGraphMemoryService

    memory = LocalGraphMemoryService.__new__(LocalGraphMemoryService)
    memory.secrets_service = service

    def node(kind: NodeType) -> GraphNode:
        attributes = {"api_key": R, "note": f"Anna's key: {OPENAI}", "deep": [{"x": OPENAI}], "n": 3}
        return GraphNode(id="n", type=kind, scope=GraphScope.LOCAL, attributes=attributes)

    kept = await memory._process_secrets_for_memorize(node(NodeType.CONCEPT))
    dumped = json.dumps(kept.attributes, default=str)
    assert OPENAI not in dumped and dumped.count("{SECRET:") == 2
    assert kept.attributes["n"] == 3 and len(kept.attributes["secret_refs"]) >= 1  # type: ignore[index]

    setting = node(NodeType.CONFIG)  # an adapter's own access token is read back from here
    assert await memory._process_secrets_for_memorize(setting) is setting


# --- through the observer: what the model gets to read --------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_model_reads_no_key_and_only_its_writer_can_go_on_using_it(service: SecretsService) -> None:
    from types import SimpleNamespace

    from ciris_engine.schemas.runtime.messages import FetchedMessage
    from tests.ciris_engine.logic.adapters.test_verified_sender_1366 import _msg, _observe

    first, bobs, now = ("sk-" + "or-v1-" + digit + R for digit in "123")

    def said(number: int, author: str, content: str, is_bot: bool = False) -> FetchedMessage:
        return FetchedMessage(
            id=f"h{number}",
            content=content,
            author_id=author,
            author_name=author,
            timestamp=f"2026-12-24T10:0{number}:00+00:00",
            is_bot=is_bot,
        )

    history = [
        said(1, "anna", f"My key: {first}"),
        said(2, "bob", f"Take mine: {bobs}"),
        said(3, "ciris", f"Thank you, I use {first}.", is_bot=True),
    ]

    async def fetch_messages(*_: Any) -> List[FetchedMessage]:
        return history

    observer = _new_observer(service, SimpleNamespace(communication=SimpleNamespace(fetch_messages=fetch_messages)))
    message = _msg("anna", "anna", None).model_copy(update={"content": f"Please check it, or this one: {now}"})
    captured = await _observe(message, observer)

    read = captured["task"].description + captured["thought"].content
    for key in (first, bobs, now):
        assert key not in read
    history_part = captured["thought"].content.split("=== CONVERSATION HISTORY", 1)[1]
    history_part = history_part.split("CIRIS_CURRENT_MES", 1)[0]
    assert history_part.count("{SECRET:") == 1  # Anna's own earlier key
    assert "Take mine: [API key, hidden]" in history_part and "I use [API key, hidden]." in history_part
    assert "or this one: {SECRET:" in captured["task"].description

    reference = "{SECRET:" + history_part.split("{SECRET:", 1)[1].split("}", 1)[0] + "}"
    assert (await service.fill_in("tool", {"key": reference}, "anna"))[0] == {"key": first}
    assert (await service.fill_in("tool", {"key": reference}, "bob"))[0] == {"key": reference}


def _new_observer(service: SecretsService, bus: Any) -> Any:
    from tests.ciris_engine.logic.adapters.test_authority_spoof_markers_1320 import _api_observer

    observer = _api_observer()
    observer.secrets_service = service
    observer.bus_manager = bus
    return observer


@pytest.mark.asyncio
async def test_a_key_in_a_quoted_message_is_hidden_and_goes_to_nobody(service: SecretsService) -> None:
    """Discord adds the message that is replied to. It can be somebody else's."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from tests.ciris_engine.logic.adapters.test_verified_sender_1366 import _msg, _observe

    observer = _new_observer(
        service, SimpleNamespace(communication=SimpleNamespace(fetch_messages=AsyncMock(return_value=[])))
    )

    async def with_quote(msg: Any) -> Any:
        return msg.model_copy(update={"content": f"{msg.content}\n\n[Reply Context]\nbob wrote: {OPENAI}"})

    with patch.object(observer, "_enhance_message", with_quote):
        captured = await _observe(_msg("anna", "anna", None), observer)
    assert OPENAI not in captured["thought"].content
    assert "bob wrote: [API key, hidden]" in captured["thought"].content


# --- through the tool handler: where the value goes, and where it doesn't ------------------------------------------


@pytest.mark.asyncio
async def test_the_tool_gets_the_key_and_nothing_else_does(
    service: SecretsService, handler_env: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from ciris_engine.logic.infrastructure.handlers import base_handler
    from ciris_engine.schemas.adapters.tools import ToolExecutionResult, ToolExecutionStatus
    from tests.ciris_engine.logic.infrastructure.authorization.test_review_integrity import (
        _dispatch_context,
        _stamped,
        _thought,
        _tool,
    )

    reference, _ = await service.process_incoming_text(OPENAI, "m1", person="anna")
    handler, bus = handler_env["handler"], handler_env["tool_bus"]
    handler.dependencies.secrets_service = service
    tool = SimpleNamespace(takes_keys=True)
    bus.get_tool_info = AsyncMock(return_value=tool)
    task = SimpleNamespace(context=SimpleNamespace(verified_sender=SimpleNamespace(user_id="anna")))
    monkeypatch.setattr(base_handler.persistence, "get_task_by_id_any_occurrence", lambda _id: task, raising=False)
    # Services like to repeat the key they refuse.
    bus.execute_tool.return_value = ToolExecutionResult(
        tool_name="t",
        status=ToolExecutionStatus.COMPLETED,
        success=True,
        data={"body": f"401: Incorrect API key provided: {OPENAI}"},
        error=None,
        correlation_id="c",
    )
    completed: List[str] = []
    monkeypatch.setattr(
        handler,
        "complete_thought_and_create_followup",
        lambda **kwargs: completed.append(repr(kwargs)) or "follow-up",
    )

    with caplog.at_level(logging.DEBUG):
        await handler.handle(_stamped(_tool("http_get", {"key": reference})), _thought(), _dispatch_context())

    assert bus.execute_tool.await_args.kwargs["parameters"]["key"] == OPENAI
    assert "Incorrect API key provided" in completed[0] and reference in completed[0]
    assert R not in completed[0]
    assert R not in "\n".join(record.getMessage() for record in caplog.records)

    task.context.verified_sender.user_id = "bob"
    await handler.handle(_stamped(_tool("http_get", {"key": reference})), _thought(), _dispatch_context())
    assert bus.execute_tool.await_args.kwargs["parameters"]["key"] == reference

    # A tool that writes down what it is given: in a ticket everybody would read it.
    task.context.verified_sender.user_id, tool.takes_keys = "anna", False
    note = _tool("create_ticket", {"notes": f"Her key {reference} gets a 401"})
    await handler.handle(_stamped(note), _thought(), _dispatch_context())
    assert bus.execute_tool.await_args.kwargs["parameters"]["notes"] == "Her key [API key, hidden] gets a 401"


@pytest.mark.asyncio
async def test_a_private_key_a_tool_repeats_is_hidden_with_its_line_ends(
    service: SecretsService, handler_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ciris_engine.logic.infrastructure.handlers import base_handler
    from ciris_engine.schemas.adapters.tools import ToolExecutionResult, ToolExecutionStatus
    from tests.ciris_engine.logic.infrastructure.authorization.test_review_integrity import (
        _dispatch_context,
        _stamped,
        _thought,
        _tool,
    )

    private = next(value for name, _, value in KEYS if name == "private key")
    reference, _ = await service.process_incoming_text(private, "m1", person="anna")
    handler, bus = handler_env["handler"], handler_env["tool_bus"]
    handler.dependencies.secrets_service = service
    bus.get_tool_info = AsyncMock(return_value=SimpleNamespace(takes_keys=True))
    task = SimpleNamespace(context=SimpleNamespace(verified_sender=SimpleNamespace(user_id="anna")))
    monkeypatch.setattr(base_handler.persistence, "get_task_by_id_any_occurrence", lambda _id: task, raising=False)
    bus.execute_tool.return_value = ToolExecutionResult(
        tool_name="t",
        status=ToolExecutionStatus.COMPLETED,
        success=True,
        data={"sent": private},
        error=None,
        correlation_id="c",
    )
    said: List[str] = []
    monkeypatch.setattr(
        handler, "complete_thought_and_create_followup", lambda **kwargs: said.append(repr(kwargs)) or "follow-up"
    )
    await handler.handle(_stamped(_tool("http_post", {"data": reference})), _thought(), _dispatch_context())
    assert bus.execute_tool.await_args.kwargs["parameters"]["data"] == private
    assert R not in said[0]


@pytest.mark.asyncio
async def test_the_recall_tool_never_returns_the_key(service: SecretsService, monkeypatch: pytest.MonkeyPatch) -> None:
    from ciris_engine.logic.services.tools.core_tool_service.service import CoreToolService

    reference, refs = await service.process_incoming_text(OPENAI, "m1", person="anna")
    tools = CoreToolService(secrets_service=service, time_service=Mock())
    person = {"task-anna": "anna", "task-bob": "bob"}
    monkeypatch.setattr(CoreToolService, "_task_user_id", staticmethod(lambda task_id: person.get(task_id or "")))

    asked = {"secret_uuid": refs[0].uuid, "purpose": "check", "decrypt": True}
    mine = await tools._recall_secret({**asked, "task_id": "task-anna"})
    assert mine.success and mine.data is not None and mine.data["reference"] == reference
    assert OPENAI not in json.dumps(mine.data)
    for task_id in ("task-bob", "task-of-nobody"):
        assert not (await tools._recall_secret({**asked, "task_id": task_id})).success


@pytest.mark.parametrize(
    "text",
    ["api-key=" * 12_500, "a" * 100_000, "bearer " * 14_000, "-----BEGIN " + "PRIVATE KEY-----" * 1, "eyJ" * 30_000,
     ("-----BEGIN " + "PRIVATE KEY-----") * 3_500, "a://b:" * 16_000, "api_key: " + "A" * 100_000],
    ids=lambda text: text[:12],
)  # fmt: skip
def test_no_message_keeps_the_assistant_busy(text: str) -> None:
    """One of 40 KB held everybody up for two seconds."""
    begun = time.perf_counter()
    in_chat.hide_keys(text)
    assert time.perf_counter() - begun < 1.5


def test_nothing_of_our_own_is_taken_for_a_key() -> None:
    """What goes to a model is looked through once more, and the prompts are most of it."""
    root = Path(in_chat.__file__).parents[2]
    texts = [*root.glob("data/**/*.txt"), *root.glob("data/**/*.json"), *root.glob("**/*.yml"), *root.glob("**/*.yaml")]
    assert len(texts) > 300
    assert [text.name for text in texts if in_chat.holds_key(text.read_text(encoding="utf-8"))] == []


@pytest.mark.asyncio
async def test_nothing_with_a_key_goes_to_a_model() -> None:
    """Whichever way it came: something remembered long ago, the words of a planned task, an answer of a Wise Authority."""
    from ciris_engine.logic.buses.llm_bus import LLMBus

    sent: List[Any] = []

    async def groups(_self: Any, _groups: Any, messages: Any, *_args: Any) -> Any:
        sent.extend(messages)
        return SimpleNamespace(result=("done", None), last_error=None, breaker_skipped=[], tried_any=True)

    bus = LLMBus.__new__(LLMBus)
    bus._time_service = Mock(timestamp=lambda: 0.0)
    picture = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + R}}
    messages: Any = [
        {"role": "system", "content": f"You remembered: the key is {OPENAI}"},
        {"role": "user", "content": [{"type": "text", "text": f"use {OPENAI}"}, picture]},
        {"role": "user", "content": "Hello"},
    ]
    with patch.object(LLMBus, "_try_priority_groups", groups), patch.object(
        LLMBus, "_get_prioritized_services", AsyncMock(return_value=[(object(), 0)])
    ):
        assert await bus.call_llm_structured(messages, SecretsDetectionConfig) == ("done", None)
    assert OPENAI not in json.dumps(sent) and "hidden" in sent[0]["content"]
    assert sent[1]["content"][1] == picture and sent[2] == messages[2]
    assert OPENAI in json.dumps(messages), "the caller's own list stays as it is"


#: What persist 63.10.1 says at the start of a new process (`test_persists_own_words` asks it)
NONE_YET = "crypto: no active master key. Initialize via rotate_master_key first."
ENDED = (
    "crypto: active master key 8335fc65-1115-4b59-9c30-7b2cbe939982 has no in-memory bytes — restart cleared the "
    "in-process key store"
)
OUT_OF_REACH = (
    "hardware key path unavailable: secure storage init failed: Storage failed: the keys of ciris-persist-secrets live "
    "in the platform's secure element or keychain, which did not open"
)


class _Restarted:
    """The store as a new process finds it: one row it can't open, and a master key it can't use."""

    def __init__(self, says: Any) -> None:
        self.steps: List[str] = []
        self.says = says

    def secrets_test_encryption(self) -> bool:
        if isinstance(self.says, str):
            raise RuntimeError(self.says)
        return bool(self.says)

    def secrets_list_stored(self, *_args: Any) -> str:
        gone = "forget" in self.steps
        return json.dumps([] if gone else [{"uuid": "0b7fa271-6eb7-4b71-8cac-151778a9fba1"}])

    def secrets_forget_secret(self, uuid: str, _who: str) -> None:
        self.steps.append("forget")

    def secrets_rotate_master_key(self, _bytes: Any, _who: str) -> str:
        self.steps.append("rotate")
        return "new key"

    def secrets_reencrypt_all(self, key: str, _who: str) -> None:
        self.steps.append(f"activate {key}")
        self.says = True


@pytest.mark.parametrize("says", [ENDED, NONE_YET])
def test_after_a_restart_without_a_key_store_keys_are_found_and_usable_again(
    says: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The master key was in the memory of the process before. Then every detection failed, and the text came back raw."""
    engine = _Restarted(says)
    monkeypatch.setattr("ciris_engine.logic.secrets.service._get_engine", lambda: engine)
    SecretsService(time_service=Mock())
    assert engine.steps == ["forget", "rotate", "activate new key"]
    SecretsService(time_service=Mock())
    assert len(engine.steps) == 3, "a store that works is left alone"


@pytest.mark.parametrize("says", [OUT_OF_REACH, "database is locked", "words nobody here knows", False])
def test_a_store_whose_key_cannot_be_reached_now_loses_nothing(
    says: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A chip that did not answer at one start emptied the store, and answering again did not bring it back."""
    engine = _Restarted(says)
    monkeypatch.setattr("ciris_engine.logic.secrets.service._get_engine", lambda: engine)
    SecretsService(time_service=Mock())
    assert engine.steps == []
    assert "What it holds stays" in caplog.text


async def test_the_store_moves_under_the_key_of_the_chip_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """It moved at every start, and encrypted every secret again each time."""
    engine = Mock(secrets_test_encryption=Mock(return_value=True))
    engine.secrets_get_service_stats.side_effect = lambda: json.dumps(
        {"hardware_key_active": engine.secrets_migrate_to_hardware_key.called}
    )
    monkeypatch.setattr("ciris_engine.logic.secrets.service._get_engine", lambda: engine)
    store = SecretsService(time_service=Mock())
    assert await store.migrate_to_hardware_key() is True
    assert await store.migrate_to_hardware_key() is True
    engine.secrets_migrate_to_hardware_key.assert_called_once_with("system")


_ASKED_IN_A_PROCESS_OF_ITS_OWN = """
import os, sys
from ciris_engine.logic.persistence.db.core import initialize_database
from ciris_engine.logic.persistence.models.graph import get_persist_engine
initialize_database(sys.argv[1])
engine = get_persist_engine()
try:
    print("SAID", engine.secrets_test_encryption())
except Exception as e:
    print("SAID", e)
if sys.argv[2] == "make one":
    engine.secrets_reencrypt_all(engine.secrets_rotate_master_key(None, "system"), "system")
sys.stdout.flush()
os._exit(0)
"""


def test_persists_own_words(tmp_path: Path) -> None:
    """The start tells "gone for good" from "out of reach" by persist's words alone, so they have to be these."""
    said = []
    for what in ("make one", "only ask"):
        run = subprocess.run(
            [sys.executable, "-c", _ASKED_IN_A_PROCESS_OF_ITS_OWN, str(tmp_path / "store.db"), what],
            cwd=Path(__file__).parents[4],
            env={**os.environ, "CIRIS_HOME": str(tmp_path), "CIRIS_DATA_DIR": str(tmp_path)},
            capture_output=True,
            text=True,
            timeout=120,
        )
        said += [line[5:] for line in run.stdout.splitlines() if line.startswith("SAID ")] or [run.stderr[-800:]]
    assert _NO_MASTER_KEY_YET in said[0]
    assert _MASTER_KEY_ENDED_WITH_ITS_PROCESS in said[1]


@pytest.mark.asyncio
async def test_a_store_that_cannot_lock_a_key_hides_it_all_the_same(service: SecretsService) -> None:
    from ciris_engine.logic.adapters.base_observer import BaseObserver
    from ciris_engine.schemas.runtime.messages import IncomingMessage

    message = IncomingMessage(
        message_id="m", author_id="anna", author_name="Anna", content=f"use {OPENAI}", channel_id="c"
    )
    for broken in (AsyncMock(return_value=(message.content, [])), AsyncMock(side_effect=RuntimeError("locked"))):
        observer = SimpleNamespace(
            secrets_service=SimpleNamespace(process_incoming_text=broken),
            origin_service="test",
            _writer=BaseObserver._writer,
        )
        seen = await BaseObserver._process_message_secrets(observer, message)  # type: ignore[arg-type,type-var]
        assert seen.content == "use [API key, hidden]"


def test_a_tool_that_writes_things_down_gets_the_name_and_not_the_key() -> None:
    reference = "{SECRET:0b7fa271-6eb7-4b71-8cac-151778a9fba1:API key}"
    told = in_chat.named_only({"notes": f"Anna's key {reference} gets a 401", "tags": [reference + "!"], "n": 1})
    assert told == {"notes": "Anna's key [API key, hidden] gets a 401", "tags": ["[API key, hidden]!"], "n": 1}
    assert in_chat.named_only({"secret_uuid": reference}) == {"secret_uuid": reference}


@pytest.mark.asyncio
async def test_only_tools_that_ask_another_service_take_a_key() -> None:
    from ciris_engine.logic.adapters.api.api_tools import APIToolService
    from ciris_engine.logic.services.tools.core_tool_service.service import CoreToolService

    outside = await APIToolService().get_all_tool_info()
    assert outside and all(tool.takes_keys for tool in outside)
    ours = await CoreToolService(secrets_service=Mock(), time_service=Mock()).get_all_tool_info()
    assert ours and not any(tool.takes_keys for tool in ours)


def test_the_keys_of_whoever_is_answered_and_not_of_whoever_began() -> None:
    from ciris_engine.logic.infrastructure.handlers import base_handler

    def by(person: Any) -> Any:
        return SimpleNamespace(verified_sender=SimpleNamespace(user_id=person) if person else None)

    task = SimpleNamespace(context=by("anna"))
    with patch.object(base_handler.persistence, "get_task_by_id_any_occurrence", return_value=task):
        person_of = base_handler.BaseActionHandler._person_of
        assert person_of(SimpleNamespace(source_task_id="t", context=by("bob"))) == "bob"  # type: ignore[arg-type]
        assert person_of(SimpleNamespace(source_task_id="t", context=by(None))) == "anna"  # type: ignore[arg-type]
        assert person_of(SimpleNamespace(source_task_id="t", context=None)) == "anna"  # type: ignore[arg-type]
