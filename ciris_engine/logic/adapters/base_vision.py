"""
Base Vision Helper for multimodal image processing.

Provides a common base class for all adapters to handle image processing,
supporting both legacy text-description mode and native multimodal mode.
"""

import base64
import logging
from abc import ABC, abstractmethod
from typing import Any, List, Optional, Protocol, runtime_checkable

import aiohttp

from ciris_engine.logic.blobs import BlobPurpose, BlobRefusal, admit_blob, log_refusal
from ciris_engine.schemas.runtime.models import ImageContent
from ciris_engine.schemas.services.llm import (
    ContentBlock,
    ImageContentBlock,
    ImageURLDetail,
    LLMMessage,
    TextContentBlock,
)
from ciris_engine.schemas.types import JSONDict

logger = logging.getLogger(__name__)


# Maximum image size (20MB default)
DEFAULT_MAX_IMAGE_SIZE = 20 * 1024 * 1024

# Default media type for images
DEFAULT_IMAGE_MEDIA_TYPE = "image/jpeg"


@runtime_checkable
class ImageAttachment(Protocol):
    """Protocol for image attachments from various sources."""

    @property
    def url(self) -> str:
        """URL to download the image."""
        ...

    @property
    def content_type(self) -> Optional[str]:
        """MIME type of the image."""
        ...

    @property
    def filename(self) -> str:
        """Filename of the attachment."""
        ...

    @property
    def size(self) -> int:
        """Size in bytes."""
        ...


class BaseVisionHelper(ABC):
    """
    Base class for vision helpers across all adapters.

    Provides common functionality for:
    - Converting attachments to ImageContent objects
    - Building multimodal LLM messages
    - Image size validation
    - Base64 encoding

    Subclasses can override methods for adapter-specific behavior.
    """

    def __init__(self, max_image_size: int = DEFAULT_MAX_IMAGE_SIZE) -> None:
        """
        Initialize the base vision helper.

        Args:
            max_image_size: Maximum allowed image size in bytes
        """
        self.max_image_size = max_image_size

    async def attachment_to_image_content(
        self, attachment: ImageAttachment, refusals: Optional[List[BlobRefusal]] = None
    ) -> Optional[ImageContent]:
        """
        Convert an attachment to an ImageContent object.

        Downloads the image and passes it through the blob gate (MODEL_VISION) before it is encoded.

        Args:
            attachment: An object implementing the ImageAttachment protocol
            refusals: When given, a gate refusal is appended here so the caller can say so

        Returns:
            ImageContent object or None if conversion failed or the gate refused the bytes
        """
        # Validate size (an outer bound before downloading; the gate applies the per-type cap)
        if attachment.size > self.max_image_size:
            logger.warning(
                f"Image {attachment.filename} too large: {attachment.size} bytes (max {self.max_image_size} bytes)"
            )
            return None

        # A cheap pre-filter only. The type that counts is the one the gate sniffs from the bytes.
        content_type = attachment.content_type
        if not content_type or not content_type.lower().startswith("image/"):
            logger.warning(f"Attachment {attachment.filename} is not an image: {content_type}")
            return None

        # SSRF guard (#941). attachment.url is attacker-controlled: it arrives
        # on an INBOUND message and is fetched during observation, upstream of
        # every gate #938 can impose.
        from ciris_engine.logic.utils.url_guard import validate_url_for_ssrf  # noqa: PLC0415

        is_valid, _ = validate_url_for_ssrf(attachment.url)
        if not is_valid:
            logger.warning(f"[SSRF] base_vision: refused to fetch attachment {attachment.filename}")
            return None

        image_data: Optional[bytes] = None
        try:
            # Download the image
            async with aiohttp.ClientSession() as session:
                async with session.get(attachment.url) as response:
                    if response.status != 200:
                        logger.error(f"Failed to download image {attachment.filename}: HTTP {response.status}")
                        return None

                    image_data = await response.read()

        except Exception as e:
            logger.exception(f"Error converting attachment {attachment.filename}: {e}")
            return None

        if image_data is None:  # a context manager swallowed the failure: nothing was read
            return None
        return self._gated_image_content(
            image_data,
            declared_media_type=content_type,
            # The platform's stated attachment size is the declared size (FSD §9.4 rule 2).
            declared_size=attachment.size,
            filename=attachment.filename,
            refusals=refusals,
        )

    async def url_to_image_content(
        self,
        url: str,
        media_type: str = DEFAULT_IMAGE_MEDIA_TYPE,
        filename: Optional[str] = None,
        refusals: Optional[List[BlobRefusal]] = None,
    ) -> Optional[ImageContent]:
        """
        Convert a URL to an ImageContent object.

        Downloads the image and passes it through the blob gate (MODEL_VISION) before it is encoded.

        Args:
            url: URL of the image
            media_type: The caller's claimed MIME type, used only when the response states none
            filename: Optional filename
            refusals: When given, a gate refusal is appended here so the caller can say so

        Returns:
            ImageContent object or None if conversion failed or the gate refused the bytes
        """
        # SSRF guard (#941) — same reasoning as the attachment path above.
        from ciris_engine.logic.utils.url_guard import validate_url_for_ssrf  # noqa: PLC0415

        is_valid, _ = validate_url_for_ssrf(url)
        if not is_valid:
            logger.warning("[SSRF] base_vision: refused to fetch image URL")
            return None

        image_data: Optional[bytes] = None
        declared: Optional[str] = media_type
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    if response.status != 200:
                        logger.error(f"Failed to download image from {url}: HTTP {response.status}")
                        return None

                    image_data = await response.read()
                    # The server's Content-Type is the claim the gate compares against the bytes.
                    headers = getattr(response, "headers", None)
                    served_type = headers.get("Content-Type") if headers is not None else None
                    declared = served_type if isinstance(served_type, str) and served_type else media_type

                    # Check size after download
                    if len(image_data) > self.max_image_size:
                        logger.warning(
                            f"Image from {url} too large: {len(image_data)} bytes (max {self.max_image_size} bytes)"
                        )
                        return None

        except Exception as e:
            logger.exception(f"Error downloading image from {url}: {e}")
            return None

        if image_data is None:  # a context manager swallowed the failure: nothing was read
            return None
        return self._gated_image_content(
            image_data,
            declared_media_type=declared,
            declared_size=None,
            filename=filename or url.split("/")[-1] or "image",
            refusals=refusals,
        )

    def bytes_to_image_content(
        self,
        data: bytes,
        media_type: str = DEFAULT_IMAGE_MEDIA_TYPE,
        filename: Optional[str] = None,
        refusals: Optional[List[BlobRefusal]] = None,
    ) -> Optional[ImageContent]:
        """
        Convert raw bytes to an ImageContent object, through the blob gate (MODEL_VISION).

        Args:
            data: Raw image bytes
            media_type: The claimed MIME type (compared to the sniffed bytes, never believed)
            filename: Optional filename
            refusals: When given, a gate refusal is appended here so the caller can say so

        Returns:
            ImageContent object or None if the gate refused the bytes
        """
        if len(data) > self.max_image_size:
            logger.warning(f"Image data too large: {len(data)} bytes (max {self.max_image_size} bytes)")
            return None

        return self._gated_image_content(
            data,
            declared_media_type=media_type,
            declared_size=None,
            filename=filename or "image",
            refusals=refusals,
        )

    def _gated_image_content(
        self,
        data: bytes,
        *,
        declared_media_type: Optional[str],
        declared_size: Optional[int],
        filename: Optional[str],
        refusals: Optional[List[BlobRefusal]],
    ) -> Optional[ImageContent]:
        """The one door from image bytes to ImageContent: the blob gate's MODEL_VISION branch (ruling 2)."""
        verdict = admit_blob(
            data,
            purpose=BlobPurpose.MODEL_VISION,
            declared_media_type=declared_media_type,
            declared_size=declared_size,
            # A chat attachment carries no node content_digest; there is nothing to verify against.
            # Said explicitly here so the gate never skips the digest on its own (FSD §9.4 rule 1).
            expected_sha256=None,
            require_digest=False,
        )
        if not verdict.admitted:
            log_refusal(verdict, where="vision", name=filename)
            if refusals is not None:
                refusals.append(BlobRefusal(name=filename, verdict=verdict))
            return None

        return ImageContent(
            source_type="base64",
            data=base64.b64encode(data).decode("utf-8"),
            # Downstream is told the SNIFFED type, never the label (RenderTier.kt:87-94 typeToDeclare).
            media_type=verdict.sniffed_media_type or DEFAULT_IMAGE_MEDIA_TYPE,
            filename=filename,
            size_bytes=len(data),
        )

    @staticmethod
    def build_multimodal_message(
        text: str,
        images: List[ImageContent],
        role: str = "user",
    ) -> LLMMessage:
        """
        Build a multimodal LLM message from text and images.

        Args:
            text: Text content of the message
            images: List of ImageContent objects
            role: Message role (user, system, assistant)

        Returns:
            LLMMessage with multimodal content if images present, text-only otherwise
        """
        if not images:
            return LLMMessage(role=role, content=text)

        # Build content blocks
        content: List[ContentBlock] = [TextContentBlock(text=text)]

        for img in images:
            image_block = ImageContentBlock(image_url=ImageURLDetail(url=img.to_data_url()))
            content.append(image_block)

        return LLMMessage(role=role, content=content)

    @staticmethod
    def build_multimodal_content_blocks(
        text: str,
        images: List[ImageContent],
    ) -> List[ContentBlock]:
        """
        Build content blocks for multimodal messages.

        Useful when you need the raw content blocks without wrapping in LLMMessage.

        Args:
            text: Text content
            images: List of ImageContent objects

        Returns:
            List of content blocks
        """
        content: List[ContentBlock] = [TextContentBlock(text=text)]

        for img in images:
            image_block = ImageContentBlock(image_url=ImageURLDetail(url=img.to_data_url()))
            content.append(image_block)

        return content

    def get_status(self) -> JSONDict:
        """
        Get current status of the vision helper.

        Returns:
            Status dictionary
        """
        return {
            "max_image_size_mb": self.max_image_size / 1024 / 1024,
            "multimodal_enabled": True,
        }

    @abstractmethod
    def is_available(self) -> bool:
        """
        Check if vision processing is available.

        Returns:
            True if vision processing can be performed
        """
        ...


class SimpleVisionHelper(BaseVisionHelper):
    """
    Simple vision helper implementation.

    Always available, used for adapters that just need basic
    image-to-ImageContent conversion without external API calls.
    """

    def is_available(self) -> bool:
        """Always available for basic image handling."""
        return True


# Singleton instance for simple cases
_simple_vision_helper: Optional[SimpleVisionHelper] = None


def get_simple_vision_helper() -> SimpleVisionHelper:
    """Get or create the simple vision helper singleton."""
    global _simple_vision_helper
    if _simple_vision_helper is None:
        _simple_vision_helper = SimpleVisionHelper()
    return _simple_vision_helper
