"""The ``context_manifest`` member of a trace's LLM_CALL event (FSD/TRACE_WIRE_FORMAT.md §5.10).

Each LLM call carries the per-call context manifest the prompt assembler built
(FSD/PROMPT_CONTEXT_PROVENANCE.md §8): which typed segments the call
contained, their trust after taint, their locale, and any guard violations. It
is content-free by construction (ids, digests, closed vocabulary, character
spans), and it rides inside the component ``data``, so the trace signature
covers it (§8): an aggregator cannot swap or edit it without breaking the
signature.

Always called ``context_manifest``. ``trace_manifest:v1`` is a different
object (the constitution's carrier for traces too large to send inline).

Levels:

* ``generic``: omitted. Generic carries no prompt hashes, and the manifest is
  mostly digests.
* ``detailed``: every verified sender's ``authn.subject_id`` is replaced by a
  per-agent keyed pseudonym (HMAC-SHA256 under a secret only this agent holds,
  first 16 hex). It is stable within one agent, cannot be reversed by
  dictionary (user ids are low-entropy: chat snowflakes, ``wa-user-42``), and
  does not link one person across agents. ``subject_id_form`` says which form
  shipped. ``authz.authorizer_id`` is a Wise Authority id and stays as it is.
* ``full_traces``: the subject id as verified (``subject_id_form: "raw"``).

Below ``full_traces`` the digests of what people and the agent wrote are taken
out after this (``written_words.py``).

If the pseudonym key cannot be read or created, the subject id is withheld
(``subject_id_form: "withheld"``), never sent raw at ``detailed``.

An ablation stub's ``quote_share`` reads ``<10%`` / ``10-50%`` / ``>50%`` in the
prompt (and the reasoning stream), which the egress TOKEN pattern refuses. The
trace carries token-safe names for the same buckets (``QUOTE_SHARE_ON_WIRE``):
``0``, ``lt10``, ``10to50``, ``gt50``.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

#: The member name on the LLM_CALL event's data.
CONTEXT_MANIFEST_FIELD = "context_manifest"

SUBJECT_ID_FORM_RAW = "raw"
SUBJECT_ID_FORM_HMAC = "hmac_sha256_16"
SUBJECT_ID_FORM_WITHHELD = "withheld"

#: A stub's quote_share bucket as the prompt states it -> as the signed trace carries it (token-safe).
QUOTE_SHARE_ON_WIRE: Dict[str, str] = {"0": "0", "<10%": "lt10", "10-50%": "10to50", ">50%": "gt50"}

#: The per-agent pseudonym key, in the agent's data dir (shared by every
#: occurrence of one agent, like its federation identity).
SUBJECT_KEY_FILENAME = "trace_subject_hmac.key"
_KEY_BYTES = 32


class SubjectPseudonymizer:
    """Keyed pseudonyms for verified sender ids, under one per-agent secret.

    The key is created once, atomically (``O_EXCL``, mode 0600), so concurrent
    occurrences of one agent converge on the same file and the same pseudonyms.
    """

    def __init__(self, key_path: Optional[Path] = None) -> None:
        self._key_path = key_path
        self._key: Optional[bytes] = None
        self._failed = False
        self._lock = threading.Lock()

    def _resolve_path(self) -> Path:
        if self._key_path is not None:
            return self._key_path
        from ciris_engine.logic.utils.path_resolution import get_data_dir

        return get_data_dir() / SUBJECT_KEY_FILENAME

    def _load_or_create(self, path: Path) -> bytes:
        """Read the key, or create it so that no reader can ever see a partial file.

        The key is written to a private temp file and then hard-linked into place: ``os.link`` is atomic and fails
        if the name exists, so the file at ``path`` is always complete, and concurrent creators (several services in
        one process, or several occurrences of one agent) converge on the first one's key. Until v2.24.3 the key was
        created with ``O_EXCL`` and then written, so a concurrent reader could find it empty: every trace on such a
        boot withheld its sender ids. An empty file left by that (or by a crash mid-write) never produced a
        pseudonym, so it is replaced.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(3):
            existing = self._read_complete(path)
            if existing is not None:
                return existing
            tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(secrets.token_bytes(_KEY_BYTES))
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass  # another creator won; the next pass reads its key
            finally:
                tmp.unlink(missing_ok=True)
        existing = self._read_complete(path)
        if existing is None:
            raise ValueError(f"pseudonym key at {path.name} could not be created")
        return existing

    @staticmethod
    def _read_complete(path: Path) -> Optional[bytes]:
        """The key if ``path`` holds a complete one; None if it is absent or a legacy empty file (moved aside)."""
        try:
            key = path.read_bytes()
        except FileNotFoundError:
            return None
        if len(key) == _KEY_BYTES:
            return key
        if len(key) == 0:
            # A pre-2.24.3 creator may still be mid-write: give it a moment before treating the file as abandoned.
            time.sleep(0.2)
            try:
                key = path.read_bytes()
            except FileNotFoundError:
                return None
            if len(key) == _KEY_BYTES:
                return key
            if len(key) == 0:
                try:
                    os.rename(path, path.with_name(f".{path.name}.empty.{os.getpid()}"))
                except FileNotFoundError:
                    pass
                return None
        raise ValueError(f"pseudonym key at {path.name} is {len(key)} bytes, expected {_KEY_BYTES}")

    def key(self) -> Optional[bytes]:
        """The key, or None when it cannot be read or created (callers then withhold)."""
        with self._lock:
            if self._key is None and not self._failed:
                try:
                    self._key = self._load_or_create(self._resolve_path())
                except Exception as exc:  # noqa: BLE001 - the trace must not break; the id is withheld instead
                    self._failed = True
                    logger.warning("[CONTEXT_MANIFEST] pseudonym key unavailable (%s); subject ids withheld", type(exc).__name__)
            return self._key

    def pseudonym(self, subject_id: str) -> Optional[str]:
        key = self.key()
        if key is None:
            return None
        return hmac.new(key, subject_id.encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def _as_dict(manifest: Any) -> Optional[Dict[str, Any]]:
    if manifest is None:
        return None
    if hasattr(manifest, "model_dump"):
        dumped = manifest.model_dump(mode="json")
        return dumped if isinstance(dumped, dict) else None
    if isinstance(manifest, dict):
        # The reasoning stream dumps events in python mode, so enum members may still be in it: a JSON round trip
        # leaves only plain JSON values (str-valued enums become their values) and is a copy as well.
        import json

        dumped = json.loads(json.dumps(manifest, default=str))
        return dumped if isinstance(dumped, dict) else None
    return None


def _quote_share_on_wire(data: Dict[str, Any]) -> None:
    for segment in data.get("segments") or []:
        stub = segment.get("stub") if isinstance(segment, dict) else None
        if isinstance(stub, dict) and stub.get("quote_share") in QUOTE_SHARE_ON_WIRE:
            stub["quote_share"] = QUOTE_SHARE_ON_WIRE[stub["quote_share"]]


def trace_context_manifest(
    manifest: Any, *, detailed: bool, full: bool, pseudonymizer: SubjectPseudonymizer
) -> Optional[Dict[str, Any]]:
    """The ``context_manifest`` member for an LLM_CALL at this trace level, or None to omit it.

    ``manifest`` is the event's ``PromptManifest`` (or its dump). None at
    ``generic`` or when the call ran outside the assembler.
    """
    if not detailed:
        return None
    data = _as_dict(manifest)
    if data is None:
        return None
    _quote_share_on_wire(data)
    if full:
        data["subject_id_form"] = SUBJECT_ID_FORM_RAW
        return data
    form = SUBJECT_ID_FORM_HMAC
    for segment in data.get("segments") or []:
        authn = segment.get("authn") if isinstance(segment, dict) else None
        if not isinstance(authn, dict) or not isinstance(authn.get("subject_id"), str):
            continue
        pseudonym = pseudonymizer.pseudonym(authn["subject_id"])
        if pseudonym is None:
            authn.pop("subject_id", None)
            form = SUBJECT_ID_FORM_WITHHELD
        else:
            authn["subject_id"] = pseudonym
    data["subject_id_form"] = form
    return data


__all__ = [
    "CONTEXT_MANIFEST_FIELD",
    "QUOTE_SHARE_ON_WIRE",
    "SUBJECT_ID_FORM_HMAC",
    "SUBJECT_ID_FORM_RAW",
    "SUBJECT_ID_FORM_WITHHELD",
    "SUBJECT_KEY_FILENAME",
    "SubjectPseudonymizer",
    "trace_context_manifest",
]
