"""The drive tools on CoreToolService: registered, read-only, honest about state."""

from unittest.mock import MagicMock

import pytest

from ciris_engine.logic.services.tools.core_tool_service.service import CoreToolService
from tests.ciris_engine.logic.blobs._drive_fakes import FAMILY, FakeEngine, GateVerdict, add_file


@pytest.fixture
def service(reader):
    return CoreToolService(secrets_service=MagicMock(), time_service=None, drive_reader=reader)


async def test_drive_tools_are_registered_with_guidance(service):
    names = await service.get_available_tools()
    assert {"list_drive_files", "read_drive_file"} <= set(names)
    for name in ("list_drive_files", "read_drive_file"):
        info = await service.get_tool_info(name)
        assert info is not None and info.dma_guidance is not None
        assert "read-only" in info.tags
        # Read-only on the owner's own node; owner-only is stated as guidance.
        assert info.dma_guidance.requires_approval is False
        assert "owner" in info.dma_guidance.when_not_to_use
    read = await service.get_tool_info("read_drive_file")
    assert read.parameters.properties["purpose"]["enum"] == [
        "model_text",
        "model_vision",
        "document_text_extraction",
    ]
    assert set(read.parameters.required) == {"attestation_id", "purpose"}


async def test_no_drive_tool_parameter_can_write_or_send():
    svc = CoreToolService(secrets_service=None, time_service=None)
    for name in ("list_drive_files", "read_drive_file"):
        props = set((await svc.get_tool_info(name)).parameters.properties)
        assert not props & {"content", "data", "bytes", "body", "url", "recipient", "to", "destination", "path"}


async def test_list_reports_states_honestly(service, engine: FakeEngine):
    add_file(engine, "here", b"hi", asserted_at="2026-09-02T00:00:00.000Z")
    add_file(engine, "away", b"hi", blob=False, asserted_at="2026-09-01T00:00:00.000Z")
    res = await service.execute_tool("list_drive_files", {})
    assert res.success
    files = {f["attestation_id"]: f for f in res.data["files"]}
    assert files["here"]["byte_state"] == "here"
    assert files["away"]["byte_state"] == "not_fetched"
    assert "another device" in files["away"]["byte_detail"]
    assert files["away"]["filename"] is None and files["away"]["description"] == "sealed"
    assert "never state a copy count" in res.data["custody_note"]


async def test_list_refusal_is_a_failed_result_with_the_reason(service):
    res = await service.execute_tool("list_drive_files", {"cohort": "family"})
    assert not res.success and res.error.startswith("drive.room_id_required")


async def test_read_returns_admitted_text(service, engine, fake_gate):
    add_file(engine, "f1", b"hello")
    res = await service.execute_tool("read_drive_file", {"attestation_id": "f1", "purpose": "model_text"})
    assert res.success and res.data["text"] == "hello" and res.data["admitted"] is True


async def test_read_surfaces_the_gate_refusal(service, engine, fake_gate):
    fake_gate.verdict = GateVerdict(admitted=False, reason_id="gate.polyglot", detail="zip after IEND")
    add_file(engine, "f1", b"\x89PNG", media_type="image/png")
    res = await service.execute_tool("read_drive_file", {"attestation_id": "f1", "purpose": "model_vision"})
    assert not res.success
    assert res.error == "gate.polyglot: zip after IEND"
    assert "text" not in res.data and "vision_ref" not in res.data


async def test_read_of_a_family_file_passes_cohort_and_room(service, engine, fake_gate):
    add_file(engine, "ff", b"fam", cohort="family", room=FAMILY)
    res = await service.execute_tool(
        "read_drive_file", {"attestation_id": "ff", "purpose": "model_text", "cohort": "family", "room_id": FAMILY}
    )
    assert res.success and res.data["file"]["room_id"] == FAMILY


async def test_read_rejects_unknown_purpose_without_touching_the_drive(service, engine, fake_gate):
    add_file(engine, "f1", b"hello")
    res = await service.execute_tool("read_drive_file", {"attestation_id": "f1", "purpose": "upload"})
    assert not res.success and not engine.calls


async def test_validate_parameters(service):
    assert await service.validate_parameters("list_drive_files", {})
    assert await service.validate_parameters("read_drive_file", {"attestation_id": "x", "purpose": "model_text"})
    assert not await service.validate_parameters("read_drive_file", {"attestation_id": "x", "purpose": "nope"})
    assert not await service.validate_parameters("read_drive_file", {"purpose": "model_text"})
