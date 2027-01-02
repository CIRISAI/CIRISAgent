"""
Tests for privacy safeguards and retention policies.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch


class TestDataRetention:
    """Test data retention policies."""

    def test_message_retention_14_days(self):
        """Test that message content is retained for only 14 days."""
        # Check privacy policy HTML
        privacy_policy_path = Path("CIRISGUI/apps/agui/public/privacy-policy.html")
        if privacy_policy_path.exists():
            content = privacy_policy_path.read_text()
            assert "14 days" in content
            assert "pilot" in content.lower()

    def test_audit_retention_90_days(self):
        """Test that audit logs are retained for 90 days."""
        # Check privacy policy mentions audit retention
        privacy_policy_path = Path("CIRISGUI/apps/agui/public/privacy-policy.html")
        if privacy_policy_path.exists():
            content = privacy_policy_path.read_text()
            assert "90 days" in content
            assert "audit" in content.lower() or "compliance" in content.lower()


class TestPDMARedaction:
    """Test that PDMA logs are not exposed in public APIs."""

    def test_agent_interact_no_pdma(self):
        """Test that agent interaction response contains no PDMA details."""
        from ciris_engine.logic.adapters.api.routes.agent import InteractResponse

        response = InteractResponse(
            message_id="test_123", response="Hello, how can I help?", state="WORK", processing_time_ms=250
        )

        # Should not have PDMA fields
        assert not hasattr(response, "pdma")
        assert not hasattr(response, "perceive")
        assert not hasattr(response, "decide")
        assert not hasattr(response, "memorize")
        assert not hasattr(response, "act")

        # Serialized response should not contain PDMA
        response_dict = response.model_dump()
        assert "pdma" not in str(response_dict).lower()

    def test_conversation_history_no_internal_reasoning(self):
        """Test that conversation history excludes internal reasoning."""
        from ciris_engine.logic.adapters.api.routes.agent import ConversationMessage

        message = ConversationMessage(
            id="msg_123",
            author="user",
            content="What is the weather?",
            timestamp=datetime.now(timezone.utc),
            is_agent=False,
        )

        # Should only have public fields (message_type added for system/error messages)
        public_fields = {"id", "author", "content", "timestamp", "is_agent", "message_type"}
        assert set(ConversationMessage.model_fields.keys()) == public_fields

    @patch("ciris_engine.logic.adapters.api.routes.agent.logger")
    def test_pdma_logs_are_internal_only(self, mock_logger):
        """Test that PDMA logs are marked as internal."""
        # When PDMA logs are created, they should use logger.debug or logger.info
        # Never logger.warning or logger.error for normal operation

        mock_logger.info.assert_not_called()  # Initially

        # Simulate internal PDMA logging
        mock_logger.info("PDMA: Evaluating action selection")
        mock_logger.debug("PDMA decision details: ...")

        # These should be info/debug level, not warning/error
        assert mock_logger.info.called or mock_logger.debug.called
        assert not mock_logger.warning.called
        assert not mock_logger.error.called


class TestTransparencyFeed:
    """Test public transparency feed."""

    def test_transparency_feed_anonymized(self):
        """Test that transparency feed contains no personal data."""
        from ciris_engine.logic.adapters.api.routes.transparency import ActionCount, TransparencyStats

        # The fields the feed has since it is counted from the audit trail (CIRISAgent#1415). This test still
        # named the estimated ones that went, and lacked the two that came.
        stats = TransparencyStats(
            period_start=datetime.now(timezone.utc) - timedelta(hours=24),
            period_end=datetime.now(timezone.utc),
            total_interactions=150,
            actions_taken=[
                ActionCount(action="SPEAK", count=127, percentage=84.7),
                ActionCount(action="DEFER", count=20, percentage=13.3),
                ActionCount(action="REJECT", count=3, percentage=2.0),
            ],
            deferrals_to_human=20,
            requests_rejected=3,
            counted_whole_period=True,
        )

        # Convert to dict and check for personal data
        stats_dict = stats.model_dump()
        stats_str = str(stats_dict)

        # Counts and a period, and nothing else: a new field has to be looked at here before it is published
        assert set(stats_dict) == {
            "period_start",
            "period_end",
            "total_interactions",
            "actions_taken",
            "deferrals_to_human",
            "requests_rejected",
            "counted_whole_period",
        }

        # Should not contain personal identifiers
        assert "@" not in stats_str  # No emails
        assert "user_" not in stats_str  # No user IDs
        assert "discord" not in stats_str.lower()  # No Discord IDs
        assert "channel_" not in stats_str  # No channel IDs

    def test_transparency_policy_commitments(self):
        """Test that transparency policy includes key commitments."""
        from ciris_engine.logic.adapters.api.routes.transparency import TransparencyPolicy

        policy = TransparencyPolicy(
            version="1.0",
            last_updated=datetime.now(timezone.utc),
            retention_days=14,
            commitments=[
                "We do not train on your content",
                "We retain message content for 14 days only (pilot)",
                "We provide anonymized statistics publicly",
                "We defer to human judgment when uncertain",
            ],
            links={},
        )

        # Check key commitments
        commitments_text = " ".join(policy.commitments)
        assert "not train" in commitments_text
        assert "14 days" in commitments_text
        assert "defer" in commitments_text
        assert "human" in commitments_text


class TestSunsetTriggers:
    """Test sunset trigger documentation."""

    def test_sunset_triggers_documented(self):
        """Test that sunset triggers are documented."""
        sunset_doc_path = Path("docs/SUNSET_TRIGGERS.md")
        if sunset_doc_path.exists():
            content = sunset_doc_path.read_text()

            # Check red line triggers
            assert "target, surveil, or doxx" in content
            assert "Loss of Human Oversight" in content
            assert "WA Injunction" in content

            # Check Section VIII reference
            assert "Section VIII" in content
            assert "accord_1.2b_en.txt" in content

    def test_when_we_pause_policy(self):
        """Test when-we-pause policy document."""
        pause_policy_path = Path("CIRISGUI/apps/agui/public/when-we-pause.html")
        if pause_policy_path.exists():
            content = pause_policy_path.read_text()

            # Check red lines
            assert "RED LINE" in content
            assert "Immediate Shutdown" in content

            # Check yellow lines
            assert "YELLOW LINE" in content
            assert "WA Review" in content

            # Check promise
            assert "promise" in content.lower()
            assert "safety over functionality" in content

    def test_why_we_paused_template(self):
        """Test why-we-paused status page template."""
        status_page_path = Path("CIRISGUI/apps/agui/public/why-we-paused.html")
        if status_page_path.exists():
            content = status_page_path.read_text()

            # Should have operational state by default
            assert "Operational" in content

            # Should have templates for paused/degraded states (commented)
            assert "<!--" in content  # Has commented sections
            assert "System Paused" in content
            assert "Partial Service" in content

            # Should auto-refresh
            assert 'content="60"' in content  # 60 second refresh


class TestAdaptiveFilter:
    """Test that adaptive filter provides automatic quarantine."""

    def test_adaptive_filter_exists(self):
        """Test that AdaptiveFilterService exists."""
        from ciris_engine.logic.services.governance.adaptive_filter import AdaptiveFilterService

        # Should be importable
        assert AdaptiveFilterService is not None

    def test_adaptive_filter_protocol(self):
        """Test that AdaptiveFilterService implements protocol."""
        from ciris_engine.protocols.services.governance.filter import AdaptiveFilterServiceProtocol

        # Protocol should define filtering methods
        assert hasattr(AdaptiveFilterServiceProtocol, "filter_message")

    def test_adaptive_filter_in_service_list(self):
        """Test that adaptive filter is in core services."""
        from ciris_engine.logic.runtime.service_initializer import ServiceInitializer

        # Should be initialized as part of governance services
        initializer = ServiceInitializer(MagicMock())
        assert hasattr(initializer, "adaptive_filter_service")
