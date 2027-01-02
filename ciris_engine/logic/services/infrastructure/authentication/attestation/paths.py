"""Path resolution helpers for attestation.

This module finds the agent root directory and the Ed25519 key fingerprint for attestation verification.
"""

import hashlib
import logging
import os
from typing import Any, Optional

from .platform import is_mobile
from .tree_verify import resolve_install_root

logger = logging.getLogger(__name__)


def get_agent_root() -> str:
    """The folder whose files are compared with the manifest of this build: the one the agent runs from.

    On a phone, where the runtime unpacked the package. On a computer, the folder ``python_integrity`` walks too
    (``resolve_install_root``: CIRIS_AGENT_ROOT, else the image's /app, else where ``ciris_engine`` was imported from).
    It was the current directory there, so every installation outside Docker reported every one of its files as
    missing, on a machine where nothing was wrong (#1290, #1473).

    Returns:
        Path to the agent root directory
    """
    if is_mobile():
        try:
            import ciris_engine

            agent_root = os.path.dirname(os.path.dirname(ciris_engine.__file__))
            logger.info(f"[attestation] Mobile agent_root from ciris_engine: {agent_root}")
            return agent_root
        except Exception as e:
            logger.warning(f"[attestation] Mobile agent_root detection failed: {e}")
            return os.getcwd()
    return resolve_install_root() or os.getcwd()


def get_ed25519_fingerprint(verifier: Any) -> Optional[str]:
    """Get Ed25519 public key fingerprint from verifier.

    Args:
        verifier: CIRISVerify verifier instance

    Returns:
        SHA256 hex fingerprint of the Ed25519 public key, or None
    """
    try:
        if hasattr(verifier, "get_ed25519_public_key_sync"):
            pub_key = verifier.get_ed25519_public_key_sync()
            if pub_key:
                fingerprint = hashlib.sha256(pub_key).hexdigest()
                logger.info(f"[attestation] Ed25519 fingerprint: {fingerprint[:16]}...")
                return fingerprint
    except Exception as e:
        logger.warning(f"[attestation] Failed to get Ed25519 fingerprint: {e}")

    return None
