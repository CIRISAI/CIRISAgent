"""
Partnership API surface after CIRISAgent#1251.

Partnership is a data-management record (CC 4.4.3.4.3): there is no agent-side
approval queue, so nothing decides here; three reads of the old queue answer
that it is empty. What is left is the description of the PARTNERED stream. Choosing it goes
through POST /v1/consent/grant; a non-steward's choice is deferred to the
steward through WBD and answered through POST /v1/wa/deferrals/{id}/resolve.
"""

import pytest
from fastapi import status
from fastapi.testclient import TestClient

from ciris_engine.logic.adapters.api.app import create_app
from ciris_engine.logic.adapters.api.auth import get_current_user
from ciris_engine.logic.adapters.api.models import TokenData


@pytest.fixture
def app(monkeypatch):
    # Unmatched /v1 paths are forwarded to the folded node on 127.0.0.1:4243.
    # A developer's own ciris_server may hold that port: point the proxy at a
    # port nothing listens on so these requests never leave the test.
    import socket

    from ciris_engine.logic.adapters.api.routes import node_proxy

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
    monkeypatch.setattr(node_proxy, "NODE_FOLD_PORT", dead_port)

    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: TokenData(
        username="admin", email="admin@test.com", role="SYSTEM_ADMIN"
    )
    return app


@pytest.fixture
def client(app):
    return TestClient(app)


class TestTheApprovalQueueIsGone:
    """The agent approves nobody. What decided is not there; what only read answers that there is nothing."""

    def test_nothing_decides_here(self, client):
        response = client.post(
            "/v1/partnership/decide",
            json={"task_id": "partnership_u_1", "decision": "accept"},
            headers={"Authorization": "Bearer admin_token"},
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize("path", ["pending", "metrics", "history/discord_123456"])
    def test_an_app_before_0_8_reads_an_empty_queue(self, client, path):
        """It still asks for these on its consent page, and would show an error where they are missing."""
        response = client.get(f"/v1/partnership/{path}", headers={"Authorization": "Bearer admin_token"})
        assert response.status_code == status.HTTP_200_OK
        assert not any(value for name, value in response.json()["data"].items() if name in ("requests", "outcomes"))

    def test_the_description_is_there(self, client):
        """Or the 404 above would prove nothing."""
        response = client.get("/v1/partnership/options", headers={"Authorization": "Bearer admin_token"})
        assert response.status_code == status.HTTP_200_OK


class TestPartnershipOptions:
    def test_options_describe_the_steward_route_not_agent_approval(self, client):
        data = client.get("/v1/partnership/options", headers={"Authorization": "Bearer admin_token"}).json()["data"]
        text = data["approval_process"].lower()
        assert "steward" in text
        assert "bilateral" not in text
        assert "the agent will review" not in text
        assert "interaction" in data["required_categories"]


class TestDoctrineRemoved:
    """The superseded 'EQUAL moral agency ... No admin bypass' doctrine is gone from the code."""

    @pytest.mark.parametrize(
        "module",
        [
            "ciris_engine.logic.adapters.api.routes.partnership",
            "ciris_engine.logic.services.governance.consent.partnership",
        ],
    )
    def test_docstring(self, module):
        import importlib
        import inspect

        source = inspect.getsource(importlib.import_module(module))
        assert "EQUAL moral agency" not in source
        assert "No admin bypass" not in source
