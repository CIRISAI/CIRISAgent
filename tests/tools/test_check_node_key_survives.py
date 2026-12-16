"""The key check must fail on a changed key: a comparison that cannot say no proves nothing."""

from tools.release.check_node_key_survives import compare

FIRST = {"node_key_id": "n1", "key_id": "n1", "key_material_key_id": "a1"}


def test_the_same_keys_pass() -> None:
    assert compare(FIRST, dict(FIRST)) == []


def test_a_changed_or_missing_key_fails() -> None:
    assert compare(FIRST, {**FIRST, "node_key_id": "n2"}) == ["node_key_id changed: n1 -> n2"]
    assert compare(FIRST, {**FIRST, "key_material_key_id": "a2"}) == ["key_material_key_id changed: a1 -> a2"]
    assert len(compare(FIRST, {})) == 3


def test_nothing_to_compare_is_a_failure() -> None:
    assert compare({}, {}) != []
