"""Python hash loading for attestation.

This module handles loading Python module hashes from the startup file
for integrity verification.
"""

import json
import logging
import os
import threading
from pathlib import Path
from typing import Optional, Tuple

from .types import PythonHashesWrapper

logger = logging.getLogger(__name__)

# Default path for CIRIS home on Android
DEFAULT_ANDROID_CIRIS_HOME = "/data/data/ai.ciris.mobile/files/ciris"
HASHES_FILENAME = "startup_python_hashes.json"

#: How long attestation waits for this boot's hashes before it goes on without them (mobile only).
STARTUP_HASHES_WAIT_SECS = 60.0

# Set by the mobile entry point when it hashes in the background (apps/android/.../mobile_main.py): the runtime starts
# while the 1,086 files are still being hashed (~3.5 s on a phone, once on the startup critical path). Attestation
# must then wait for THIS boot's file rather than read the previous boot's, so it waits on this event.
_startup_hashes_written: Optional[threading.Event] = None


def expect_startup_hashes() -> threading.Event:
    """Declare that this boot's hashes are being computed; set the returned event once the file is written (or not)."""
    global _startup_hashes_written
    _startup_hashes_written = threading.Event()
    return _startup_hashes_written


def _wait_for_startup_hashes() -> None:
    event = _startup_hashes_written
    if event is None or event.is_set():
        return
    logger.info("[attestation] Waiting for this boot's startup hashes")
    if not event.wait(STARTUP_HASHES_WAIT_SECS):
        logger.warning(
            f"[attestation] This boot's startup hashes were not written within {STARTUP_HASHES_WAIT_SECS:.0f} s"
        )


def get_default_agent_version() -> Optional[str]:
    """Get the default agent version from CIRIS constants.

    Returns:
        Version string with suffixes stripped, or None if unavailable
    """
    try:
        from ciris_engine.constants import CIRIS_VERSION

        version = CIRIS_VERSION.split("-")[0] if "-" in CIRIS_VERSION else CIRIS_VERSION
        return version
    except Exception:
        return None


def load_python_hashes(
    ciris_home: Optional[str] = None,
) -> Tuple[Optional[PythonHashesWrapper], Optional[str]]:
    """Load Python module hashes from startup file.

    Args:
        ciris_home: CIRIS home directory path. Defaults to CIRIS_HOME env var.

    Returns:
        Tuple of (PythonHashesWrapper or None, agent_version or None)
    """
    if ciris_home is None:
        ciris_home = os.environ.get("CIRIS_HOME", DEFAULT_ANDROID_CIRIS_HOME)

    # Get default version in case hashes file doesn't have it
    agent_version = get_default_agent_version()

    _wait_for_startup_hashes()
    hashes_path = Path(ciris_home) / HASHES_FILENAME

    if not hashes_path.exists():
        logger.warning(f"[attestation] No startup hashes file at {hashes_path}")
        return None, agent_version

    try:
        with open(hashes_path, encoding="utf-8") as f:
            hashes_data = json.load(f)

        python_hashes = PythonHashesWrapper.from_dict(hashes_data)

        # Update agent_version from hashes file if available
        file_version = hashes_data.get("agent_version")
        if file_version:
            # Strip -stable/-dev/-rc suffixes for registry lookup
            agent_version = file_version.split("-")[0] if "-" in file_version else file_version

        logger.info(f"[attestation] Loaded {python_hashes.module_count} module hashes from {hashes_path}")

        # Debug: show first 5 module paths
        first_5 = list(python_hashes.module_hashes.keys())[:5]
        logger.info(f"[attestation] First 5 agent hash paths: {first_5}")

        return python_hashes, agent_version

    except json.JSONDecodeError as e:
        logger.warning(f"[attestation] Failed to parse Python hashes JSON: {e}")
        return None, agent_version
    except Exception as e:
        logger.warning(f"[attestation] Failed to load Python hashes: {e}")
        return None, agent_version
