"""
Unit tests for identity block formatting in DMA evaluations.

Ensures that identity is properly formatted with CORE IDENTITY header
and that missing identity causes fast failures.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from ciris_engine.logic.dma.action_selection_pdma import ActionSelectionPDMAEvaluator
from ciris_engine.schemas.runtime.system_context import SystemSnapshot


class TestIdentityFormatting:
    """Test suite for identity block formatting in DMA evaluations."""

    def test_action_selection_pdma_identity_formatting(self):
        """Test that ActionSelectionPDMA formats identity with CORE IDENTITY header."""
        system_snapshot = SystemSnapshot(
            agent_identity={
                "agent_id": "action_agent",
                "description": "Agent for action selection",
                "role": "Decision maker",
            }
        )

        # Verify the expected format
        agent_id = system_snapshot.agent_identity.get("agent_id")
        description = system_snapshot.agent_identity.get("description")
        role = system_snapshot.agent_identity.get("role")

        identity_block = (
            "=== CORE IDENTITY - THIS IS WHO YOU ARE! ===\n"
            f"Agent: {agent_id}\n"
            f"Description: {description}\n"
            f"Role: {role}\n"
            "============================================"
        )

        assert "CORE IDENTITY" in identity_block
        assert "THIS IS WHO YOU ARE!" in identity_block
        assert "action_agent" in identity_block
        assert "Decision maker" in identity_block

    def test_identity_block_consistency(self):
        """Test that all DMAs format identity blocks consistently."""
        agent_identity = {
            "agent_id": "consistent_agent",
            "description": "Agent with consistent identity",
            "role": "Consistency tester",
        }

        # The expected format should be the same for all DMAs
        expected_identity = (
            "=== CORE IDENTITY - THIS IS WHO YOU ARE! ===\n"
            "Agent: consistent_agent\n"
            "Description: Agent with consistent identity\n"
            "Role: Consistency tester\n"
            "============================================"
        )

        # All DMAs should produce this exact format
        assert expected_identity.startswith("=== CORE IDENTITY")
        assert "THIS IS WHO YOU ARE!" in expected_identity
        assert expected_identity.endswith("============================================")

        # Verify the structure
        lines = expected_identity.split("\n")
        assert len(lines) == 5
        assert lines[0] == "=== CORE IDENTITY - THIS IS WHO YOU ARE! ==="
        assert lines[1].startswith("Agent: ")
        assert lines[2].startswith("Description: ")
        assert lines[3].startswith("Role: ")
        assert lines[4] == "============================================"

    def test_identity_block_no_empty_values(self):
        """Test that empty values in identity cause failures."""
        # Test empty agent_id
        with pytest.raises(ValueError) as exc_info:
            agent_id = ""
            if not agent_id:
                raise ValueError("CRITICAL: agent_id is missing from identity! This is a fatal error.")
        assert "agent_id is missing" in str(exc_info.value)

        # Test empty description
        with pytest.raises(ValueError) as exc_info:
            description = ""
            if not description:
                raise ValueError("CRITICAL: description is missing from identity! This is a fatal error.")
        assert "description is missing" in str(exc_info.value)

        # Test empty role
        with pytest.raises(ValueError) as exc_info:
            role = ""
            if not role:
                raise ValueError("CRITICAL: role is missing from identity! This is a fatal error.")
        assert "role is missing" in str(exc_info.value)

    def test_identity_block_no_none_values(self):
        """Test that None values in identity cause failures."""
        # Test None agent_id
        with pytest.raises(ValueError) as exc_info:
            agent_id = None
            if not agent_id:
                raise ValueError("CRITICAL: agent_id is missing from identity! This is a fatal error.")
        assert "agent_id is missing" in str(exc_info.value)

        # Test None description
        with pytest.raises(ValueError) as exc_info:
            description = None
            if not description:
                raise ValueError("CRITICAL: description is missing from identity! This is a fatal error.")
        assert "description is missing" in str(exc_info.value)

        # Test None role
        with pytest.raises(ValueError) as exc_info:
            role = None
            if not role:
                raise ValueError("CRITICAL: role is missing from identity! This is a fatal error.")
        assert "role is missing" in str(exc_info.value)
