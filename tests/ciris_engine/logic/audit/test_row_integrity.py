"""An audit entry is called intact only when the chain was asked and said so."""

import json

import pytest

from ciris_engine.logic.adapters.api.routes import audit as routes
from ciris_engine.logic.audit import row_integrity
from ciris_engine.logic.audit.row_integrity import check_rows


class Chain:
    """`audit_verify_chain` as persist 62 answers it (read off a tampered copy of a real home, 2026-12-22)."""

    def __init__(self, sequences, altered=()):
        self.sequences, self.altered, self.asked = sorted(sequences), set(altered), []

    def audit_verify_chain(self, tenant, first, last):
        self.asked.append((first, last))
        walked, before = 0, None
        for seq in (s for s in self.sequences if first <= s <= last):
            walked += 1
            if before is not None and seq != before + 1:
                return self._said(walked, "break", seq, "sequence_gap")
            if seq in self.altered:
                return self._said(walked, "break", seq, "entry_hash_mismatch")
            before = seq
        return self._said(walked, "ok")

    @staticmethod
    def _said(walked, outcome, at=None, reason=None):
        said = {"outcome": outcome}
        if at:
            said.update(at_sequence=at, reason=reason, detail="d")
        return json.dumps({"entries_walked": walked, "outcome": said})


@pytest.fixture(autouse=True)
def _nothing_remembered():
    row_integrity._intact.clear()


def _check(chain, wanted, held=None):
    found = check_rows(chain, "t", {n: f"row-{n}" for n in wanted}, held or chain.sequences)
    return {n: v.intact for n, v in found.items()}


def test_an_unbroken_chain_is_intact():
    assert _check(Chain(range(1, 10)), range(1, 10)) == dict.fromkeys(range(1, 10), True)


def test_an_altered_row_is_named_and_the_others_still_judged():
    chain = Chain(range(1, 10), altered=[5])
    found = check_rows(chain, "t", {n: str(n) for n in range(1, 10)}, range(1, 10))
    assert [n for n, v in found.items() if not v.intact] == [5]
    assert "entry_hash_mismatch" in found[5].reason


@pytest.mark.parametrize("wanted", [[8], [8, 9], [6, 8, 9]])
def test_the_row_after_a_missing_one_is_not_intact(wanted):
    found = check_rows(Chain([1, 2, 3, 4, 5, 6, 8, 9]), "t", {n: str(n) for n in wanted}, [6, 8, 9])
    assert {n for n, v in found.items() if not v.intact} == {8}
    assert "sequence_gap" in found[8].reason


def test_an_altered_row_just_before_the_page_does_not_blame_the_page():
    assert _check(Chain(range(1, 10), altered=[4]), [5, 6]) == {5: True, 6: True}


def test_a_check_that_fails_is_not_checked_and_not_intact():
    class Broken:
        def audit_verify_chain(self, *_):
            raise RuntimeError("no")

    assert _check(Broken(), [1, 2], [1, 2]) == {1: None, 2: None}


def test_a_found_row_is_remembered_by_its_contents():
    chain = Chain(range(1, 4))
    _check(chain, [1, 2, 3])
    chain.asked.clear()
    assert _check(chain, [1, 2, 3]) == {1: True, 2: True, 3: True} and chain.asked == []
    chain.altered = {2}
    assert check_rows(chain, "t", {2: "changed"}, [1, 2, 3])[2].intact is False


def test_a_neighbour_deleted_later_is_noticed():
    chain = Chain(range(1, 6))
    _check(chain, range(1, 6))
    chain.sequences.remove(3)
    assert _check(chain, [1, 2, 4, 5]) == {1: True, 2: True, 4: False, 5: True}


def test_a_large_page_checks_the_newest_and_says_the_rest_is_not_checked():
    n = row_integrity.MAX_CHECKED_PER_READ + 50
    found = _check(Chain(range(1, n + 1)), range(1, n + 1))
    assert [found[1], found[50], found[51], found[n]] == [None, None, True, True]


@pytest.mark.asyncio
async def test_the_route_says_which_entries_the_chain_vouches_for(monkeypatch):
    chain = Chain([1, 2], altered=[2])
    monkeypatch.setattr("ciris_engine.logic.persistence.models.graph.get_persist_engine", lambda: chain)
    rows = [routes._persist_audit_row_to_legacy({"entry_id": f"e{n}", "sequence_number": n}) for n in (1, 2)]
    found = await routes._check_integrity(rows, ["e1", "e2", "graph-only"])
    assert {k: v.intact for k, v in found.items()} == {"e1": True, "e2": False}


def test_nothing_is_claimed_by_default():
    assert routes.AuditEntryResponse.model_fields["integrity_valid"].default is None
    said = routes._build_verification_info(None)
    assert (said.signature_valid, said.hash_chain_valid, said.verified_at) == (None, None, None)


def test_both_answers_say_that_this_agent_checks():
    said = routes.AuditEntriesResponse(entries=[], total=0).model_dump(mode="json")
    assert said["integrity_checked"] is True
    assert routes.AuditEntryDetailResponse.model_fields["integrity_checked"].default is True


@pytest.mark.asyncio
async def test_verify_answers_for_the_entry_asked_about(monkeypatch):
    from ciris_engine.logic.adapters.api.routes import audit
    from ciris_engine.logic.audit.row_integrity import RowVerdict

    verdicts = {"good": RowVerdict(intact=True), "bad": RowVerdict(intact=False, reason="hash")}

    async def rows(*_args, **_kwargs):
        return []

    async def check(_rows, entry_ids):
        return {i: verdicts[i] for i in entry_ids if i in verdicts}

    monkeypatch.setattr(audit, "_query_sqlite_audit", rows)
    monkeypatch.setattr(audit, "_check_integrity", check)
    for entry_id, expected in (("good", True), ("bad", False), ("unknown", None)):
        found = (await audit.verify_audit_entry(None, None, entry_id)).data
        assert (found.signature_valid, found.hash_chain_valid, found.previous_hash_match) == (expected,) * 3
        assert (found.verified_at is None) == (expected is None)
