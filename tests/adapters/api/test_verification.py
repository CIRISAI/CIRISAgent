"""Tests for deletion verification API endpoints (one composite signature, agent 3.0).

Deletion proofs are signed and verified through the persist Engine: one
ML-DSA-65-Ed25519 composite under the domain ``ciris.agent.dsar_proof.v1`` over
the RFC 8785 (JCS) canonical bytes. No wheel with persist 62's signing surface
is installed here yet, so these drive the full HTTP surface over
``tests/fixtures/composite_engine`` (that surface and nothing else). Rerun
against the real Engine when the 0.6 wheel exists.
"""

from datetime import datetime, timezone

import pytest
from fastapi import status
from fastapi.testclient import TestClient

from ciris_engine.logic.adapters.api.app import create_app
from ciris_engine.logic.adapters.api.routes.verification import DeletionProof, sign_deletion_proof
from tests.fixtures.composite_engine import CompositeEngine


class _Engine(CompositeEngine):
    def local_public_key_b64(self) -> str:
        """The key-download route's source. Not confirmed present on persist 62: check with the wheel."""
        return "RklYVFVSRS1FRDI1NTE5LUhBTEY="


@pytest.fixture
def test_db():
    """No real database: this file drives the route over the persist 62 signing surface only. (The real-engine
    boot behind the shared fixture stops on the shipped accord manifest signature until it is re-signed.)"""
    return None


@pytest.fixture
def persist_engine():
    """The persist 62 signing surface, wired as the process engine (shadows the real-engine fixture)."""
    import ciris_engine.logic.persistence.models.graph as graph_mod

    prior_engine, prior_dsn = graph_mod._engine, graph_mod._engine_dsn
    fake = _Engine("node-key-1")
    graph_mod._engine, graph_mod._engine_dsn = fake, "sqlite:///:memory:"
    try:
        yield fake
    finally:
        graph_mod._engine, graph_mod._engine_dsn = prior_engine, prior_dsn


@pytest.fixture
def client(persist_engine):
    """Test client with a real persist Engine wired (local Ed25519 identity)."""
    app = create_app()
    return TestClient(app)


@pytest.fixture
def valid_deletion_proof(persist_engine):
    """Create a valid deletion proof signed by the substrate identity."""
    return sign_deletion_proof(
        deletion_id="DEL-TEST-001",
        user_identifier="test@example.com",
        sources_deleted={
            "ciris": {"total_records_deleted": 10, "tables": ["users", "consent"]},
            "sql_db_1": {"total_records_deleted": 5, "tables": ["user_data"]},
        },
        deleted_at=datetime.now(timezone.utc),
    )


class TestVerifyDeletionProof:
    """Test deletion proof verification endpoint."""

    def test_verify_valid_proof(self, client, valid_deletion_proof):
        """Test verifying a valid deletion proof."""
        request_data = {"deletion_proof": valid_deletion_proof.model_dump()}

        response = client.post("/v1/verification/deletion", json=request_data)

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True
        assert data["data"]["valid"] is True
        assert data["data"]["deletion_id"] == "DEL-TEST-001"
        assert data["data"]["user_identifier"] == "test@example.com"
        assert "verified" in data["data"]["message"].lower()
        assert data["data"]["reason"] is None

    def test_verify_tampered_proof(self, client, valid_deletion_proof):
        """Test that tampered proof is rejected."""
        tampered_proof = valid_deletion_proof.model_copy(deep=True)
        tampered_proof.sources_deleted["ciris"]["total_records_deleted"] = 999

        request_data = {"deletion_proof": tampered_proof.model_dump()}

        response = client.post("/v1/verification/deletion", json=request_data)

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is False
        assert data["data"]["valid"] is False
        assert data["data"]["reason"] == "invalid_signature"  # it was checked under this node's key and does not hold

    def test_verify_invalid_signature(self, client, valid_deletion_proof):
        """Test that invalid signature is rejected."""
        invalid_proof = valid_deletion_proof.model_copy(deep=True)
        invalid_proof.signature = "INVALID_SIGNATURE_BASE64=="

        request_data = {"deletion_proof": invalid_proof.model_dump()}

        response = client.post("/v1/verification/deletion", json=request_data)

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is False
        assert data["data"]["valid"] is False

    def test_verify_requires_no_authentication(self, client, valid_deletion_proof):
        """Test that verification is public (no auth required)."""
        request_data = {"deletion_proof": valid_deletion_proof.model_dump()}

        response = client.post("/v1/verification/deletion", json=request_data)

        assert response.status_code == status.HTTP_200_OK

    def test_verify_returns_complete_metadata(self, client, valid_deletion_proof):
        """Test that verification returns complete metadata."""
        request_data = {"deletion_proof": valid_deletion_proof.model_dump()}

        response = client.post("/v1/verification/deletion", json=request_data)

        data = response.json()["data"]
        assert "deletion_id" in data
        assert "user_identifier" in data
        assert "deleted_at" in data
        assert "sources_count" in data
        assert "total_records" in data
        assert "message" in data
        assert "verified_at" in data
        assert data["sources_count"] == 2  # ciris + sql_db_1
        assert data["total_records"] == 15  # 10 + 5

    def test_verify_invalid_request_format(self, client):
        """Test verification with invalid request format."""
        request_data = {"deletion_proof": {"invalid": "data"}}

        response = client.post("/v1/verification/deletion", json=request_data)

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


class TestPublicVerificationPage:
    """Test public verification page endpoint."""

    def test_get_public_verification_page(self, client):
        """Test getting public verification HTML page."""
        deletion_id = "DEL-TEST-001"

        response = client.get(f"/v1/verification/public/{deletion_id}")

        assert response.status_code == status.HTTP_200_OK
        assert "text/html" in response.headers["content-type"]
        assert deletion_id in response.text
        assert "Deletion Verification" in response.text
        assert "GDPR" in response.text

    def test_public_page_includes_instructions(self, client):
        """Test that public page includes verification instructions."""
        deletion_id = "DEL-TEST-001"

        response = client.get(f"/v1/verification/public/{deletion_id}")

        assert "How to Verify" in response.text
        assert "/v1/verification/deletion" in response.text
        assert "Manual Verification" in response.text


class TestDownloadPublicKey:
    """Test public key download endpoint."""

    def test_download_current_public_key(self, client, persist_engine):
        """Test downloading the current public key (base64 Ed25519)."""
        key_id = persist_engine.local_derived_key_id()

        response = client.get(f"/v1/verification/keys/{key_id}.pub")

        assert response.status_code == status.HTTP_200_OK
        assert response.text == persist_engine.local_public_key_b64()
        assert f"{key_id}.pub" in response.headers["content-disposition"]

    def test_download_nonexistent_key_fails(self, client):
        """Test downloading non-existent public key."""
        response = client.get("/v1/verification/keys/NONEXISTENT_KEY.pub")

        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestManualSignatureVerification:
    """Test manual signature verification endpoint."""

    @staticmethod
    def _manual_request(proof: DeletionProof) -> dict:
        return {
            "deletion_id": proof.deletion_id,
            "user_identifier": proof.user_identifier,
            "sources_deleted": proof.sources_deleted,
            "deleted_at": proof.deleted_at,
            "signature": proof.signature,
            "public_key_id": proof.public_key_id,
        }

    def test_manual_verification_success(self, client, valid_deletion_proof):
        """Test manual signature verification."""
        response = client.post("/v1/verification/verify-signature", json=self._manual_request(valid_deletion_proof))

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True
        assert data["data"]["valid"] is True
        assert data["metadata"]["manual_verification"] is True

    def test_manual_verification_tampered_data(self, client, valid_deletion_proof):
        """Test manual verification with tampered deletion data."""
        request_data = self._manual_request(valid_deletion_proof)
        request_data["user_identifier"] = "attacker@example.com"

        response = client.post("/v1/verification/verify-signature", json=request_data)

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is False
        assert data["data"]["valid"] is False


class TestGetCurrentPublicKeyInfo:
    """Test current public key info endpoint."""

    def test_get_current_key_info(self, client, persist_engine):
        """Test getting current public key information."""
        response = client.get("/v1/verification/keys/current")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True
        assert data["data"]["public_key_id"] == persist_engine.local_derived_key_id()
        assert data["data"]["download_url"].endswith(".pub")
        assert "ML-DSA-65-Ed25519" in data["data"]["algorithm"]
        assert "ciris.agent.dsar_proof.v1" in data["data"]["algorithm"]


class TestVerificationIntegration:
    """Integration tests for verification flow."""

    def test_complete_verification_flow(self, client, persist_engine):
        """Test complete verification flow from signing to verification."""
        # 1. Sign a deletion via the substrate identity
        proof = sign_deletion_proof(
            deletion_id="INTEGRATION-001",
            user_identifier="integration@example.com",
            sources_deleted={
                "ciris": {"total_records_deleted": 20},
                "external": {"total_records_deleted": 10},
            },
            deleted_at=datetime.now(timezone.utc),
        )
        assert proof.public_key_id == persist_engine.local_derived_key_id()

        # 2. Verify the deletion proof
        verify_response = client.post("/v1/verification/deletion", json={"deletion_proof": proof.model_dump()})
        assert verify_response.status_code == status.HTTP_200_OK
        assert verify_response.json()["data"]["valid"] is True
        assert verify_response.json()["data"]["total_records"] == 30

        # 3. Get current key info
        key_info_response = client.get("/v1/verification/keys/current")
        assert key_info_response.status_code == status.HTTP_200_OK
        key_id = key_info_response.json()["data"]["public_key_id"]

        # 4. Download public key
        key_response = client.get(f"/v1/verification/keys/{key_id}.pub")
        assert key_response.status_code == status.HTTP_200_OK

        # 5. Manual verification
        manual_response = client.post(
            "/v1/verification/verify-signature",
            json={
                "deletion_id": proof.deletion_id,
                "user_identifier": proof.user_identifier,
                "sources_deleted": proof.sources_deleted,
                "deleted_at": proof.deleted_at,
                "signature": proof.signature,
                "public_key_id": proof.public_key_id,
                },
        )
        assert manual_response.status_code == status.HTTP_200_OK
        assert manual_response.json()["data"]["valid"] is True

    def test_a_proof_naming_another_signer_is_invalid(self, client, persist_engine, valid_deletion_proof):
        """The route attests THIS node's deletions: another held identity's valid signature is not a proof."""
        import base64

        from ciris_engine.logic.adapters.api.routes.verification import _canonical_proof_bytes

        persist_engine.hold("someone-else")
        canonical = _canonical_proof_bytes(
            valid_deletion_proof.deletion_id,
            valid_deletion_proof.user_identifier,
            valid_deletion_proof.sources_deleted,
            valid_deletion_proof.deleted_at,
        )
        forged = valid_deletion_proof.model_copy(
            update={
                "public_key_id": "someone-else",
                "signature": base64.b64encode(
                    persist_engine.sign_as("someone-else", "ciris.agent.dsar_proof.v1", canonical)
                ).decode(),
            }
        )
        response = client.post("/v1/verification/deletion", json={"deletion_proof": forged.model_dump()})
        data = response.json()["data"]
        assert data["valid"] is False
        # Nothing was checked, and the answer says so: a genuine proof from before this node's key changed names
        # another key as well, and must not read as a bad signature (CIRISAgent#1220).
        assert data["reason"] == "unknown_key"
        assert data["message"].startswith("Unknown key") and "Invalid signature" not in data["message"]


class TestVerificationErrorHandling:
    """Test error handling in verification endpoints."""

    def test_verify_with_malformed_proof(self, client):
        """Test verification with malformed proof data."""
        request_data = {
            "deletion_proof": {
                "deletion_id": "TEST",
                # Missing required fields
            }
        }

        response = client.post("/v1/verification/deletion", json=request_data)

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    def test_manual_verify_with_missing_fields(self, client):
        """Test manual verification with missing fields."""
        request_data = {
            "deletion_id": "TEST",
            # Missing other required fields
        }

        response = client.post("/v1/verification/verify-signature", json=request_data)

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


class TestOneCompositeSignature:
    """Eric, 2026-12-04: one composite signature everywhere."""

    def test_a_proof_carries_one_signature_and_names_its_algorithm(self, persist_engine, valid_deletion_proof):
        import base64

        assert "signature_pqc" not in DeletionProof.model_fields
        assert valid_deletion_proof.signature_alg == "ML-DSA-65-Ed25519"
        assert len(base64.b64decode(valid_deletion_proof.signature)) == 3373
        assert [d for d, _ in persist_engine.sign_calls] == ["ciris.agent.dsar_proof.v1"]

    def test_a_lone_ed25519_signature_is_invalid(self, client, valid_deletion_proof):
        import base64

        lone = valid_deletion_proof.model_copy(update={"signature": base64.b64encode(b"\x01" * 64).decode()})
        response = client.post("/v1/verification/deletion", json={"deletion_proof": lone.model_dump()})
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["data"]["valid"] is False

    def test_a_signature_made_under_another_domain_is_invalid(self, client, persist_engine, valid_deletion_proof):
        import base64

        from ciris_engine.logic.adapters.api.routes.verification import _canonical_proof_bytes

        canonical = _canonical_proof_bytes(
            valid_deletion_proof.deletion_id,
            valid_deletion_proof.user_identifier,
            valid_deletion_proof.sources_deleted,
            valid_deletion_proof.deleted_at,
        )
        other = persist_engine.sign_composite("ciris.agent.external_data_sql.v1", canonical)
        moved = valid_deletion_proof.model_copy(update={"signature": base64.b64encode(other).decode()})
        response = client.post("/v1/verification/deletion", json={"deletion_proof": moved.model_dump()})
        assert response.json()["data"]["valid"] is False

    def test_another_algorithm_name_is_invalid(self, client, valid_deletion_proof):
        named = valid_deletion_proof.model_copy(update={"signature_alg": "Ed25519"})
        response = client.post("/v1/verification/deletion", json={"deletion_proof": named.model_dump()})
        assert response.json()["data"]["valid"] is False
        assert response.json()["data"]["reason"] == "unsupported_algorithm"
