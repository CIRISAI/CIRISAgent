"""
Tests for DSARAutomationService helper methods.

Focuses on testing the newly extracted helper methods for SonarCloud fixes.
"""

from ciris_engine.logic.services.governance.consent.dsar_automation import DSARAutomationService


class TestDSARAutomationHelpers:
    """Test DSAR automation helper methods."""

    def test_get_data_categories_partnered(self, dsar_automation_service, sample_permanent_consent):
        """Test _get_data_categories returns correct categories for PARTNERED stream."""
        # Setup: modify to partnered stream
        sample_permanent_consent.stream = "partnered"

        # Execute
        categories = dsar_automation_service._get_data_categories(sample_permanent_consent)

        # Assert
        assert "user_identifier" in categories
        assert "consent_status" in categories
        assert "behavioral_patterns" in categories
        assert "preferences" in categories
        assert "contribution_data" in categories

    def test_get_data_categories_temporary(self, dsar_automation_service, sample_temporary_consent):
        """Test _get_data_categories returns correct categories for TEMPORARY stream."""
        # Setup
        sample_temporary_consent.stream = "temporary"

        # Execute
        categories = dsar_automation_service._get_data_categories(sample_temporary_consent)

        # Assert
        assert "user_identifier" in categories
        assert "consent_status" in categories
        assert "session_data" in categories
        assert "basic_interactions" in categories

    def test_get_retention_periods_temporary(self, dsar_automation_service, sample_temporary_consent):
        """Test _get_retention_periods returns correct periods for TEMPORARY stream."""
        # Setup
        sample_temporary_consent.stream = "temporary"

        # Execute
        periods = dsar_automation_service._get_retention_periods(sample_temporary_consent)

        # Assert
        assert "14 days" in periods["consent_status"]
        assert "14 days" in periods["interaction_data"]
        assert "indefinite" in periods["audit_trail"]

    def test_get_retention_periods_partnered(self, dsar_automation_service, sample_permanent_consent):
        """Test _get_retention_periods returns correct periods for PARTNERED stream."""
        # Setup
        sample_permanent_consent.stream = "partnered"

        # Execute
        periods = dsar_automation_service._get_retention_periods(sample_permanent_consent)

        # Assert
        assert "indefinite" in periods["consent_status"]
        assert "indefinite" in periods["behavioral_patterns"]

    def test_get_processing_purposes_partnered(self, dsar_automation_service, sample_permanent_consent):
        """Test _get_processing_purposes returns correct purposes for PARTNERED stream."""
        # Setup
        sample_permanent_consent.stream = "partnered"

        # Execute
        purposes = dsar_automation_service._get_processing_purposes(sample_permanent_consent)

        # Assert
        assert "consent_management" in purposes
        assert "personalization" in purposes
        assert "service_improvement" in purposes
        assert "relationship_development" in purposes

    def test_get_processing_purposes_temporary(self, dsar_automation_service, sample_temporary_consent):
        """Test _get_processing_purposes returns correct purposes for TEMPORARY stream."""
        # Setup
        sample_temporary_consent.stream = "temporary"

        # Execute
        purposes = dsar_automation_service._get_processing_purposes(sample_temporary_consent)

        # Assert
        assert "consent_management" in purposes
        assert "service_delivery" in purposes
        assert "session_continuity" in purposes
