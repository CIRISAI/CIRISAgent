"""The audit list is one list. Its answer says so, so that no page shows it as if it were narrowed to a circle (#1205)."""

import inspect

from ciris_engine.logic.adapters.api.routes import audit
from ciris_engine.schemas.api.audit import AuditEntriesResponse

#: Names under which a filter by circle could arrive.
CIRCLE_WORDS = ("cohort", "circle", "audience", "scope")


def test_the_answer_says_that_no_circle_was_applied() -> None:
    answer = AuditEntriesResponse(entries=[], total=0)
    assert answer.cohort_scoped is False
    assert answer.model_dump(mode="json")["cohort_scoped"] is False, "it is on the wire, not only in the model"


def test_the_route_takes_no_filter_by_circle() -> None:
    """What the answer says stays true only as long as this holds. Whoever adds the filter sets the field from it."""
    asked = inspect.signature(audit.query_audit_entries).parameters
    assert not [name for name in asked if any(word in name.lower() for word in CIRCLE_WORDS)]


def test_the_route_does_not_set_the_field_itself() -> None:
    """The route builds the answer without it, so the model's own `False` is what goes out."""
    source = inspect.getsource(audit.query_audit_entries)
    assert "AuditEntriesResponse(" in source and "cohort_scoped" not in source
