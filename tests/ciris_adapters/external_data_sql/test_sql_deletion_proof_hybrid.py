"""The SQL adapter's GDPR deletion proof carries one composite signature under its own domain (agent 3.0)."""

import base64

import pytest
from sqlalchemy import create_engine, text

from ciris_adapters.external_data_sql.dialects import get_dialect
from ciris_adapters.external_data_sql.schemas import (
    PrivacyColumnMapping,
    PrivacySchemaConfig,
    PrivacyTableMapping,
    SQLConnectorConfig,
    SQLDialect,
)
from ciris_adapters.external_data_sql.service import SQLToolService


from tests.fixtures.composite_engine import CompositeEngine


def _Signer(pqc: bool = True) -> CompositeEngine:
    return CompositeEngine("node-key-1", local_signer=pqc)


def _service(tmp_path, signer: CompositeEngine) -> SQLToolService:
    config = SQLConnectorConfig(
        connector_id="t",
        connection_string=f"sqlite:///{tmp_path / 'db.sqlite'}",
        dialect=SQLDialect.SQLITE,
        privacy_schema=PrivacySchemaConfig(
            tables=[
                PrivacyTableMapping(
                    table_name="users",
                    identifier_column="user_id",
                    columns=[PrivacyColumnMapping(column_name="email", data_type="email", is_identifier=True)],
                )
            ],
            global_identifier_column="user_id",
        ),
    )
    svc = SQLToolService(config=config)
    svc._engine = create_engine(config.connection_string)
    with svc._engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (user_id TEXT, email TEXT)"))
    svc._dialect = get_dialect("sqlite")
    svc._signer = signer
    return svc


@pytest.mark.asyncio
async def test_the_deletion_proof_is_one_composite_signature(tmp_path) -> None:
    signer = _Signer()
    result = await _service(tmp_path, signer)._verify_deletion({"user_identifier": "gone"}, "c1")
    proof = result.data["cryptographic_proof"]
    algo, key_id, signature = proof.split(":")
    assert (algo, key_id) == ("ML-DSA-65-Ed25519", "node-key-1")
    assert len(base64.b64decode(signature)) == 3373
    assert [d for d, _ in signer.sign_calls] == ["ciris.agent.external_data_sql.v1"]
    # It verifies under its own domain and under no other.
    (domain, message), = signer.sign_calls
    signer.verify_composite_via_directory(domain, message, base64.b64decode(signature), "node-key-1")
    with pytest.raises(ValueError, match="verify_composite_invalid"):
        signer.verify_composite_via_directory("ciris.agent.dsar_proof.v1", message, base64.b64decode(signature), "node-key-1")


@pytest.mark.asyncio
async def test_no_proof_when_the_composite_cannot_be_made(tmp_path) -> None:
    result = await _service(tmp_path, _Signer(pqc=False))._verify_deletion({"user_identifier": "gone"}, "c1")
    assert result.data["cryptographic_proof"] is None
