"""The owner's pause survives a restart and only the owner's resume releases it.

Eric, 2026-12-02, on the Interact screen's stop: "make it reversible, should be
a halt not shutdown, so pause the runtime". CIRISConstitution's derivation from
the text and his rulings (relayed, cited as the derivation, not a new ruling):
the pause is recorded, read at start before anything runs, lifted only by a
resume, independent of the accord halt; each pause and resume (and each start
that comes up paused) is an entry in the agent's own audit log; no signed row.
"""

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Tuple
from unittest.mock import AsyncMock, Mock

import pytest

from ciris_engine.logic.utils import owner_pause as op
from ciris_engine.logic.utils.owner_pause import (
    AUDIT_HELD_ACROSS_START,
    AUDIT_PAUSE,
    AUDIT_RESUME,
    OwnerPauseRecord,
    clear_owner_pause,
    read_owner_pause,
    write_owner_pause,
)

# The processor fixtures (a real AgentProcessor with mocked state processors and a mocked halt latch).
from tests.ciris_engine.logic.processors.core.test_accord_halt_processor_holds import (  # noqa: F401
    NOT_HALTED,
    latch,
    llm,
    processor,
)

pytestmark = pytest.mark.real_halt_latch

NOW = datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)


@pytest.fixture
def pause_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "data" / op.OWNER_PAUSE_FILENAME
    monkeypatch.setattr(op, "owner_pause_path", lambda: path)
    return path


class Audit:
    def __init__(self) -> None:
        self.events: List[Tuple[str, Any]] = []

    async def log_event(self, event_type: str, data: Any, **_: object) -> None:
        self.events.append((event_type, data))


# ------------------------------------------------------------------ the record


def test_no_record_is_no_pause(pause_file: Path) -> None:
    assert read_owner_pause() is None


def test_a_written_pause_reads_back_and_a_clear_removes_it(pause_file: Path) -> None:
    rec = OwnerPauseRecord(paused_by="wa-owner", paused_at=NOW, reason="stop", step="PERFORM_DMAS")
    assert write_owner_pause(rec)
    assert read_owner_pause() == rec
    assert not list(pause_file.parent.glob(".owner_pause.*")), "the temp file is renamed into place"
    assert clear_owner_pause() and read_owner_pause() is None
    assert clear_owner_pause(), "clearing nothing is fine"


@pytest.mark.parametrize("content", ["", "{not json", '{"paused_at": "never"}'])
def test_a_damaged_record_still_holds_the_agent_paused(pause_file: Path, content: str) -> None:
    """Someone pressed stop: a damaged file must not release the brake."""
    pause_file.parent.mkdir(parents=True)
    pause_file.write_text(content)
    rec = read_owner_pause()
    assert rec is not None and rec.unreadable


# ------------------------------------------------------------------ the control service


def _service(agent_processor: Any, audit: Audit) -> Any:
    from ciris_engine.logic.services.runtime.control_service.service import RuntimeControlService

    runtime = Mock(agent_processor=agent_processor, audit_service=audit)
    svc = RuntimeControlService(runtime=runtime, time_service=Mock(now=Mock(return_value=NOW)))
    return svc


def _agent_processor() -> Mock:
    state = {"paused": False}

    async def pause() -> bool:
        state["paused"] = True
        return True

    async def resume() -> bool:
        was = state["paused"]
        state["paused"] = False
        return was

    ap = Mock(pause_processing=AsyncMock(side_effect=pause), resume_processing=AsyncMock(side_effect=resume))
    ap.is_paused = Mock(side_effect=lambda: state["paused"])
    ap._pipeline_controller.get_current_state.return_value = Mock(current_step="PERFORM_DMAS")
    return ap


@pytest.mark.asyncio
async def test_pause_records_who_and_where_then_resume_clears_and_records_who(
    pause_file: Path, latch, monkeypatch  # noqa: F811
) -> None:
    latch.state = NOT_HALTED
    audit = Audit()
    svc = _service(_agent_processor(), audit)

    paused = await svc.pause_processing(reason="press", actor="wa-owner")
    assert paused.success
    rec = read_owner_pause()
    assert rec is not None and rec.paused_by == "wa-owner" and rec.reason == "press" and rec.step == "PERFORM_DMAS"
    assert [e for e, _ in audit.events] == [AUDIT_PAUSE]
    assert audit.events[0][1].actor == "wa-owner" and audit.events[0][1].metadata["step"] == "PERFORM_DMAS"

    resumed = await svc.resume_processing(actor="wa-owner")
    assert resumed.success
    assert read_owner_pause() is None
    assert [e for e, _ in audit.events] == [AUDIT_PAUSE, AUDIT_RESUME]
    assert audit.events[1][1].actor == "wa-owner"


@pytest.mark.asyncio
async def test_a_resume_under_an_accord_halt_leaves_the_owners_pause_standing(
    pause_file: Path, latch  # noqa: F811
) -> None:
    """A person's resume does nothing under a halt, and does not spend the pause either."""
    latch.state = NOT_HALTED
    audit = Audit()
    svc = _service(_agent_processor(), audit)
    await svc.pause_processing(reason="press", actor="wa-owner")

    from tests.ciris_engine.logic.processors.core.test_accord_halt_processor_holds import HALTED

    latch.state = HALTED
    refused = await svc.resume_processing(actor="wa-owner")
    assert not refused.success
    assert read_owner_pause() is not None, "the owner's pause still stands after the halt ends"
    assert AUDIT_RESUME not in [e for e, _ in audit.events]


@pytest.mark.asyncio
async def test_pausing_twice_writes_one_record_and_one_entry(pause_file: Path, latch) -> None:  # noqa: F811
    latch.state = NOT_HALTED
    audit = Audit()
    svc = _service(_agent_processor(), audit)
    await svc.pause_processing(reason="first", actor="wa-owner")
    await svc.pause_processing(reason="second", actor="wa-other")
    rec = read_owner_pause()
    assert rec is not None and rec.reason == "first"
    assert [e for e, _ in audit.events] == [AUDIT_PAUSE]


# ------------------------------------------------------------------ the processor


@pytest.mark.asyncio
async def test_a_start_with_a_standing_pause_comes_up_paused_and_says_so(
    pause_file: Path, processor  # noqa: F811
) -> None:
    write_owner_pause(OwnerPauseRecord(paused_by="wa-owner", paused_at=NOW, reason="press", step="PERFORM_DMAS"))
    audit = Audit()
    processor.services.audit_service = audit

    await processor._come_up_paused_if_owner_paused()

    assert processor.is_paused()
    assert [e for e, _ in audit.events] == [AUDIT_HELD_ACROSS_START]
    assert audit.events[0][1].actor == "wa-owner"


@pytest.mark.asyncio
async def test_a_start_with_no_pause_runs(pause_file: Path, processor) -> None:  # noqa: F811
    await processor._come_up_paused_if_owner_paused()
    assert not processor.is_paused()


@pytest.mark.asyncio
async def test_nothing_runs_while_paused_and_a_shutdown_still_gets_through(
    pause_file: Path, processor, llm, latch, monkeypatch  # noqa: F811
) -> None:
    """Before: the pause wait saw only a resume, so SIGTERM to a paused agent hung until killed."""
    from ciris_engine.logic.processors.core import main_processor as mp

    latch.state = NOT_HALTED
    monkeypatch.setattr(mp, "PAUSE_SHUTDOWN_POLL_SECONDS", 0.01)
    shutdown = {"requested": False}
    monkeypatch.setattr(mp, "is_global_shutdown_requested", lambda: shutdown["requested"])
    await processor.pause_processing()

    waiting = asyncio.ensure_future(processor._check_pause_state())
    await asyncio.sleep(0.05)
    assert not waiting.done(), "a paused processor waits"
    llm.call_llm_structured.assert_not_awaited()

    shutdown["requested"] = True
    assert await asyncio.wait_for(waiting, timeout=1.0) is True


@pytest.mark.asyncio
async def test_the_shutdown_processor_skips_the_closing_dialogue_under_the_owners_pause(
    pause_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ciris_engine.logic.processors.states.shutdown_processor as spm

    async def not_halted(*_: object, **__: object) -> Any:
        return NOT_HALTED

    monkeypatch.setattr(spm, "read_halt_latch", not_halted)
    write_owner_pause(OwnerPauseRecord(paused_by="wa-owner", paused_at=NOW))
    sp = object.__new__(spm.ShutdownProcessor)
    sp.shutdown_complete = False
    sp.shutdown_result = None
    sp._consent_evaluated = False
    sp.condition_evaluator = Mock(requires_consent=AsyncMock(side_effect=AssertionError("no dialogue")))

    result = await sp._process_shutdown(1)

    assert result.shutdown_ready and result.reason == "owner_paused"
    assert sp.shutdown_complete
