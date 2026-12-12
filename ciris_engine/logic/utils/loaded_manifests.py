"""The sha256 of each shipped manifest the agent loaded: accord, template and reasoning (RATCHET crc-v1e section 10).

Each digest is the sha256 of the manifest file's bytes, which is the ``manifest_sha256`` a holder's signature over
that manifest names (holder_manifest_signature.manifest_statement). They are carried on every ACTION_RESULT at
generic, and the reasoning one also in each call's context_manifest, so a trace names the signed sets it ran under.

"Without a check" at 3.0 (Eric, 2026-12-05): this reads and digests, and verifies nothing. The accord manifest keeps
the boot verification it already has; the reasoning manifest is not yet signed (CIRISAgent#1410), so its digest may
name an unsigned manifest. A manifest that cannot be read has no digest (None), and its member is left off.
"""

from __future__ import annotations

import hashlib
import logging
from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

ACCORD_MANIFEST_FILE = "accord_manifest.json"
REASONING_MANIFEST_FILE = "reasoning_manifest.json"


class LoadedManifestDigests(BaseModel):
    """The three digests, each 64 lowercase hex or None when the manifest could not be read."""

    model_config = ConfigDict(frozen=True)

    accord_manifest_sha256: Optional[str] = Field(None, description="sha256 of the accord manifest's bytes")
    template_manifest_sha256: Optional[str] = Field(None, description="sha256 of the template manifest's bytes")
    reasoning_manifest_sha256: Optional[str] = Field(None, description="sha256 of the reasoning manifest's bytes")


def _file_sha256(path: Optional[Path], name: str) -> Optional[str]:
    if path is None or not path.is_file():
        logger.warning("[MANIFESTS] no %s was found; traces carry no %s digest", name, name)
        return None
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        logger.warning("[MANIFESTS] the %s at %s could not be read (%s); traces carry no digest of it", name, path, exc)
        return None


def _template_manifest_path() -> Optional[Path]:
    """The template manifest the identity profile reads: the first of its directories that holds one."""
    from ciris_engine.logic.context.identity_profile import MANIFEST_DIRS, TEMPLATE_MANIFEST_FILE

    return next((d / TEMPLATE_MANIFEST_FILE for d in MANIFEST_DIRS if (d / TEMPLATE_MANIFEST_FILE).is_file()), None)


@lru_cache(maxsize=1)
def loaded_manifest_digests() -> LoadedManifestDigests:
    """The digests, read once per process (the manifests ship in the package and do not change under it)."""
    from ciris_engine.logic.utils.constants import ACCORD_SEED_DIR

    return LoadedManifestDigests(
        accord_manifest_sha256=_file_sha256(ACCORD_SEED_DIR / ACCORD_MANIFEST_FILE, "accord manifest"),
        template_manifest_sha256=_file_sha256(_template_manifest_path(), "template manifest"),
        reasoning_manifest_sha256=_file_sha256(ACCORD_SEED_DIR / REASONING_MANIFEST_FILE, "reasoning manifest"),
    )


__all__ = ["LoadedManifestDigests", "loaded_manifest_digests"]
