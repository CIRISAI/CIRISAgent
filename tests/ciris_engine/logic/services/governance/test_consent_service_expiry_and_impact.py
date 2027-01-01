"""
ConsentService: whether a consent has expired, and the impact report.

What happens to somebody whose consent has ended is tested in consent/test_forgetting.py, on a real store.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from ciris_engine.logic.buses.memory_bus import MemoryBus
from ciris_engine.logic.services.governance.consent import ConsentNotFoundError, ConsentService
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.consent.core import ConsentCategory, ConsentStatus, ConsentStream


class TestConsentServiceExpiryAndImpact:
    """Whether a consent has expired, and what somebody contributed."""

    @pytest.fixture
    def mock_time_service(self):
        """Create a mock time service."""
        mock = Mock(spec=TimeServiceProtocol)
        mock.now.return_value = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        return mock

    @pytest.fixture
    def mock_memory_bus(self):
        """Create a mock memory bus with real TSDB node data."""
        mock = AsyncMock(spec=MemoryBus)
        # Pre-configure the search method to avoid AttributeError
        mock.search = AsyncMock()
        return mock

    @pytest.fixture
    def consent_service(self, mock_time_service, mock_memory_bus):
        """Create consent service with mocked dependencies."""
        service = ConsentService(time_service=mock_time_service, memory_bus=mock_memory_bus, db_path=None)
        # Initialize some test cache data
        service._consent_cache = {}
        return service

    @pytest.mark.asyncio
    async def test_check_expiry_expired_temporary(self, consent_service, mock_time_service):
        """Test check_expiry returns True for expired temporary consent."""
        # Create an expired temporary consent
        now = mock_time_service.now()
        expired_consent = ConsentStatus(
            user_id="test_user",
            stream=ConsentStream.TEMPORARY,
            categories=[ConsentCategory.RESEARCH],
            granted_at=now - timedelta(days=15),
            expires_at=now - timedelta(days=1),  # Expired
            last_modified=now - timedelta(days=1),
            attribution_count=1,
            impact_score=0.5,
        )

        # Mock get_consent to return expired consent
        consent_service.get_consent = AsyncMock(return_value=expired_consent)

        result = await consent_service.check_expiry("test_user")

        assert result is True
        consent_service.get_consent.assert_called_once_with("test_user", extend_expiry=False)

    @pytest.mark.asyncio
    async def test_check_expiry_valid_temporary(self, consent_service, mock_time_service):
        """Test check_expiry returns False for valid temporary consent."""
        # Create a valid temporary consent
        now = mock_time_service.now()
        valid_consent = ConsentStatus(
            user_id="test_user",
            stream=ConsentStream.TEMPORARY,
            categories=[ConsentCategory.RESEARCH],
            granted_at=now - timedelta(days=1),
            expires_at=now + timedelta(days=13),  # Still valid
            last_modified=now - timedelta(days=1),
            attribution_count=1,
            impact_score=0.5,
        )

        # Mock get_consent to return valid consent
        consent_service.get_consent = AsyncMock(return_value=valid_consent)

        result = await consent_service.check_expiry("test_user")

        assert result is False

    @pytest.mark.asyncio
    async def test_check_expiry_partnered_consent(self, consent_service, mock_time_service):
        """Test check_expiry returns False for partnered consent (never expires)."""
        # Create a partnered consent
        now = mock_time_service.now()
        partnered_consent = ConsentStatus(
            user_id="test_user",
            stream=ConsentStream.PARTNERED,
            categories=[ConsentCategory.RESEARCH, ConsentCategory.IMPROVEMENT],
            granted_at=now - timedelta(days=30),
            expires_at=None,  # Partnered consents don't expire
            last_modified=now - timedelta(days=1),
            attribution_count=5,
            impact_score=2.5,
        )

        # Mock get_consent to return partnered consent
        consent_service.get_consent = AsyncMock(return_value=partnered_consent)

        result = await consent_service.check_expiry("test_user")

        assert result is False

    @pytest.mark.asyncio
    async def test_check_expiry_no_consent_found(self, consent_service):
        """Test check_expiry propagates ConsentNotFoundError - FAIL FAST, FAIL LOUD."""

        # Mock get_consent to raise ConsentNotFoundError
        consent_service.get_consent = AsyncMock(side_effect=ConsentNotFoundError("No consent found"))

        # Should propagate the exception - no fake defaults!
        with pytest.raises(ConsentNotFoundError):
            await consent_service.check_expiry("nonexistent_user")
