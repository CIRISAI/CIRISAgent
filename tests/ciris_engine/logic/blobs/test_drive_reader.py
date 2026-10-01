"""DriveReader: listing, opening, byte states, descriptors, digests and the gate.

Contract: CIRISClient FSD/MEDIA_EDGE.md §9; substrate: persist v52.0.1 PyO3,
edge v38.1.0, server v0.5.218 (see the module docstring of drive_reader).
"""

import hashlib
import json
import sys

import pytest

from ciris_engine.logic.blobs.drive_reader import WHOLE_READ_CAP_BYTES, DriveReader, content_aad, render_signed_instant
from ciris_engine.schemas.services.drive import ByteState, DescriptionState, DriveRefusalReason
from tests.ciris_engine.logic.blobs._drive_fakes import (
    COMMUNITY,
    FAMILY,
    NODE,
    OWNER,
    FakeEngine,
    add_file,
    edge_aad,
    sha,
)

# ── AAD: edge's binding, byte for byte ──────────────────────────────────────


def test_content_aad_matches_edge_spec_byte_for_byte():
    got = content_aad("alice", "2026-01-01T00:34:56.789123Z", "body")
    want = (
        b"ciris.edge.blob.aad.v1\x00"
        + b"\x00\x00\x00\x05alice"
        + b"\x00\x00\x00\x182026-01-01T00:34:56.789Z"
        + b"\x00\x00\x00\x04body"
    )
    assert got == want


@pytest.mark.parametrize(
    "stored, signed",
    [
        ("2026-09-02T12:34:56.789Z", "2026-09-02T12:34:56.789Z"),
        ("2026-09-02T12:34:56.789999999Z", "2026-09-02T12:34:56.789Z"),  # truncate, never round
        ("2026-09-02T12:34:56Z", "2026-09-02T12:34:56.000Z"),
        ("2026-09-02T12:34:56.5+00:00", "2026-09-02T12:34:56.500Z"),  # pre-v39 rendering
        ("2026-09-02T14:34:56.250+02:00", "2026-09-02T12:34:56.250Z"),
    ],
)
def test_render_signed_instant_is_persists_rendering(stored, signed):
    assert render_signed_instant(stored) == signed


# ── listing ─────────────────────────────────────────────────────────────────


def test_lists_only_this_rooms_files_newest_first_through_the_gated_door(engine: FakeEngine, reader: DriveReader):
    add_file(engine, "f-old", b"old", asserted_at="2026-09-01T00:00:00.000Z")
    add_file(engine, "f-new", b"new", asserted_at="2026-09-30T00:00:00.000Z")
    add_file(engine, "f-other-owner", b"x", room="bob-fed")  # someone else's self row
    add_file(engine, "f-family", b"fam", cohort="family", room=FAMILY)

    page = reader.list_files("self")

    assert page.refusal is None
    assert page.room_id == OWNER
    assert [e.attestation_id for e in page.entries] == ["f-new", "f-old"]
    first = engine.called("list_attestations")[0]
    assert first[1] == {"cohort_scope": "self", "dimension_exact": "file:v1"}
    assert first[4] == NODE, "the gate must be asked as this node's content occurrence"


def test_listing_opens_the_sealed_descriptor_when_the_bytes_are_here(engine, reader):
    add_file(engine, "f1", b"hello", filename="boat.txt", media_type="text/plain")
    e = reader.list_files().entries[0]
    assert (e.filename, e.media_type, e.description) == ("boat.txt", "text/plain", DescriptionState.OPENED)
    assert e.byte_state is ByteState.HERE
    assert e.size == 5
    assert e.copies_observable is False


def test_sealed_descriptor_is_unknown_when_bytes_are_not_here(engine, reader):
    add_file(engine, "f1", b"hello", filename="secret.txt", blob=False)
    e = reader.list_files().entries[0]
    assert e.byte_state is ByteState.NOT_FETCHED
    assert "another device" in e.byte_detail
    assert e.filename is None and e.media_type is None
    assert e.description is DescriptionState.SEALED


def test_clear_row_reads_its_clear_description(engine, reader):
    add_file(engine, "f1", b"hello", tier="plaintext", filename="pub.txt", content_digest=None)
    e = reader.list_files().entries[0]
    assert (e.filename, e.media_type, e.description) == ("pub.txt", "text/plain", DescriptionState.CLEAR)
    assert e.declared_plaintext_sha256 is None


def test_listing_never_surfaces_the_at_rest_hash(engine, reader):
    row = add_file(engine, "f1", b"hello")
    e = reader.list_files().entries[0]
    at_rest = row["attestation_envelope"]["content"]["content_sha256"]
    assert at_rest not in json.dumps(e.model_dump(mode="json"))
    assert e.declared_plaintext_sha256 == sha(b"hello")


@pytest.mark.parametrize(
    "token, state",
    [
        ("blob_not_held", ByteState.NOT_FETCHED),
        ("blob_not_granted", ByteState.NOT_GRANTED),
        ("blob_not_party_to", ByteState.NOT_GRANTED),
        ("blob_evicted", ByteState.EVICTED),
        ("blob_seal_did_not_open", ByteState.SEAL_MISMATCH),
        ("blob_withdrawn", ByteState.WITHDRAWN),
        ("blob_backend", ByteState.UNOPENED),
    ],
)
def test_each_substrate_refusal_is_its_byte_state(engine, reader, token, state):
    add_file(engine, "f1", b"hello", error=token)
    e = reader.list_files().entries[0]
    assert e.byte_state is state


def test_a_chunk_dag_mid_pull_is_not_fetched_not_here(engine, reader):
    # Only the manifest (a few hundred bytes) is held at the file's address.
    add_file(engine, "big", b"z" * 5000, stream_id="s1", held_prefix=300)
    assert reader.list_files().entries[0].byte_state is ByteState.NOT_FETCHED


def test_a_complete_chunk_dag_is_here(engine, reader):
    add_file(engine, "big", b"z" * 5000, stream_id="s1")
    e = reader.list_files().entries[0]
    assert e.byte_state is ByteState.HERE and e.chunked


def test_wrong_aad_reads_seal_mismatch(engine, reader):
    add_file(engine, "f1", b"hello")
    blob = next(iter(engine.blobs.values()))
    blob.aad = edge_aad("mallory", "2026-09-30T12:00:00.123Z", "body")
    assert reader.list_files().entries[0].byte_state is ByteState.SEAL_MISMATCH


def test_paging_resumes_without_skipping(engine, reader):
    for i in range(5):
        add_file(engine, f"f{i}", b"x", asserted_at=f"2026-09-0{i + 1}T00:00:00.000Z")
    p1 = reader.list_files(limit=2)
    p2 = reader.list_files(limit=2, after=p1.resume)
    p3 = reader.list_files(limit=2, after=p2.resume)
    ids = [e.attestation_id for p in (p1, p2, p3) for e in p.entries]
    assert ids == ["f4", "f3", "f2", "f1", "f0"]
    assert p3.resume is None


def test_a_forged_cursor_is_refused(reader):
    assert reader.list_files(after="not-a-cursor").refusal.reason_id is DriveRefusalReason.BAD_CURSOR


# ── rooms and membership ────────────────────────────────────────────────────


def test_family_listing_requires_room_and_membership(engine, reader):
    add_file(engine, "ff", b"fam", cohort="family", room=FAMILY)
    assert reader.list_files("family").refusal.reason_id is DriveRefusalReason.ROOM_ID_REQUIRED
    assert reader.list_files("family", "fam-not-mine").refusal.reason_id is DriveRefusalReason.NOT_A_MEMBER
    page = reader.list_files("family", FAMILY)
    assert [e.attestation_id for e in page.entries] == ["ff"]
    assert page.entries[0].copies_observable is False


def test_community_listing_filters_by_room(engine, reader):
    add_file(engine, "c1", b"c", cohort="community", room=COMMUNITY)
    add_file(engine, "c2", b"c", cohort="community", room="comm-other")
    engine.communities[OWNER].append("comm-other")
    page = reader.list_files("community", COMMUNITY)
    assert [e.attestation_id for e in page.entries] == ["c1"]
    assert page.entries[0].copies_observable is None


def test_self_room_cannot_be_redirected_to_another_identity(reader):
    assert reader.list_files("self", "bob-fed").refusal.reason_id is DriveRefusalReason.NOT_A_MEMBER


def test_unknown_cohort_is_refused_by_name(reader):
    assert reader.list_files("everyone").refusal.reason_id is DriveRefusalReason.UNKNOWN_COHORT


def test_a_node_that_is_no_occurrence_says_so(engine, reader):
    engine.occurrence_of.clear()
    page = reader.list_files()
    assert page.refusal.reason_id is DriveRefusalReason.NOT_AN_OCCURRENCE
    assert not engine.called("list_attestations")


def test_no_engine_is_a_refusal_not_an_exception():
    r = DriveReader(engine_provider=lambda: None, viewer_provider=lambda _e: NODE)
    assert r.list_files().refusal.reason_id is DriveRefusalReason.ENGINE_UNAVAILABLE
    assert r.open_file("x").refusal.reason_id is DriveRefusalReason.ENGINE_UNAVAILABLE


def test_raw_substrate_errors_never_reach_the_caller(engine, reader):
    engine.list_error = RuntimeError("pg: password=hunter2 connection refused")
    page = reader.list_files()
    assert page.refusal.reason_id is DriveRefusalReason.STORE_UNAVAILABLE
    assert "hunter2" not in page.refusal.detail
    res = reader.open_file("f1")
    assert "hunter2" not in res.refusal.detail


# ── withdrawn ───────────────────────────────────────────────────────────────


def test_withdrawn_is_hidden_by_default_and_marked_in_history(engine, reader):
    add_file(engine, "live", b"a", asserted_at="2026-09-02T00:00:00.000Z")
    add_file(engine, "gone", b"b", asserted_at="2026-09-01T00:00:00.000Z", withdrawn=True)
    assert [e.attestation_id for e in reader.list_files().entries] == ["live"]
    hist = {e.attestation_id: e for e in reader.list_files(include_withdrawn=True).entries}
    assert hist["gone"].withdrawn is True and hist["gone"].byte_state is ByteState.WITHDRAWN
    assert hist["live"].withdrawn is False and hist["live"].byte_state is ByteState.HERE


def test_opening_a_withdrawn_file_is_the_410_state_and_reads_nothing(engine, reader):
    add_file(engine, "gone", b"b", withdrawn=True)
    res = reader.open_file("gone")
    assert res.opened is None
    assert res.refusal.byte_state is ByteState.WITHDRAWN
    assert not engine.called("read_blob_as")


def test_an_id_not_in_the_room_is_not_in_room(engine, reader):
    add_file(engine, "ff", b"fam", cohort="family", room=FAMILY)
    assert reader.open_file("ff", "self").refusal.reason_id is DriveRefusalReason.NOT_IN_ROOM


# ── open ────────────────────────────────────────────────────────────────────


def test_open_returns_plaintext_and_a_digest_computed_over_it(engine, reader):
    row = add_file(engine, "f1", b"hello world", filename="hi.txt")
    res = reader.open_file("f1")
    o = res.opened
    assert o.data == b"hello world"
    assert o.plaintext_sha256 == hashlib.sha256(b"hello world").hexdigest()
    assert o.plaintext_sha256 != row["attestation_envelope"]["content"]["content_sha256"]
    assert o.digest_matches_author is True
    assert (o.declared_filename, o.declared_media_type, o.description) == (
        "hi.txt",
        "text/plain",
        DescriptionState.OPENED,
    )
    assert o.size == o.declared_size == 11


def test_open_presents_the_rows_aad_on_encrypted_tiers_only(engine, reader):
    add_file(engine, "enc", b"a", asserted_at="2026-09-30T12:00:00.123456Z")
    add_file(engine, "pub", b"b", tier="plaintext", content_digest=None, asserted_at="2026-09-29T00:00:00.000Z")
    reader.open_file("enc")
    reader.open_file("pub")
    by_sha = {c[1]: c[3] for c in engine.called("read_blob_as")}
    enc_sha = engine.rows[0]["attestation_envelope"]["content"]["content_sha256"]
    pub_sha = engine.rows[1]["attestation_envelope"]["content"]["content_sha256"]
    assert by_sha[pub_sha] is None
    import base64

    assert base64.b64decode(by_sha[enc_sha]) == edge_aad(OWNER, "2026-09-30T12:00:00.123Z", "body")


def test_a_plaintext_tier_digest_is_ours_alone(engine, reader):
    add_file(engine, "pub", b"public bytes", tier="plaintext", content_digest=None)
    o = reader.open_file("pub").opened
    assert o.plaintext_sha256 == sha(b"public bytes")
    assert o.digest_matches_author is None


def test_bytes_disagreeing_with_the_signed_digest_are_discarded(engine, reader):
    add_file(engine, "f1", b"hello", content_digest="00" * 32)
    res = reader.open_file("f1")
    assert res.opened is None
    assert res.refusal.byte_state is ByteState.SEAL_MISMATCH


def test_size_is_checked_before_the_hash(engine, reader, monkeypatch):
    add_file(engine, "f1", b"hello", size=99)
    hashed = []
    real = hashlib.sha256
    monkeypatch.setattr(hashlib, "sha256", lambda *a: hashed.append(a) or real(*a))
    res = reader.open_file("f1")
    assert res.opened is None and res.refusal.byte_state is ByteState.SEAL_MISMATCH
    assert not hashed, "a length mismatch must refuse before hashing"


def test_a_file_above_the_cap_is_refused_before_any_byte_is_read(engine, reader):
    add_file(engine, "huge", b"tiny-standin", size=WHOLE_READ_CAP_BYTES + 1, stream_id="s9")
    next(iter(engine.blobs.values())).virtual_size = WHOLE_READ_CAP_BYTES + 1
    res = reader.open_file("huge")
    assert res.refusal.reason_id is DriveRefusalReason.TOO_LARGE
    assert not engine.called("read_blob_as")


def test_bytes_on_another_device_are_not_fetched(engine, reader):
    add_file(engine, "f1", b"hello", blob=False)
    res = reader.open_file("f1")
    assert res.refusal.byte_state is ByteState.NOT_FETCHED
    assert "another device" in res.refusal.detail


# ── the gate ────────────────────────────────────────────────────────────────


def test_read_goes_through_the_gate_with_size_and_plaintext_digest(engine, reader, fake_gate):
    add_file(engine, "f1", b"hello", filename="a.txt")
    out = reader.read_for_purpose("f1", "model_text")
    assert out.admitted and out.text == "hello"
    (call,) = fake_gate.calls
    assert call["data"] == b"hello"
    assert call["purpose"].value == "model_text"
    assert call["declared_media_type"] == "text/plain"
    assert call["declared_size"] == 5
    assert call["expected_sha256"] == sha(b"hello")
    assert call["require_digest"] is True


def test_a_row_without_a_size_tells_the_gate_so(engine, reader, fake_gate):
    add_file(engine, "f1", b"hello", size=None)
    reader.read_for_purpose("f1", "model_text")
    assert fake_gate.calls[0]["declared_size"] is None


def test_a_gate_refusal_is_surfaced_with_its_reason(engine, reader, fake_gate):
    from tests.ciris_engine.logic.blobs._drive_fakes import GateVerdict

    fake_gate.verdict = GateVerdict(
        admitted=False,
        tier="C",
        sniffed_media_type="image/jpeg",
        reason_id="gate.format_mismatch",
        detail="jpeg != png",
    )
    add_file(engine, "f1", b"\xff\xd8\xff", media_type="image/png")
    out = reader.read_for_purpose("f1", "model_vision")
    assert not out.admitted
    assert out.text is None and out.vision_ref is None
    assert out.gate_reason_id == "gate.format_mismatch" and out.gate_detail == "jpeg != png"
    assert out.refusal.reason_id is DriveRefusalReason.GATE_REFUSED


def test_vision_returns_a_reference_never_bytes(engine, reader, fake_gate):
    from tests.ciris_engine.logic.blobs._drive_fakes import GateVerdict

    fake_gate.verdict = GateVerdict(admitted=True, tier="A", sniffed_media_type="image/png")
    add_file(engine, "img", b"\x89PNG...", media_type="image/png")
    out = reader.read_for_purpose("img", "model_vision")
    assert out.vision_ref is not None and out.vision_ref.media_type == "image/png"
    assert out.vision_ref.plaintext_sha256 == sha(b"\x89PNG...")
    assert out.text is None
    assert "PNG" not in json.dumps(out.model_dump(mode="json"))


def test_without_the_gate_nothing_is_opened(engine, reader, no_gate):
    add_file(engine, "f1", b"hello")
    out = reader.read_for_purpose("f1", "model_text")
    assert out.refusal.reason_id is DriveRefusalReason.GATE_UNAVAILABLE
    assert not engine.called("read_blob_as")


def test_unknown_purpose_is_refused_before_opening(engine, reader, fake_gate):
    add_file(engine, "f1", b"hello")
    assert reader.read_for_purpose("f1", "exfiltrate").refusal.reason_id is DriveRefusalReason.UNKNOWN_PURPOSE
    assert not engine.called("read_blob_as")


def test_document_refused_by_the_gate_is_never_parsed(engine, reader, fake_gate, monkeypatch):
    from tests.ciris_engine.logic.blobs._drive_fakes import GateVerdict

    monkeypatch.delitem(sys.modules, "ciris_engine.logic.adapters.document_parser", raising=False)
    fake_gate.verdict = GateVerdict(
        admitted=False, tier="C", sniffed_media_type="application/pdf", reason_id="gate.tier_c"
    )
    add_file(engine, "doc", b"%PDF-1.7", media_type="application/pdf")
    out = reader.read_for_purpose("doc", "document_text_extraction")
    assert not out.admitted and out.text is None
    assert "ciris_engine.logic.adapters.document_parser" not in sys.modules


def test_admitted_document_is_extracted_by_the_existing_parser(engine, reader, fake_gate, monkeypatch):
    from ciris_engine.logic.adapters import document_parser
    from tests.ciris_engine.logic.blobs._drive_fakes import GateVerdict

    seen = []
    monkeypatch.setattr(document_parser.DocumentParser, "is_available", lambda self: True)
    monkeypatch.setattr(
        document_parser.DocumentParser, "_extract_text_sync", lambda self, data, ext: seen.append(ext) or "Page 1: hi"
    )
    fake_gate.verdict = GateVerdict(admitted=True, tier="A", sniffed_media_type="application/pdf")
    add_file(engine, "doc", b"%PDF-1.7", media_type="application/pdf")
    out = reader.read_for_purpose("doc", "document_text_extraction")
    assert out.text == "Page 1: hi" and seen == [".pdf"]
