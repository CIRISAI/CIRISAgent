"""What one boot of the agent was: a per-process instance id and the identity profile verified at that boot.

THOUGHT_START carries these so a consumer can group thoughts by boot and see which identity state each ran under.
Both are fixed for the life of the process: the instance id is drawn once at import, and the profile is recorded
once, by the boot-time identity check (a later re-check does not change what the boot was).
"""

import secrets
from typing import Optional, Tuple

RUNTIME_INSTANCE_ID: str = secrets.token_hex(16)

_boot_profile: Optional[Tuple[str, str]] = None


def record_boot_profile(profile_digest: str, status: str) -> None:
    """Record the identity profile the boot-time check saw. Only the first call counts."""
    global _boot_profile
    if _boot_profile is None and profile_digest:
        _boot_profile = (profile_digest, status)


def boot_profile() -> Tuple[Optional[str], Optional[str]]:
    """(profile_digest, status) recorded at boot, or (None, None) before the check ran."""
    if _boot_profile is None:
        return None, None
    return _boot_profile
