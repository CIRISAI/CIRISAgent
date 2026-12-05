"""The manifest digests of a trace (RATCHET crc-v1e section 8.2).

Every ACTION_RESULT carries, at every level, one digest per call of its thought (the digest of the call's context
manifest) and the digest of that list. The ACTION_RESULT of a thought that ended its task also carries one digest
over every thought of the task.

**The digest of one call's manifest** is the SHA-256 of the RFC 8785 bytes of the ``context_manifest`` object as it
is sealed, with its top-level ``subject_id_form``, every segment's ``authn.subject_id`` and every guard violation's
``detail`` removed (the three things that differ between ``detailed`` and ``full_traces``).
"As it is sealed" matters: the seal drops every null, ``""``, ``[]`` and ``{}`` member (lens-core
``capture/seal.rs::strip_empty``), so the digest is taken over the same reduced object, or a holder of the trace
could not recompute it. ``strip_empty`` here is that rule.

**The per-task state** is held here, in memory, and is not persisted (the format leaves that to the build):

* per thought in flight: its calls' digests and policy digests, in the order sent. Dropped oldest first past
  ``MAX_THOUGHTS``.
* per task: the thoughts that sealed an ACTION_RESULT in this process, in order, each with its list digest, and the
  distinct policy digests first seen. A task leaves when a thought leaves it COMPLETED or REJECTED; a DEFERRED task
  stays, because it can run again and its next ending thought seals over every thought from the first. Dropped
  oldest first past ``MAX_TASKS``; a task with more than ``MAX_TASK_THOUGHTS`` thoughts stops being tracked.

**Whole or absent.** The task members are emitted only when the thoughts held here are exactly the thoughts the
engine's store lists for the task (``ACTION_RESULT.task_thought_ids``, read by the dispatcher after the handler).
After a restart, when another occurrence ran a thought, when a thought of the task never sealed, when the state was
dropped: no task member is emitted. A partial list never is.
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Sequence

from pydantic import BaseModel, ConfigDict, Field

from ciris_adapters.ciris_accord_metrics.egress_schema import MANIFEST_DIGEST_ALG, NO_MANIFEST, TASK_MAX_THOUGHTS

#: The task statuses a handler leaves behind when its thought ended the task.
ENDED_STATUSES = frozenset({"completed", "rejected", "deferred"})
#: Of those, the ones after which the task runs no more thoughts: its state is dropped.
FINAL_STATUSES = frozenset({"completed", "rejected"})

MAX_THOUGHTS = 4096
MAX_TASKS = 4096
MAX_TASK_THOUGHTS = TASK_MAX_THOUGHTS


def strip_empty(value: Any) -> Any:
    """The seal's reduction: object members that are null, "", [] or {} after reduction are dropped; null list
    items are dropped; 0 and false stay."""
    if isinstance(value, dict):
        out = {}
        for key, member in value.items():
            reduced = strip_empty(member)
            if reduced is None or (isinstance(reduced, (str, list, dict)) and len(reduced) == 0):
                continue
            out[key] = reduced
        return out
    if isinstance(value, list):
        return [strip_empty(item) for item in value if item is not None]
    return value


def digest_of(value: Any) -> str:
    """SHA-256, lowercase hex, of the RFC 8785 canonical bytes of ``value``."""
    from ciris_adapters.ciris_verify.ffi_bindings import jcs_canonicalize  # the substrate's canonicalizer

    canonical: bytes = jcs_canonicalize(value)
    return hashlib.sha256(canonical).hexdigest()


def manifest_digest(sealed_manifest: Dict[str, Any]) -> str:
    """The digest of one call's context manifest, from the manifest as a level seals it (``detailed`` or
    ``full_traces``): the three things that differ between the levels are removed first (``subject_id_form``, each
    segment's ``authn.subject_id``, each guard violation's ``detail``)."""
    reduced = strip_empty(sealed_manifest)
    reduced.pop("subject_id_form", None)
    for segment in reduced.get("segments") or []:
        authn = segment.get("authn") if isinstance(segment, dict) else None
        if isinstance(authn, dict):
            authn.pop("subject_id", None)
    for violation in reduced.get("guard_violations") or []:
        if isinstance(violation, dict):
            violation.pop("detail", None)  # carried at full_traces only
    return digest_of(reduced)


def task_digest(task_id: str, policy_digests: Sequence[str], thought_ids: Sequence[str], manifests: Sequence[str]) -> str:
    """``task_manifests_digest``: the digest of the object the format names."""
    return digest_of(
        {
            "alg": MANIFEST_DIGEST_ALG,
            "task_id": task_id,
            "policy_sha256": list(policy_digests),
            "thought_ids": list(thought_ids),
            "thought_manifests": list(manifests),
        }
    )


class _ThoughtCalls(BaseModel):
    digests: List[str] = Field(default_factory=list)
    policies: List[str] = Field(default_factory=list)

    model_config = ConfigDict(extra="forbid")


class _TaskHeld(BaseModel):
    thought_ids: List[str] = Field(default_factory=list)
    manifests: List[str] = Field(default_factory=list)
    policies: List[str] = Field(default_factory=list)
    cut: bool = Field(False, description="The task outgrew MAX_TASK_THOUGHTS: it is no longer whole here")

    model_config = ConfigDict(extra="forbid")


class ManifestDigestState:
    """The digests held between a call and its thought's seal, and between a thought and its task's end."""

    def __init__(
        self, max_thoughts: int = MAX_THOUGHTS, max_tasks: int = MAX_TASKS, max_task_thoughts: int = MAX_TASK_THOUGHTS
    ) -> None:
        self._max_thoughts = max_thoughts
        self._max_tasks = max_tasks
        self._max_task_thoughts = max_task_thoughts
        self._thoughts: "OrderedDict[str, _ThoughtCalls]" = OrderedDict()
        self._tasks: "OrderedDict[str, _TaskHeld]" = OrderedDict()

    def fold_call(self, thought_id: str, digest: Optional[str], policy_sha256: Optional[str]) -> None:
        """One sent call of a thought: its manifest's digest (None: the call has no manifest, listed as the word
        ``none``, which the seal keeps where it would drop a null) and policy digest."""
        if not thought_id:
            return
        held = self._thoughts.get(thought_id)
        if held is None:
            while len(self._thoughts) >= self._max_thoughts:
                self._thoughts.popitem(last=False)
            held = self._thoughts[thought_id] = _ThoughtCalls()
        held.digests.append(digest if digest else NO_MANIFEST)
        if policy_sha256 and policy_sha256 not in held.policies:
            held.policies.append(policy_sha256)

    def seal_thought(
        self,
        thought_id: str,
        task_id: Optional[str],
        task_status_after: Optional[str],
        task_thought_ids: Optional[Sequence[str]],
    ) -> Dict[str, Any]:
        """The section 8.2 members of a thought's ACTION_RESULT. Takes the thought's calls out of the state."""
        calls = self._thoughts.pop(thought_id, None) or _ThoughtCalls()
        thought_digest = digest_of(list(calls.digests))
        members: Dict[str, Any] = {
            "manifest_digest_alg": MANIFEST_DIGEST_ALG,
            "call_manifest_digests": list(calls.digests),
            "thought_manifests_digest": thought_digest,
        }
        if not thought_id or not task_id:
            return members
        held = self._tasks.get(task_id)
        if held is None:
            while len(self._tasks) >= self._max_tasks:
                self._tasks.popitem(last=False)
            held = self._tasks[task_id] = _TaskHeld()
        self._tasks.move_to_end(task_id)
        if thought_id in held.thought_ids or len(held.thought_ids) >= self._max_task_thoughts:
            held.cut = True  # a thought sealed twice, or a task too long to hold: not a whole task any more
        else:
            held.thought_ids.append(thought_id)
            held.manifests.append(thought_digest)
            for policy in calls.policies:
                if policy not in held.policies:
                    held.policies.append(policy)
        status = (task_status_after or "").lower()
        if status in ENDED_STATUSES:
            whole = (
                not held.cut
                and task_thought_ids is not None
                and len(task_thought_ids) == len(held.thought_ids)
                and set(task_thought_ids) == set(held.thought_ids)
            )
            if whole:
                members["task_thought_ids"] = list(held.thought_ids)
                members["task_thought_manifests"] = list(held.manifests)
                members["task_policy_digests"] = list(held.policies)
                members["task_manifests_digest"] = task_digest(
                    task_id, held.policies, held.thought_ids, held.manifests
                )
        if status in FINAL_STATUSES:
            self._tasks.pop(task_id, None)
        return members


__all__ = [
    "ENDED_STATUSES",
    "FINAL_STATUSES",
    "MAX_TASKS",
    "MAX_TASK_THOUGHTS",
    "MAX_THOUGHTS",
    "ManifestDigestState",
    "digest_of",
    "manifest_digest",
    "strip_empty",
    "task_digest",
]
