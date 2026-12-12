"""The staged QA's required trace fields ship at the level the QA requires them (egress_schema.py is the truth).

The Generic Trace Field Validation failed on head bacc4bdf7 because it still required the four retired consciences'
members (entropy_*, coherence_*, ...) after trace format 3.3.0 replaced them. This pins every field each required
list names to a field the egress schema ships at or below that level, so a schema change fails here, not in a
staged QA run.
"""

from typing import Any, Dict, List, Optional, Tuple

import pytest

from ciris_adapters.ciris_accord_metrics.egress_schema import EVENT_SCHEMAS, TraceLevel
from tools.qa_runner.modules.accord_metrics_tests import AccordMetricsTests

_RANK = {TraceLevel.GENERIC: 0, TraceLevel.DETAILED: 1, TraceLevel.FULL_TRACES: 2}
_LISTS = {
    TraceLevel.GENERIC: AccordMetricsTests.GENERIC_REQUIRED_FIELDS,
    TraceLevel.DETAILED: AccordMetricsTests.DETAILED_REQUIRED_FIELDS,
    TraceLevel.FULL_TRACES: AccordMetricsTests.FULL_REQUIRED_FIELDS,
}


def _required(level: TraceLevel) -> List[Tuple[str, Optional[str], str]]:
    out: List[Tuple[str, Optional[str], str]] = []
    for event_type, required in _LISTS[level].items():
        if isinstance(required, dict):
            out += [(event_type, sub, field) for sub, fields in required.items() for field in fields]
        else:
            out += [(event_type, None, field) for field in required]
    return out


def _min_level(event_type: str, sub: Optional[str], field: str) -> Optional[TraceLevel]:
    schema: Dict[str, Any] = EVENT_SCHEMAS.get(event_type, {})
    if sub is not None:
        parent = schema.get(sub)
        schema = (parent.children or {}) if parent is not None else {}
    spec = schema.get(field)
    return spec.min_level if spec is not None else None


@pytest.mark.parametrize("level", list(_LISTS))
def test_every_required_field_ships_at_its_level(level: TraceLevel) -> None:
    wrong = []
    for event_type, sub, field in _required(level):
        shipped = _min_level(event_type, sub, field)
        if shipped is None or _RANK[shipped] > _RANK[level]:
            wrong.append((event_type, sub, field, shipped.value if shipped else "not in the egress schema"))
    assert not wrong, f"{level.value}: required fields that do not ship at this level: {wrong}"


def test_the_check_catches_a_retired_member() -> None:
    """Negative control: a retired conscience member is not in the egress schema."""
    assert _min_level("CONSCIENCE_RESULT", None, "entropy_passed") is None
    assert _min_level("CONSCIENCE_RESULT", None, "conscience_override_reason") == TraceLevel.FULL_TRACES


def test_the_shard_members_are_the_exempt_set() -> None:
    """An exempt action (no shard answered) skips exactly the shard members the generic list requires."""
    generic = {f"CONSCIENCE_RESULT.{f}" for f in AccordMetricsTests.GENERIC_REQUIRED_FIELDS["CONSCIENCE_RESULT"]}
    assert AccordMetricsTests.ETHICAL_FACULTY_FIELDS <= generic
    assert generic - AccordMetricsTests.ETHICAL_FACULTY_FIELDS == {
        "CONSCIENCE_RESULT.conscience_passed",
        "CONSCIENCE_RESULT.action_was_overridden",
    }
