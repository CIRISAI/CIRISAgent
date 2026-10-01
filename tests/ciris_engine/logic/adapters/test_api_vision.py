"""Unit tests for API vision helper functionality."""

import base64
from unittest.mock import patch

import pytest

from ciris_engine.logic.adapters.api.api_vision import APIVisionHelper, get_api_vision_helper
from ciris_engine.logic.blobs import BlobRefusal, ReasonId
from tests.fixtures import blob_bytes as bb

JPEG_B64 = base64.b64encode(bb.jpeg()).decode("utf-8")
PNG_B64 = base64.b64encode(bb.png()).decode("utf-8")


class TestAPIVisionHelper:
    """Tests for APIVisionHelper class."""

    @pytest.fixture
    def helper(self):
        """Create helper instance."""
        return APIVisionHelper()

    def test_init_default_size(self, helper):
        """Test default max image size."""
        assert helper.max_image_size == 20 * 1024 * 1024  # 20MB

    def test_init_custom_size(self):
        """Test custom max image size."""
        helper = APIVisionHelper(max_image_size=10 * 1024 * 1024)
        assert helper.max_image_size == 10 * 1024 * 1024

    def test_is_available(self, helper):
        """Test that vision is always available."""
        assert helper.is_available() is True

    def test_get_status(self, helper):
        """Test status dictionary."""
        status = helper.get_status()
        assert status["available"] is True
        assert status["multimodal_enabled"] is True
        assert "max_image_size_mb" in status
        assert "base64" in status["supported_formats"]
        assert "url" not in status["supported_formats"]  # URL images are refused by the blob gate


class TestBase64ToImageContent:
    """Tests for base64_to_image_content method."""

    @pytest.fixture
    def helper(self):
        """Create helper instance."""
        return APIVisionHelper()

    def test_valid_base64(self, helper):
        """Test valid base64 conversion."""
        data = JPEG_B64
        result = helper.base64_to_image_content(data, "image/jpeg", "test.jpg")

        assert result is not None
        assert result.source_type == "base64"
        assert result.media_type == "image/jpeg"
        assert result.filename == "test.jpg"
        assert result.data == data

    def test_data_url_format(self, helper):
        """Test data URL format extraction."""
        b64_data = PNG_B64
        data_url = f"data:image/png;base64,{b64_data}"

        result = helper.base64_to_image_content(data_url, "image/jpeg")  # Will be overridden

        assert result is not None
        assert result.media_type == "image/png"  # Extracted from data URL
        assert result.data == b64_data

    def test_empty_base64(self, helper):
        """Test empty base64 data."""
        result = helper.base64_to_image_content("", "image/jpeg")
        assert result is None

    def test_invalid_base64(self, helper):
        """Test invalid base64 data."""
        result = helper.base64_to_image_content("not-valid-base64!!!", "image/jpeg")
        assert result is None

    def test_too_large(self, helper):
        """Test image too large."""
        large_data = base64.b64encode(b"x" * (helper.max_image_size + 1)).decode("utf-8")
        result = helper.base64_to_image_content(large_data, "image/jpeg")
        assert result is None

    def test_fake_image_bytes_refused_by_gate(self, helper):
        """Bytes that are not the declared image are refused, and the refusal is reported."""
        refusals: list = []
        data = base64.b64encode(b"fake image data").decode("utf-8")
        assert helper.base64_to_image_content(data, "image/jpeg", "x.jpg", refusals=refusals) is None
        assert len(refusals) == 1 and refusals[0].verdict.reason_id == ReasonId.TYPE_MISMATCH.value

    def test_mislabelled_image_refused(self, helper):
        """A PNG declared as JPEG is a refusal, not a relabel."""
        assert helper.base64_to_image_content(PNG_B64, "image/jpeg") is None

    def test_default_filename(self, helper):
        """Test default filename."""
        data = JPEG_B64
        result = helper.base64_to_image_content(data, "image/jpeg")

        assert result is not None
        assert result.filename == "api_image"


class TestProcessImagePayload:
    """Tests for process_image_payload method."""

    @pytest.fixture
    def helper(self):
        """Create helper instance."""
        return APIVisionHelper()

    @pytest.mark.parametrize("url", ["https://example.com/image.jpg", "http://example.com/image.jpg"])
    def test_url_image_refused(self, helper, url):
        """A URL image is refused: the provider would fetch bytes the gate never saw."""
        refusals: list = []
        assert helper.process_image_payload(url, "image/jpeg", "remote.jpg", refusals=refusals) is None
        assert len(refusals) == 1 and isinstance(refusals[0], BlobRefusal)
        assert refusals[0].verdict.reason_id == ReasonId.UNVERIFIABLE.value
        assert "remote.jpg" in refusals[0].notice()

    def test_detects_base64(self, helper):
        """Test base64 detection."""
        data = JPEG_B64
        result = helper.process_image_payload(data, "image/jpeg")

        assert result is not None
        assert result.source_type == "base64"


class TestProcessImageList:
    """Tests for process_image_list method."""

    @pytest.fixture
    def helper(self):
        """Create helper instance."""
        return APIVisionHelper()

    def test_empty_list(self, helper):
        """Test processing empty list."""
        result = helper.process_image_list([])
        assert result == []

    def test_valid_images(self, helper):
        """Test processing valid image list."""
        images = [
            {"data": JPEG_B64, "media_type": "image/jpeg", "filename": "img1.jpg"},
            {"data": PNG_B64, "media_type": "image/png"},
            {"data": "https://example.com/img2.png", "media_type": "image/png"},  # refused: URL
        ]

        result = helper.process_image_list(images)

        assert len(result) == 2
        assert result[0].filename == "img1.jpg"
        assert result[1].media_type == "image/png"

    def test_invalid_entry_not_dict(self, helper):
        """Test handling non-dict entry."""
        images = [
            "not a dict",
            {"data": JPEG_B64, "media_type": "image/jpeg"},
        ]

        result = helper.process_image_list(images)

        assert len(result) == 1  # Only valid entry

    def test_missing_data_field(self, helper):
        """Test handling entry without data field."""
        images = [
            {"no_data_here": "value"},
            {"data": JPEG_B64, "media_type": "image/jpeg"},
        ]

        result = helper.process_image_list(images)

        assert len(result) == 1

    def test_default_media_type(self, helper):
        """Test default media type for images."""
        images = [{"data": JPEG_B64}]  # No media_type specified

        result = helper.process_image_list(images)

        assert len(result) == 1
        assert result[0].media_type == "image/jpeg"  # Default

    def test_mixed_valid_invalid(self, helper):
        """Test list with mixed valid and invalid entries."""
        images = [
            {"data": JPEG_B64, "media_type": "image/jpeg"},
            123,  # Invalid
            {"missing_data": True},  # Invalid
            {"data": PNG_B64, "media_type": "image/png"},
            None,  # Invalid
        ]

        result = helper.process_image_list(images)

        assert len(result) == 2  # Only 2 valid entries


class TestGetAPIVisionHelper:
    """Tests for get_api_vision_helper singleton function."""

    def test_returns_singleton(self):
        """Test that function returns singleton instance."""
        import ciris_engine.logic.adapters.api.api_vision as module

        module._api_vision_helper = None

        helper1 = get_api_vision_helper()
        helper2 = get_api_vision_helper()

        assert helper1 is helper2

    def test_returns_api_vision_helper(self):
        """Test that function returns APIVisionHelper instance."""
        import ciris_engine.logic.adapters.api.api_vision as module

        module._api_vision_helper = None

        helper = get_api_vision_helper()
        assert isinstance(helper, APIVisionHelper)
