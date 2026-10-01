"""Integration tests for DocumentParser to improve coverage."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ciris_engine.logic.adapters.document_parser import DocumentParser
from tests.fixtures import blob_bytes as bb

DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class MockAttachment:
    """Mock attachment for integration testing."""

    def __init__(self, filename: str, size: int, content_type: str, url: str = "https://example.com/file"):
        self.filename = filename
        self.size = size
        self.content_type = content_type
        self.url = url


class TestDocumentParserIntegration:
    """Integration tests exercising main processing paths."""

    def setup_method(self):
        """Set up test fixtures."""
        self.parser = DocumentParser()

    @pytest.mark.asyncio
    async def test_complete_pdf_processing_pipeline(self):
        """Test complete PDF processing from attachment to text (real bytes, real pypdf, through the gate)."""
        data = bb.pdf("PDF content from page")
        attachment = MockAttachment("test.pdf", len(data), "application/pdf")

        with patch.object(self.parser, "_download_file", return_value=data) as mock_download:
            result = await self.parser.process_attachments([attachment])

        assert result is not None
        assert "Document 'test.pdf':" in result
        assert "PDF content from page" in result
        mock_download.assert_called_once()

    @pytest.mark.asyncio
    async def test_complete_docx_processing_pipeline(self):
        """Test complete DOCX processing from attachment to text (real bytes, real docx2txt, through the gate)."""
        data = bb.docx("DOCX content from document")
        attachment = MockAttachment("test.docx", len(data), DOCX_TYPE)

        with patch.object(self.parser, "_download_file", return_value=data) as mock_download:
            result = await self.parser.process_attachments([attachment])

        assert result is not None
        assert "Document 'test.docx':" in result
        assert "DOCX content from document" in result
        mock_download.assert_called_once()

    @pytest.mark.asyncio
    async def test_mixed_document_processing(self):
        """Test processing multiple document types together."""
        pdf_data = bb.pdf("PDF text content")
        docx_data = bb.docx("DOCX text content")
        attachments = [
            MockAttachment("doc1.pdf", len(pdf_data), "application/pdf"),
            MockAttachment("doc2.docx", len(docx_data), DOCX_TYPE),
            MockAttachment("image.jpg", 40000, "image/jpeg"),  # Should be ignored
        ]
        by_url = {"https://example.com/doc1.pdf": pdf_data, "https://example.com/doc2.docx": docx_data}
        attachments[0].url = "https://example.com/doc1.pdf"
        attachments[1].url = "https://example.com/doc2.docx"

        async def download(url):
            return by_url[url]

        with patch.object(self.parser, "_download_file", side_effect=download) as mock_download:
            result = await self.parser.process_attachments(attachments)

        assert result is not None
        assert "Document 'doc1.pdf':" in result
        assert "Document 'doc2.docx':" in result
        assert "PDF text content" in result
        assert "DOCX text content" in result
        # Should process 2 documents (PDF + DOCX), ignore image
        assert mock_download.call_count == 2

    @pytest.mark.asyncio
    async def test_fake_pdf_refused_with_notice(self):
        """Bytes named and typed as a PDF that are really a ZIP never reach pypdf, and the refusal is said."""
        data = bb.plain_zip()
        attachment = MockAttachment("invoice.pdf", len(data), "application/pdf")
        with (
            patch.object(self.parser, "_download_file", return_value=data),
            patch.object(self.parser, "_extract_pdf_text") as pdf_parse,
        ):
            result = await self.parser.process_attachments([attachment])
        pdf_parse.assert_not_called()
        assert result is not None and "invoice.pdf" in result and "blob.type_mismatch" in result

    @pytest.mark.asyncio
    async def test_size_mismatch_refused(self):
        """The platform's stated size is the declared size: a different received length is refused."""
        data = bb.pdf()
        attachment = MockAttachment("short.pdf", len(data) + 10, "application/pdf")
        with patch.object(self.parser, "_download_file", return_value=data):
            result = await self.parser.process_attachments([attachment])
        assert result is not None and "blob.size_mismatch" in result

    def test_attachment_filtering_comprehensive(self):
        """Test comprehensive attachment filtering scenarios."""
        test_cases = [
            # Valid cases
            (MockAttachment("doc.pdf", 500000, "application/pdf"), True),
            (
                MockAttachment(
                    "doc.docx", 800000, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                ),
                True,
            ),
            # Invalid cases
            (MockAttachment("doc.pdf", 2000000, "application/pdf"), False),  # Too large
            (MockAttachment("doc.txt", 50000, "text/plain"), False),  # Wrong extension
            (MockAttachment("doc.pdf", 50000, "text/plain"), False),  # Wrong content type
            # Note: Empty filename test covered separately in main test suite
        ]

        for attachment, expected in test_cases:
            result = self.parser._is_document_attachment(attachment)
            filename = getattr(attachment, "filename", "<missing>")
            size = getattr(attachment, "size", "<missing>")
            assert result == expected, f"Failed for filename='{filename}' with size={size}"

    def test_text_extraction_error_handling(self):
        """Test error handling in text extraction."""
        # Test PDF extraction when parser is unavailable (simpler approach)
        parser = DocumentParser()
        parser._pdf_available = False
        result = parser._extract_pdf_text(b"test data")
        assert "PDF parsing not available" in result

        # Test DOCX extraction when parser is unavailable
        parser = DocumentParser()
        parser._docx_available = False
        result = parser._extract_docx_text(b"test data")
        assert "DOCX parsing not available" in result

    @pytest.mark.asyncio
    async def test_processing_timeout_scenarios(self):
        """Test timeout scenarios in document processing."""
        attachment = MockAttachment("slow.pdf", 50000, "application/pdf")

        # Test download timeout - use AsyncMock properly
        mock_download = AsyncMock(side_effect=asyncio.TimeoutError("Download timeout"))
        with patch.object(self.parser, "_download_file", mock_download):
            result = await self.parser._process_single_document(attachment)
            assert "Processing timeout - file too complex or large" in result

        # Mock wait_for to raise TimeoutError without creating unawaited coroutines
        async def mock_wait_for(coro, timeout):
            # Properly close the coroutine to avoid warning
            coro.close()
            raise asyncio.TimeoutError()

        # Test extraction timeout - use AsyncMock properly
        mock_download2 = AsyncMock(return_value=b"data")
        with patch.object(self.parser, "_download_file", mock_download2):
            with patch("asyncio.wait_for", side_effect=mock_wait_for):
                result = await self.parser._process_single_document(attachment)
                assert "Processing timeout - file too complex or large" in result

    def test_security_constraints_validation(self):
        """Test that all security constraints are properly configured."""
        assert self.parser.MAX_FILE_SIZE == 1024 * 1024  # 1MB
        assert self.parser.MAX_ATTACHMENTS == 3
        assert self.parser.PROCESSING_TIMEOUT == 30.0
        assert self.parser.MAX_TEXT_LENGTH == 50000

        # Test extensions whitelist
        assert len(self.parser.ALLOWED_EXTENSIONS) == 2
        assert ".pdf" in self.parser.ALLOWED_EXTENSIONS
        assert ".docx" in self.parser.ALLOWED_EXTENSIONS

        # Test content types whitelist
        assert len(self.parser.ALLOWED_CONTENT_TYPES) == 2
        assert "application/pdf" in self.parser.ALLOWED_CONTENT_TYPES
        assert (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            in self.parser.ALLOWED_CONTENT_TYPES
        )
