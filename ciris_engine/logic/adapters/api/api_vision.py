"""API Vision Helper for native multimodal image processing.

Extends BaseVisionHelper to provide API-specific image handling.
Images are submitted as base64 data (or a data URL) in the interact endpoint, and every one
passes the blob gate (ciris_engine/logic/blobs) before it reaches a model. URL images are refused.
"""

import base64
import logging
from typing import Any, Dict, List, Optional

from ciris_engine.logic.adapters.base_vision import BaseVisionHelper
from ciris_engine.logic.blobs import BlobRefusal, BlobTier, GateVerdict, ReasonId, log_refusal
from ciris_engine.schemas.runtime.models import ImageContent
from ciris_engine.schemas.types import JSONDict

logger = logging.getLogger(__name__)

# Default media type for images
DEFAULT_IMAGE_MEDIA_TYPE = "image/jpeg"


class APIVisionHelper(BaseVisionHelper):
    """
    Helper class for processing API images via native multimodal.

    Converts API image payloads to ImageContent objects that flow through
    the pipeline to vision-capable LLMs (Llama 4, GPT-4o, Claude, etc).

    Inherits from BaseVisionHelper for common image conversion functionality.
    """

    def __init__(self, max_image_size: int = 20 * 1024 * 1024):
        """Initialize the vision helper.

        Args:
            max_image_size: Maximum allowed image size in bytes (default 20MB)
        """
        super().__init__(max_image_size=max_image_size)

    def base64_to_image_content(
        self,
        base64_data: str,
        media_type: str = DEFAULT_IMAGE_MEDIA_TYPE,
        filename: Optional[str] = None,
        refusals: Optional[List[BlobRefusal]] = None,
    ) -> Optional[ImageContent]:
        """
        Convert base64 string to ImageContent object, through the blob gate (MODEL_VISION).

        Args:
            base64_data: Base64-encoded image data (with or without data URL prefix)
            media_type: Claimed MIME type of the image (compared to the sniffed bytes, never believed)
            filename: Optional filename
            refusals: When given, a gate refusal is appended here so the caller can say so

        Returns:
            ImageContent object or None if decoding failed or the gate refused the bytes
        """
        try:
            # Handle data URL format: data:image/jpeg;base64,/9j/4AAQ...
            if base64_data.startswith("data:"):
                # Extract media type and data from data URL
                header, data = base64_data.split(",", 1)
                if ";" in header:
                    media_type = header.split(":")[1].split(";")[0]
                base64_data = data

            # Validate base64 by decoding
            try:
                decoded = base64.b64decode(base64_data)
            except Exception as e:
                logger.error(f"Invalid base64 data: {e}")
                return None
            if not decoded:
                logger.warning("Empty base64 data (0 bytes)")
                return None

            return self.bytes_to_image_content(
                decoded, media_type=media_type, filename=filename or "api_image", refusals=refusals
            )

        except Exception as e:
            logger.exception(f"Error converting base64 to ImageContent: {e}")
            return None

    def process_image_payload(
        self,
        image_data: str,
        media_type: str = DEFAULT_IMAGE_MEDIA_TYPE,
        filename: Optional[str] = None,
        refusals: Optional[List[BlobRefusal]] = None,
    ) -> Optional[ImageContent]:
        """
        Process an image payload from the API.

        Only inline (base64 / data URL) images are accepted. An image given as a URL is refused: the
        provider would fetch bytes the agent never saw, so the blob gate could not sniff, cap or
        polyglot-check them (FSD/MEDIA_EDGE.md §9.4 rules 3 and 8).

        Args:
            image_data: Base64-encoded data (a URL is refused)
            media_type: Claimed MIME type of the image
            filename: Optional filename
            refusals: When given, a refusal is appended here so the caller can say so

        Returns:
            ImageContent object or None if processing failed or was refused
        """
        # Detect URL vs base64 (checking format, not making connections)
        if image_data.startswith(("http://", "https://")):  # NOSONAR - format detection only
            verdict = GateVerdict(
                admitted=False,
                tier=BlobTier.UNCLASSIFIED,
                declared_media_type=media_type,
                sniffed_media_type=None,
                reason_id=ReasonId.UNVERIFIABLE.value,
                detail="An image given as a URL is not sent on: the agent only sends a model bytes it has checked itself.",
            )
            log_refusal(verdict, where="api-vision", name=filename)
            if refusals is not None:
                refusals.append(BlobRefusal(name=filename, verdict=verdict))
            return None
        return self.base64_to_image_content(image_data, media_type, filename, refusals=refusals)

    def process_image_list(
        self,
        images: List[Dict[str, Any]],
    ) -> List[ImageContent]:
        """
        Process a list of image payloads from the API.

        Each image dict should have:
        - data: base64 string or URL
        - media_type: (optional) MIME type, defaults to image/jpeg
        - filename: (optional) filename

        Args:
            images: List of image dictionaries

        Returns:
            List of ImageContent objects
        """
        result: List[ImageContent] = []

        for img in images:
            if not isinstance(img, dict):
                logger.warning(f"Invalid image entry (not a dict): {type(img)}")
                continue

            data = img.get("data")
            if not data:
                logger.warning("Image entry missing 'data' field")
                continue

            media_type = img.get("media_type", DEFAULT_IMAGE_MEDIA_TYPE)
            filename = img.get("filename")

            image_content = self.process_image_payload(data, media_type, filename)
            if image_content:
                result.append(image_content)

        logger.info(f"Processed {len(result)} images from API payload")
        return result

    def is_available(self) -> bool:
        """Check if vision processing is available.

        Returns:
            True - native multimodal is always available
        """
        return True

    def get_status(self) -> JSONDict:
        """Get current status of vision helper.

        Returns:
            Status dictionary
        """
        return {
            "available": True,
            "max_image_size_mb": self.max_image_size / 1024 / 1024,
            "multimodal_enabled": True,
            "supported_formats": ["base64", "data_url"],
        }


# Singleton instance
_api_vision_helper: Optional[APIVisionHelper] = None


def get_api_vision_helper() -> APIVisionHelper:
    """Get or create the API vision helper singleton."""
    global _api_vision_helper
    if _api_vision_helper is None:
        _api_vision_helper = APIVisionHelper()
    return _api_vision_helper
