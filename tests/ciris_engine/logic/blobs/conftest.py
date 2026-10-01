"""Fixtures for the drive reader tests; the fakes live in `_drive_fakes`."""

import sys
import types

import pytest

from tests.ciris_engine.logic.blobs._drive_fakes import NODE, BlobPurpose, FakeEngine, FakeGate, GateVerdict


@pytest.fixture
def engine() -> FakeEngine:
    return FakeEngine()


@pytest.fixture
def reader(engine: FakeEngine):
    from ciris_engine.logic.blobs.drive_reader import DriveReader

    return DriveReader(engine_provider=lambda: engine, viewer_provider=lambda _e: NODE)


@pytest.fixture
def fake_gate(monkeypatch) -> FakeGate:
    """A fake `ciris_engine.logic.blobs.gate` at the exact path the reader imports."""
    state = FakeGate(verdict=GateVerdict(admitted=True, tier="A", sniffed_media_type="text/plain", text="hello"))
    module = types.ModuleType("ciris_engine.logic.blobs.gate")

    def admit_blob(
        data, *, purpose, declared_media_type, declared_size, expected_sha256, require_digest=True, policy=None
    ):
        state.calls.append(
            {
                "data": data,
                "purpose": purpose,
                "declared_media_type": declared_media_type,
                "declared_size": declared_size,
                "expected_sha256": expected_sha256,
                "require_digest": require_digest,
                "policy": policy,
            }
        )
        return state.verdict

    module.BlobPurpose = BlobPurpose  # type: ignore[attr-defined]
    module.GateVerdict = GateVerdict  # type: ignore[attr-defined]
    module.admit_blob = admit_blob  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ciris_engine.logic.blobs.gate", module)
    return state


@pytest.fixture
def no_gate(monkeypatch) -> None:
    """The gate module is not installed: importing it fails."""
    monkeypatch.setitem(sys.modules, "ciris_engine.logic.blobs.gate", None)
