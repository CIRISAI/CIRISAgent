"""JCS (RFC 8785) canonicalization — the agent's one entry point.

Exposes :func:`jcs_canonicalize`, a thin wrapper over
``ciris_server.persist.jcs_canonicalize`` (Persist 63, shipped in ciris-server
0.7.2). CIRISVerify 24 removed the ``ciris_verify_jcs_canonicalize`` FFI export
this module used to load with ctypes; the same serde_jcs canonicalizer now
lives in persist, inside the ciris-server wheel the agent already pins. The
agent's signing canonical bytes therefore still come from the substrate the
Rust verifiers recompute with — there is no second implementation here.

This module does **no** canonicalization itself. A Python value is serialized
to *any* valid JSON (``json.dumps``) purely as transport; JCS canonicalizes by
value, so the transport encoding is irrelevant. (Python's ``json.dumps`` is
NOT JCS and breaks on non-ASCII, which is why it is never the output.)
"""

from __future__ import annotations

import json as _json
from typing import Any

__all__ = ["jcs_canonicalize"]


def _persist_jcs() -> Any:
    """Return ``ciris_server.persist.jcs_canonicalize`` or raise RuntimeError."""
    try:
        from ciris_server.persist import jcs_canonicalize as _impl  # type: ignore[import-not-found, import-untyped, unused-ignore]
    except Exception as exc:  # ImportError, or a wheel without the export
        raise RuntimeError(
            "jcs_canonicalize not available: ciris_server.persist.jcs_canonicalize "
            f"could not be imported ({exc}). It ships in ciris-server >= 0.7.2."
        ) from exc
    return _impl


def jcs_canonicalize(value: Any) -> bytes:
    """Canonicalize a JSON value to its RFC 8785 (JCS) byte sequence.

    Args:
        value: a JSON-able value (``dict`` / ``list`` / ``str`` / ``int`` /
            ``float`` / ``bool`` / ``None``), **or** a ``str``/``bytes``
            already containing a JSON document (passed through as-is).

    Returns:
        The exact RFC 8785 canonical byte sequence, as persist's serde_jcs
        produces it.

    Raises:
        ValueError: the value is not valid JSON / cannot be canonicalized.
        RuntimeError: ``ciris_server.persist.jcs_canonicalize`` is unavailable.
    """
    if isinstance(value, (bytes, str)):
        doc: Any = value
    else:
        # ensure_ascii=False keeps non-ASCII as literal UTF-8; persist parses
        # both forms identically, so this is purely a transport choice. NaN /
        # Infinity serialize here and persist refuses them with ValueError.
        doc = _json.dumps(value, ensure_ascii=False)

    impl = _persist_jcs()
    try:
        result = impl(doc)
    except ValueError:
        raise
    except Exception as exc:  # TypeError or a caught Rust panic: same contract as before
        raise ValueError(f"jcs_canonicalize: {exc}") from exc
    return bytes(result)
