"""
Tests for transparency feed endpoint.
"""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import create_autospec

import pytest
from fastapi import status
from fastapi.testclient import TestClient

from ciris_engine.logic.adapters.api.app import create_app
from ciris_engine.logic.adapters.api.routes import transparency
from ciris_engine.logic.services.graph.audit_service.service import GraphAuditService
from ciris_engine.schemas.services.graph.audit import AuditQuery
from ciris_engine.schemas.services.nodes import AuditEntry, AuditEntryContext


def _entry(action: str, outcome: str = "success") -> AuditEntry:
    """An entry as the audit service returns it. The actor is there to show that nothing of it reaches the feed."""
    return AuditEntry(
        id=f"audit_{action}",
        action=action,
        actor="discord_user_1234@example.com",
        context=AuditEntryContext(
            user_id="user_1234", correlation_id="channel_99", additional_data={"outcome": outcome}
        ),
        scope="local",
        attributes={},
    )


#: Four actions of the assistant (two names the trail files them under); the rest is none.
_TRAIL = [
    _entry("speak"),
    _entry("handler_action_speak"),
    _entry("defer"),
    _entry("reject"),
    _entry("agent_configured"),
    _entry("system_shutdown_request"),
    # What was not carried out is in the trail under the action's name, and is no action taken.
    _entry("tool", outcome="refused:no_envelope"),
    _entry("speak", outcome="error:TimeoutError"),
    # The handler's own second entry of an action (CIRISAgent#1553) is filed as an event under this name.
    _entry("AuditEventType.HANDLER_ACTION_SPEAK"),
]


def _client(entries):
    """A client whose audit service has the real service's methods and signatures: a call the real one would refuse
    (CIRISAgent#1415: `event_types=`) fails here too."""
    transparency._kept.clear()
    app = create_app()
    audit = create_autospec(GraphAuditService, instance=True)
    audit.query_audit_trail.return_value = entries
    app.state.audit_service = audit
    return TestClient(app), audit


@pytest.fixture
def client():
    return _client(list(_TRAIL))[0]


class TestTransparencyEndpoint:
    """Test transparency endpoint functionality."""

    def test_the_feed_counts_what_the_trail_holds(self):
        client, audit = _client(list(_TRAIL))
        response = client.get("/v1/transparency/feed")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["total_interactions"] == 4
        assert {a["action"]: a["count"] for a in data["actions_taken"]} == {"SPEAK": 2, "DEFER": 1, "REJECT": 1}
        assert data["deferrals_to_human"] == 1
        assert data["requests_rejected"] == 1
        assert data["counted_whole_period"] is True
        assert abs(sum(a["percentage"] for a in data["actions_taken"]) - 100) < 0.01

        (query,), _ = audit.query_audit_trail.call_args
        assert isinstance(query, AuditQuery)
        assert query.end_time - query.start_time == timedelta(hours=24)

    def test_the_feed_reports_nothing_the_trail_does_not_record(self, client):
        """Uptime, answer times and the reason of a deferral were invented defaults; they are gone."""
        data = client.get("/v1/transparency/feed").json()
        assert set(data) == {
            "period_start",
            "period_end",
            "total_interactions",
            "actions_taken",
            "deferrals_to_human",
            "requests_rejected",
            "counted_whole_period",
        }

    def test_an_empty_trail_is_zero_and_not_an_error(self):
        client, _ = _client([])
        data = client.get("/v1/transparency/feed").json()
        assert data["total_interactions"] == 0
        assert data["actions_taken"] == []

    def test_a_period_with_more_than_one_answer_counts_says_so(self, monkeypatch):
        monkeypatch.setattr(transparency, "_COUNTED_AT_MOST", 3)
        client, _ = _client([_entry("speak")] * 3)
        assert client.get("/v1/transparency/feed").json()["counted_whole_period"] is False

    def test_a_trail_that_cannot_be_read_is_an_error_without_its_text(self):
        client, audit = _client([])
        audit.query_audit_trail.side_effect = RuntimeError("the store at /home/somebody is closed")
        response = client.get("/v1/transparency/feed")
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert "somebody" not in response.text

    def test_repeated_calls_read_the_trail_once(self):
        client, audit = _client(list(_TRAIL))
        for _ in range(3):
            assert client.get("/v1/transparency/feed").status_code == status.HTTP_200_OK
        assert audit.query_audit_trail.call_count == 1
        client.get("/v1/transparency/feed?hours=48")
        assert audit.query_audit_trail.call_count == 2

    def test_transparency_feed_time_periods(self, client):
        for hours in [1, 24, 48, 168]:
            response = client.get(f"/v1/transparency/feed?hours={hours}")
            assert response.status_code == status.HTTP_200_OK
            data = response.json()
            start = datetime.fromisoformat(data["period_start"].replace("Z", "+00:00"))
            end = datetime.fromisoformat(data["period_end"].replace("Z", "+00:00"))
            assert abs((end - start).total_seconds() / 3600 - hours) < 1

    def test_transparency_feed_invalid_hours(self, client):
        assert client.get("/v1/transparency/feed?hours=0").status_code == status.HTTP_400_BAD_REQUEST
        assert client.get("/v1/transparency/feed?hours=200").status_code == status.HTTP_400_BAD_REQUEST

    def test_transparency_feed_no_personal_data(self, client):
        data_str = json.dumps(client.get("/v1/transparency/feed").json()).lower()
        assert "@" not in data_str
        assert "discord" not in data_str
        assert "user_" not in data_str
        assert "channel_" not in data_str

    def test_no_audit_service_is_503(self):
        client, _ = _client([])
        client.app.state.audit_service = None
        assert client.get("/v1/transparency/feed").status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    def test_transparency_policy_endpoint(self, client):
        """Test transparency policy endpoint."""
        response = client.get("/v1/transparency/policy")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()

        # Check required fields
        assert data["version"] == "1.1"
        assert data["retention_days"] is None  # it depends on what somebody has agreed to
        assert isinstance(data["commitments"], list)
        assert len(data["commitments"]) > 0

        # Check commitments content
        commitments_str = " ".join(data["commitments"]).lower()
        assert "not train" in commitments_str
        assert "14 days after their last message" in commitments_str
        assert "defer" in commitments_str

        # Check links
        assert "links" in data
        assert data["links"]["privacy"] == "/privacy-policy.html"
        assert data["links"]["terms"] == "/terms-of-service.html"
        assert data["links"]["when_we_pause"] == "/when-we-pause.html"
        assert data["links"]["dsar"] == "/v1/dsar"

    def test_transparency_system_status(self, client):
        """Test system status endpoint."""
        response = client.get("/v1/transparency/status")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()

        # Check required fields
        assert "status" in data
        assert "message" in data
        assert "pause_active" in data
        assert "updated_at" in data

        # Default should be operational
        assert data["status"] == "operational"
        assert data["pause_active"] is False
