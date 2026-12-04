"""Emergency shutdown: works only with a valid composite signature from the seated WA (Eric, 2026-11-08).

Since agent 3.0 the command carries ONE signature (ML-DSA-65-Ed25519) made in the client with the person's
composite key under the domain ``ciris.emergency_shutdown.v1`` (Eric, 2026-12-04). The substrate verifies it under
the signer's held key record. Accord holders (A1/B1/C1) are refused: their emergency act is the accord halt.
"""

import base64
from datetime import datetime, timedelta, timezone

import pytest

from ciris_engine.logic.adapters.api.routes import emergency
from ciris_engine.schemas.services.shutdown import WASignedCommand
from tests.fixtures.composite_engine import CompositeEngine

OWNER = "owner-fedid-1"
NOW = datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc)
DOMAIN = "ciris.emergency_shutdown.v1"


def _engine(*held: str, owner: str | None = OWNER, identity_type: str = "user") -> CompositeEngine:
    engine = CompositeEngine("node-key")
    for identity in held:
        engine.hold(identity, identity_type=identity_type)
    if owner is not None:
        engine.bind_owner("node-key", owner)
    return engine


def _signed(engine: CompositeEngine, signer: str = OWNER, issued: datetime = NOW, domain: str = DOMAIN, **over):
    """What the person's client sends: the composite over the JCS of every field but ``signature``."""
    cmd = WASignedCommand(
        command_id="c1", command_type="SHUTDOWN_NOW", signer_key_id=signer, issued_at=issued, reason="test", signature=""
    )
    signature = engine.sign_as(signer, domain, emergency.canonical_command_bytes(cmd))
    return cmd.model_copy(update={"signature": base64.b64encode(signature).decode(), **over})


def test_the_command_carries_one_signature_field() -> None:
    assert "signature_pqc" not in WASignedCommand.model_fields
    cmd = WASignedCommand(
        command_id="c1", command_type="SHUTDOWN_NOW", signer_key_id=OWNER, issued_at=NOW, reason="r", signature="x"
    )
    assert b'"signature"' not in emergency.canonical_command_bytes(cmd)


def test_the_seated_wa_with_a_valid_signature_is_accepted() -> None:
    engine = _engine(OWNER)
    emergency.verify_command(engine, _signed(engine), now=NOW)
    assert [(d, who) for d, _, who in engine.verify_calls] == [(DOMAIN, OWNER)]


def test_a_lone_ed25519_signature_is_refused() -> None:
    engine = _engine(OWNER)
    cmd = _signed(engine, signature=base64.b64encode(b"\x01" * 64).decode())
    with pytest.raises(emergency.EmergencyRefused, match="Invalid signature"):
        emergency.verify_command(engine, cmd, now=NOW)


def test_a_changed_reason_is_refused() -> None:
    engine = _engine(OWNER)
    with pytest.raises(emergency.EmergencyRefused, match="Invalid signature"):
        emergency.verify_command(engine, _signed(engine, reason="other"), now=NOW)


@pytest.mark.parametrize("other", ["ciris.agent.system_task.v1", "ciris.agent.deferral_resolution.v1"])
def test_the_persons_signature_under_another_domain_is_refused(other: str) -> None:
    engine = _engine(OWNER)
    with pytest.raises(emergency.EmergencyRefused, match="Invalid signature"):
        emergency.verify_command(engine, _signed(engine, domain=other), now=NOW)


def test_a_signer_whose_record_this_node_does_not_hold_is_refused() -> None:
    """The owner's record reaches the node by owner binding or sync; before that the command is refused."""
    engine = _engine()  # nobody held but the node itself
    with pytest.raises(emergency.EmergencyRefused, match="not in the federation directory"):
        emergency.verify_command(engine, _signed(engine), now=NOW)


def test_a_revoked_signer_is_refused() -> None:
    engine = _engine(OWNER)
    cmd = _signed(engine)
    engine.revoke(OWNER)
    with pytest.raises(emergency.EmergencyRefused, match="Invalid signature"):
        emergency.verify_command(engine, cmd, now=NOW)


def test_a_valid_signature_from_someone_other_than_the_seated_wa_is_refused() -> None:
    engine = _engine(OWNER, "stranger")
    with pytest.raises(emergency.EmergencyRefused, match="seated Wise Authority"):
        emergency.verify_command(engine, _signed(engine, signer="stranger"), now=NOW)


def test_an_unowned_node_accepts_no_one() -> None:
    engine = _engine(OWNER, owner=None)
    with pytest.raises(emergency.EmergencyRefused, match="seated Wise Authority"):
        emergency.verify_command(engine, _signed(engine), now=NOW)


@pytest.mark.parametrize("holder", ["A1", "B1", "C1"])
def test_accord_holders_are_sent_to_the_halt(holder: str) -> None:
    engine = _engine(holder, owner=holder, identity_type="accord_holder")
    with pytest.raises(emergency.EmergencyRefused, match="accord halt"):
        emergency.verify_command(engine, _signed(engine, signer=holder), now=NOW)


def test_an_accord_holder_record_under_another_name_is_sent_to_the_halt() -> None:
    engine = _engine(OWNER, identity_type="accord_holder")
    with pytest.raises(emergency.EmergencyRefused, match="accord halt"):
        emergency.verify_command(engine, _signed(engine), now=NOW)


def test_a_stale_command_is_refused() -> None:
    engine = _engine(OWNER)
    with pytest.raises(emergency.EmergencyRefused, match="5-minute"):
        emergency.verify_command(engine, _signed(engine, issued=NOW - timedelta(minutes=6)), now=NOW)
