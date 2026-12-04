"""The one way this repo asks the substrate for a signature: a composite, under a registered domain.

Eric, 2026-12-04: one composite signature everywhere (agent 3.0, persist 62). These hold the wrapper's contract and
the hard cut: no earlier signing verb is called, named or fallen back to anywhere in the product code.
"""

from __future__ import annotations

import base64
import re
from pathlib import Path

import pytest

from ciris_engine.logic.utils import substrate_signing
from ciris_engine.logic.utils.substrate_signing import (
    COMPOSITE_SIGNATURE_ALG,
    COMPOSITE_SIGNATURE_LEN,
    SigningDomain,
    sign_composite,
    sign_composite_b64,
    verify_composite,
)
from tests.fixtures.composite_engine import REGISTERED_DOMAINS, CompositeEngine

ROOT = Path(__file__).resolve().parents[4]
MSG = b"the canonical bytes"


def test_the_wire_name_and_length_are_persists() -> None:
    assert COMPOSITE_SIGNATURE_ALG == "ML-DSA-65-Ed25519"
    assert COMPOSITE_SIGNATURE_LEN == 3373


def test_every_domain_the_agent_uses_is_registered_and_none_is_shared() -> None:
    tags = [d.value for d in SigningDomain]
    assert len(tags) == len(set(tags))
    assert set(tags) <= REGISTERED_DOMAINS
    # Persist seals the audit entry itself; the retired WA tag and the unused route-response tag are not ours.
    assert "ciris.audit_entry.v1" not in tags
    assert "ciris.wa.emergency_shutdown.v1" not in tags
    assert "ciris.agent.verification_route.v1" not in tags


def test_sign_then_verify_round_trips() -> None:
    engine = CompositeEngine("node-a")
    signature = sign_composite(engine, SigningDomain.DSAR_PROOF, MSG)
    assert len(signature) == COMPOSITE_SIGNATURE_LEN
    verify_composite(engine, SigningDomain.DSAR_PROOF, MSG, base64.b64encode(signature).decode(), "node-a")
    assert engine.sign_calls == [("ciris.agent.dsar_proof.v1", MSG)]
    assert engine.verify_calls == [("ciris.agent.dsar_proof.v1", MSG, "node-a")]


@pytest.mark.parametrize("signed_as", list(SigningDomain))
def test_a_signature_under_one_domain_verifies_under_no_other(signed_as: SigningDomain) -> None:
    engine = CompositeEngine("node-a")
    signature = sign_composite_b64(engine, signed_as, MSG)
    for other in SigningDomain:
        if other is signed_as:
            verify_composite(engine, other, MSG, signature, "node-a")
        else:
            with pytest.raises(ValueError, match="verify_composite_invalid"):
                verify_composite(engine, other, MSG, signature, "node-a")


def test_a_changed_message_is_refused() -> None:
    engine = CompositeEngine("node-a")
    signature = sign_composite_b64(engine, SigningDomain.SYSTEM_TASK, MSG)
    with pytest.raises(ValueError, match="verify_composite_invalid"):
        verify_composite(engine, SigningDomain.SYSTEM_TASK, MSG + b"!", signature, "node-a")


def test_a_signer_the_directory_does_not_hold_is_refused_with_persists_token() -> None:
    signer, verifier = CompositeEngine("node-a"), CompositeEngine("node-b")
    signature = sign_composite_b64(signer, SigningDomain.SYSTEM_TASK, MSG)
    with pytest.raises(ValueError, match="^verify_unknown_key"):
        verify_composite(verifier, SigningDomain.SYSTEM_TASK, MSG, signature, "node-a")


def test_a_revoked_signer_is_refused() -> None:
    engine = CompositeEngine("node-a")
    signature = sign_composite_b64(engine, SigningDomain.SYSTEM_TASK, MSG)
    engine.revoke("node-a")
    with pytest.raises(ValueError, match="^verify_signer_revoked"):
        verify_composite(engine, SigningDomain.SYSTEM_TASK, MSG, signature, "node-a")


@pytest.mark.parametrize(
    "signature, token",
    [
        ("", "verify_composite_invalid"),
        ("not base64 !!", "verify_composite_invalid"),
        (base64.b64encode(b"\x01" * 64).decode(), "verify_component_signature"),  # a lone Ed25519 signature
        (base64.b64encode(b"\x01" * 3309).decode(), "verify_component_signature"),  # a lone ML-DSA-65 signature
    ],
)
def test_anything_that_is_not_a_composite_is_refused_before_the_substrate(signature: str, token: str) -> None:
    engine = CompositeEngine("node-a")
    with pytest.raises(ValueError, match=token):
        verify_composite(engine, SigningDomain.SYSTEM_TASK, MSG, signature, "node-a")
    assert engine.verify_calls == []


def test_a_record_naming_no_signer_is_refused() -> None:
    engine = CompositeEngine("node-a")
    signature = sign_composite_b64(engine, SigningDomain.SYSTEM_TASK, MSG)
    with pytest.raises(ValueError, match="verify_not_identity_ref"):
        verify_composite(engine, SigningDomain.SYSTEM_TASK, MSG, signature, "")


def test_verification_as_someone_else_is_a_refusal() -> None:
    """The substrate returns who it verified; anyone but the named signer is not a pass."""

    class _Lying(CompositeEngine):
        def verify_composite_via_directory(self, **kwargs: object) -> str:  # type: ignore[override]
            return "someone-else"

    engine = _Lying("node-a")
    signature = base64.b64encode(b"\x02" * COMPOSITE_SIGNATURE_LEN).decode()
    with pytest.raises(ValueError, match="verify_composite_invalid"):
        verify_composite(engine, SigningDomain.SYSTEM_TASK, MSG, signature, "node-a")


class _EarlierEngine:
    """Only the verbs persist 62 removed. Calling any of them is the regression."""

    def local_derived_key_id(self) -> str:
        return "earlier"

    def _never(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("an earlier signing verb was called")

    local_sign = local_sign_hybrid = local_pqc_sign = verify_hybrid = _never


def test_an_engine_with_only_the_earlier_verbs_signs_and_verifies_nothing() -> None:
    engine = _EarlierEngine()
    with pytest.raises(RuntimeError, match="nothing was signed"):
        sign_composite(engine, SigningDomain.SYSTEM_TASK, MSG)
    signature = base64.b64encode(b"\x02" * COMPOSITE_SIGNATURE_LEN).decode()
    with pytest.raises(RuntimeError, match="NOT verified"):
        verify_composite(engine, SigningDomain.SYSTEM_TASK, MSG, signature, "earlier")


def test_a_short_signature_from_the_substrate_is_not_passed_on() -> None:
    class _Short(CompositeEngine):
        def sign_composite(self, domain: str, message: bytes) -> bytes:
            return b"\x00" * 64

    with pytest.raises(RuntimeError, match="64 bytes"):
        sign_composite(_Short("n"), SigningDomain.SYSTEM_TASK, MSG)


def test_an_unregistered_domain_is_refused_by_the_enum_not_passed_as_text() -> None:
    engine = CompositeEngine("node-a")
    with pytest.raises(ValueError):
        sign_composite(engine, "ciris.made.up.v1", MSG)  # type: ignore[arg-type]
    assert engine.sign_calls == []


def test_the_substrates_refusal_reaches_the_caller_unchanged() -> None:
    with pytest.raises(ValueError, match="ML-DSA-65"):
        sign_composite(CompositeEngine("n", local_signer=False), SigningDomain.SYSTEM_TASK, MSG)


def test_the_wrapper_exports_no_earlier_name() -> None:
    for name in ("sign_hybrid", "sign_classical", "sign_hybrid_required", "verify_hybrid_required", "_compose_hybrid"):
        assert not hasattr(substrate_signing, name), name


#: The removed Engine verbs and the removed wrapper functions and fields. A mention in product code is either a
#: live call (a boot failure on persist 62) or a comment describing a path that no longer exists.
_REMOVED = re.compile(
    r"\blocal_sign\b|\blocal_sign_hybrid\b|\blocal_pqc_sign\b|\.verify_hybrid\b|\bsign_hybrid\b|\bsign_classical\b"
    r"|\bsign_hybrid_required\b|\bverify_hybrid_required\b|\bsignature_pqc\b|\bml_dsa_65_sig\b|\bed25519_sig\b"
)

#: Not the agent's signing surface: the trace wire (lens client, RATCHET's schema), CIRISVerify's attestation, and
#: the credits receipt another service signs. They are outside this cut and named in the changelog.
_OUT_OF_SCOPE = (
    "ciris_adapters/ciris_accord_metrics/",
    "ciris_adapters/ciris_verify/",
    "ciris_engine/schemas/services/agent_credits.py",
    "tools/dev/gen_trace_format_schema.py",
    "tools/qa_runner/",
)


def test_no_product_code_names_a_removed_verb_or_field() -> None:
    hits = []
    for top in ("ciris_engine", "ciris_adapters", "tools/dev"):
        for path in sorted((ROOT / top).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if rel.startswith(_OUT_OF_SCOPE) or "__pycache__" in rel:
                continue
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if _REMOVED.search(line):
                    hits.append(f"{rel}:{n}: {line.strip()[:120]}")
    assert not hits, "\n".join(hits)
