"""The trace's audit_signature is the digest of the audit entry's signature bytes (RATCHET crc-v1e section 9).

A composite signature is 3,373 bytes (about 4,500 characters of base64); the member holds 256, so on the first 0.6
run the egress filter cut it on every trace.
"""

import base64
import hashlib
import re

from ciris_adapters.ciris_accord_metrics.services import audit_signature_reference

RAW = bytes(range(256)) * 13 + bytes(45)  # 3,373 bytes


def test_the_digest_is_of_the_raw_bytes_not_the_base64_text() -> None:
    assert len(RAW) == 3373
    text = base64.b64encode(RAW).decode("ascii")
    value = audit_signature_reference(text)
    assert value == "sha256:" + hashlib.sha256(RAW).hexdigest()
    assert value != "sha256:" + hashlib.sha256(text.encode()).hexdigest()
    assert value is not None and len(value) == 71 and re.fullmatch(r"sha256:[0-9a-f]{64}", value)


def test_either_base64_alphabet_and_missing_padding_give_the_same_digest() -> None:
    expected = "sha256:" + hashlib.sha256(RAW).hexdigest()
    assert audit_signature_reference(base64.urlsafe_b64encode(RAW).decode("ascii")) == expected
    assert audit_signature_reference(base64.b64encode(RAW).decode("ascii").rstrip("=")) == expected


def test_no_signature_is_null_and_text_that_is_not_a_signature_is_not_hashed() -> None:
    assert audit_signature_reference(None) is None
    assert audit_signature_reference("") is None
    assert audit_signature_reference("not base64 !!") is None
