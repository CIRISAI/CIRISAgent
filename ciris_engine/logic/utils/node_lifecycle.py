"""The phone tells its node to sleep, and to wake.

A phone's app shell keeps the node awake for a short grace after the app goes
to the background (30 s, so an OAuth or purchase callback can land) and then
puts it to sleep. When the app is in use again it wakes the node. Both hosts
call the two functions here: Android through Chaquopy
(`mobile_main.node_enter_background` / `node_enter_foreground`), iOS through
request files a plain thread reads (`watch_host_requests`), because Swift has
no direct call into Python.

The node's contract (ciris-server 0.6.11, `ciris_server.enter_background` /
`enter_foreground`), and what this module does about each line of it:

* **Nothing else wakes the node.** A host that ever slept it must wake it on
  every return to the foreground. `_sleep_requested` is set BEFORE the sleep is
  attempted and cleared only by a wake that returned, so a sleep that raised
  half-way is still followed by a wake, and a wake that raised is tried again.
* **A wake is only sent after a sleep.** `wake_node` with no sleep before it
  calls nothing.
* **One at a time, in the order they happened.** A wake that overlaps a sleep's
  suspend leaves the mesh suspended with the loops running. The host serializes
  on its own single thread (it is what knows the order of the lifecycle
  events); `_lock` here means two host threads still cannot overlap.
* **Never on the asyncio loop.** The sleep blocks for up to its deadline. A
  sleep asked for on a running loop is refused; a wake is let through with an
  ERROR, because a node left asleep is worse than a loop held for a moment.
* **It must never take the app down.** `ciris_server` missing, a verb missing
  (an older wheel), or a verb raising is logged at WARNING with the exception
  type, and the result says so.

The node logs one `LIFECYCLE background` / `LIFECYCLE foreground` line per call
(logger `ciris_node.ciris_server`, in `latest.log`): that line, not anything
logged here, is the witness that it slept or woke.

CALLS KEEP THE SESSION ALIVE (Eric, 2026-12-13). `enter_background` leaves this
device's live calls (`calls_left` in its answer), so the node is not put to
sleep under one. `live_call_counts()` is the one place that question is asked:
`ciris_server.calls_joined()` (calls this device has joined or is joining) plus
`ciris_server.calls_ringing()` (incoming rings), both from ciris-server 0.6.12.
While the sum is above zero a sleep is not sent (`skipped="call_live"`, with the
two counts, and a log line saying which of them held it) and the host asks again
after another grace, for as long as the call lasts; the count returns to zero by
itself when the call ends, is declined, or the other party of a two-person call
leaves, and the node then sleeps within one grace.

What the read cannot do is said once, and never silently:

* **A wheel without the reads** (0.6.11 has neither): this build cannot see a
  call, so a call does NOT hold the sleep off. One WARNING per process says so
  and names the server version needed. A wheel with only one of the two uses
  the one it has.
* **A read that raises, or answers something that is not a count** is "cannot
  tell", and is treated as NO CALL: the node sleeps. A phone that can never
  sleep because a read is broken is the worse failure (it is every background,
  not the rare one with a call up), and the miss is not silent: the read's
  failure is a WARNING with the exception type, and a call the sleep then
  leaves is the `calls_left` WARNING.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import threading
import time
from pathlib import Path
from typing import List, Mapping, NamedTuple, Optional

from ciris_engine.schemas.runtime.node_lifecycle import NodeLifecycleAction, NodeLifecycleResult

logger = logging.getLogger(__name__)

#: The grace between the app going to the background and the node being put to
#: sleep. It exists so an OAuth or purchase callback can finish, and for nothing
#: else. The hosts hold their own copy (Kotlin `NodeLifecycle.CALLBACK_GRACE_MS`,
#: Swift `NodeLifecycle.callbackGraceSeconds`); a test holds the three together.
CALLBACK_GRACE_S = 30

#: How long a sleep may wait for the passes already running: Android 5 s; iOS
#: 10 s, inside its background task.
ANDROID_SLEEP_DEADLINE_S = 5.0
IOS_SLEEP_DEADLINE_S = 10.0
#: A host that names a deadline outside this range gets the nearest end of it.
_MIN_DEADLINE_S, _MAX_DEADLINE_S = 0.5, 25.0

#: The directory, under the CIRIS home, where the iOS shell leaves its requests.
HOST_REQUEST_DIR = ".node_lifecycle"
_REQUEST_RE = re.compile(r"^(\d{1,20})\.(background|foreground)\.req$")

_lock = threading.Lock()
_sleep_requested = False


def sleep_was_requested() -> bool:
    """A sleep was asked for and no wake has returned since."""
    return _sleep_requested


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _phase(server: object) -> Optional[str]:
    read = getattr(server, "lifecycle_phase", None)
    if read is None:
        return None
    try:
        return str(read())
    except Exception as e:  # noqa: BLE001 - a read that fails is not worth a failed request
        logger.debug("[NODE-LIFECYCLE] lifecycle_phase unreadable: %s", _describe(e))
        return None


def _clamp_deadline(deadline_secs: float) -> float:
    try:
        value = float(deadline_secs)
    except (TypeError, ValueError):
        return ANDROID_SLEEP_DEADLINE_S
    if math.isnan(value):
        return ANDROID_SLEEP_DEADLINE_S
    return max(_MIN_DEADLINE_S, min(_MAX_DEADLINE_S, value))


def _bool(report: Mapping[str, object], key: str) -> Optional[bool]:
    value = report.get(key)
    return value if isinstance(value, bool) else None


def _int(report: Mapping[str, object], key: str) -> Optional[int]:
    value = report.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


#: `NodeLifecycleResult.skipped` when a sleep was held back for a live call; the hosts re-arm their grace on it.
SKIPPED_CALL_LIVE = "call_live"

#: The first ciris-server whose wheel can say a call is live (`calls_joined`, `calls_ringing`).
CALL_READS_SINCE = "0.6.12"
#: The two reads, in the order they are logged, and what each one means in a log line.
CALL_READS = (("calls_joined", "a call is joined"), ("calls_ringing", "a call is ringing"))

_call_reads_missing_warned = False


class LiveCallCounts(NamedTuple):
    """What holds a sleep off: calls this device has joined (or is joining), and incoming rings."""

    joined: int = 0
    ringing: int = 0

    @property
    def total(self) -> int:
        return self.joined + self.ringing

    def why(self) -> str:
        """Which of the two holds the sleep, in the words the log uses; "" when neither does."""
        said = [words for (_, words), count in zip(CALL_READS, self) if count > 0]
        return " and ".join(said)


def _count(server: object, name: str) -> Optional[int]:
    """One read of the wheel: its count, 0 when it cannot tell, None when the wheel has no such read."""
    read = getattr(server, name, None)
    if read is None:
        return None
    try:
        value: object = read()
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{name}() answered {value!r}, not a count")
    except Exception as e:  # noqa: BLE001 - "cannot tell" is treated as no call: see the module docstring
        logger.warning(
            "[NODE-LIFECYCLE] ciris_server.%s() cannot tell whether a call is live (%s); treated as none, so it "
            "does not hold the sleep off",
            name,
            _describe(e),
        )
        return 0
    return max(0, value)


def live_call_counts() -> LiveCallCounts:
    """The calls live on this device, by kind. THE ONE PLACE "do not sleep under a call" is asked.

    Both reads are in-process, take no bearer and never wait on the node; each
    is used only if the installed wheel has it. Never raises.
    """
    global _call_reads_missing_warned
    try:
        import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]
    except Exception as e:  # noqa: BLE001 - no node: no call. The sleep itself reports the import.
        logger.debug("[NODE-LIFECYCLE] no ciris_server to ask about calls: %s", _describe(e))
        return LiveCallCounts()
    counts = [_count(ciris_server, name) for name, _ in CALL_READS]
    missing = [name for (name, _), count in zip(CALL_READS, counts) if count is None]
    if missing and not _call_reads_missing_warned:
        _call_reads_missing_warned = True
        if len(missing) == len(CALL_READS):
            cannot = "this build cannot see a live call, so a call will NOT hold the sleep off"
        else:
            cannot = "this build cannot see " + " or ".join(f"what {name}() counts" for name in missing)
        logger.warning(
            "[NODE-LIFECYCLE] ciris-server %s has no %s: %s. Needs ciris-server >= %s. (Said once per process.)",
            getattr(ciris_server, "__version__", "(version unknown)"),
            " or ".join(f"{name}()" for name in missing),
            cannot,
            CALL_READS_SINCE,
        )
    return LiveCallCounts(joined=counts[0] or 0, ringing=counts[1] or 0)


def live_calls() -> int:
    """How many calls are live on this device: joined or joining, plus ringing."""
    return live_call_counts().total


def sleep_node(deadline_secs: float = ANDROID_SLEEP_DEADLINE_S, trigger: str = "host") -> NodeLifecycleResult:
    """Put the node to sleep: `ciris_server.enter_background(deadline_secs)`.

    Blocks for up to the deadline plus about half a second. Call it from the
    host's lifecycle thread, never from the asyncio loop. Never raises.
    """
    global _sleep_requested
    action = NodeLifecycleAction.BACKGROUND
    start = time.monotonic()

    if _on_event_loop():
        logger.error("[NODE-LIFECYCLE] sleep refused: asked for on the asyncio loop (trigger=%s)", trigger)
        return NodeLifecycleResult(action=action, trigger=trigger, duration_ms=_ms(start), called=False, ok=False, skipped="on_event_loop")

    try:
        calls = live_call_counts()
    except Exception as e:  # noqa: BLE001 - "cannot tell" is no call: the node sleeps (module docstring)
        logger.warning("[NODE-LIFECYCLE] live calls unreadable, sleeping anyway: %s", _describe(e))
        calls = LiveCallCounts()
    if calls.total > 0:
        # Calls keep the session alive: nothing is sent to the node, and the host asks again after another grace.
        logger.info(
            "[NODE-LIFECYCLE] sleep held off: %s on this device (joined=%d ringing=%d, trigger=%s); the host asks "
            "again after another grace",
            calls.why(),
            calls.joined,
            calls.ringing,
            trigger,
        )
        return NodeLifecycleResult(
            action=action,
            trigger=trigger,
            duration_ms=_ms(start),
            called=False,
            ok=True,
            skipped=SKIPPED_CALL_LIVE,
            calls_joined=calls.joined,
            calls_ringing=calls.ringing,
        )

    deadline = _clamp_deadline(deadline_secs)
    with _lock:
        # Before the attempt: whatever happens next, the wake must still be sent.
        _sleep_requested = True
        try:
            import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

            raw = ciris_server.enter_background(deadline)
            report: Mapping[str, object] = dict(raw) if raw is not None else {}
        except Exception as e:  # noqa: BLE001 - a failed sleep must never take the app down
            logger.warning("[NODE-LIFECYCLE] sleep failed (trigger=%s): %s", trigger, _describe(e))
            return NodeLifecycleResult(action=action, trigger=trigger, duration_ms=_ms(start), called=False, ok=False, error=_describe(e))
        done = NodeLifecycleResult(
            action=action,
            trigger=trigger,
            duration_ms=_ms(start),
            called=True,
            ok=True,
            phase=_phase(ciris_server),
            drained=_bool(report, "drained"),
            still_in_pass=_int(report, "still_in_pass"),
            waited_ms=_int(report, "waited_ms"),
            transport_suspended=_bool(report, "transport_suspended"),
            transport=str(report["transport"]) if report.get("transport") is not None else None,
            calls_left=_int(report, "calls_left"),
        )
    logger.info(
        "[NODE-LIFECYCLE] node asleep (trigger=%s, deadline=%.1fs): drained=%s still_in_pass=%s waited_ms=%s "
        "transport=%s calls_left=%s in %d ms",
        trigger,
        deadline,
        done.drained,
        done.still_in_pass,
        done.waited_ms,
        done.transport,
        done.calls_left,
        done.duration_ms,
    )
    if done.calls_left:
        logger.warning("[NODE-LIFECYCLE] the sleep left %d live call(s) on this device", done.calls_left)
    return done


def wake_node(trigger: str = "host") -> NodeLifecycleResult:
    """Wake the node: `ciris_server.enter_foreground()`, only if a sleep was asked for.

    Blocks for up to about five seconds (the mesh resuming). Never raises.
    """
    global _sleep_requested
    action = NodeLifecycleAction.FOREGROUND
    start = time.monotonic()

    if _on_event_loop():
        # Let through: nothing else wakes the node, and a loop held for a moment costs less than a deaf node.
        logger.error("[NODE-LIFECYCLE] wake asked for on the asyncio loop (trigger=%s); it will block the loop", trigger)

    with _lock:
        if not _sleep_requested:
            return NodeLifecycleResult(action=action, trigger=trigger, duration_ms=_ms(start), called=False, ok=True, skipped="no_sleep_before")
        try:
            import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

            ciris_server.enter_foreground()
        except Exception as e:  # noqa: BLE001 - a failed wake must never take the app down
            # The flag stays set: the next return to the foreground tries again.
            logger.warning("[NODE-LIFECYCLE] wake failed (trigger=%s): %s", trigger, _describe(e))
            return NodeLifecycleResult(action=action, trigger=trigger, duration_ms=_ms(start), called=False, ok=False, error=_describe(e))
        _sleep_requested = False
        done = NodeLifecycleResult(action=action, trigger=trigger, duration_ms=_ms(start), called=True, ok=True, phase=_phase(ciris_server))
    logger.info("[NODE-LIFECYCLE] node awake (trigger=%s) in %d ms", trigger, done.duration_ms)
    return done


# ---------------------------------------------------------------------------
# Requests left as files (iOS: Swift has no direct call into Python)
# ---------------------------------------------------------------------------
#
# The shell writes `<seq>.background.req` (its text: the deadline in seconds)
# or `<seq>.foreground.req` into HOST_REQUEST_DIR; `seq` grows with every
# request. One thread here handles them in `seq` order, one at a time, and
# answers each with `<seq>.ack` (the result as JSON), which the shell waits
# for. Nothing is skipped or merged: a sleep the process was suspended before
# reading is still handled, before the wake that follows it.


def host_request_dir(ciris_home: Path) -> Path:
    return Path(ciris_home) / HOST_REQUEST_DIR


def clear_host_requests(directory: Path) -> int:
    """Remove what an earlier process left: its requests are not this node's. Returns how many files went."""
    removed = 0
    try:
        names = os.listdir(directory)
    except OSError:
        return 0
    for name in names:
        if _REQUEST_RE.match(name) or name.endswith(".ack") or name.endswith(".tmp"):
            try:
                os.unlink(os.path.join(directory, name))
                removed += 1
            except OSError:
                pass
    return removed


def _write_ack(directory: Path, seq: str, result: NodeLifecycleResult) -> None:
    tmp = directory / f"{seq}.ack.tmp"
    try:
        tmp.write_text(result.model_dump_json(), encoding="utf-8")
        os.replace(tmp, directory / f"{seq}.ack")
    except OSError as e:
        logger.warning("[NODE-LIFECYCLE] could not answer request %s: %s", seq, _describe(e))


def handle_host_requests(directory: Path, trigger: str = "host:ios") -> List[NodeLifecycleResult]:
    """Handle every request waiting in `directory`, oldest first, and answer each. Never raises."""
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    waiting = sorted(
        ((int(m.group(1)), m.group(1), m.group(2), name) for name in names for m in [_REQUEST_RE.match(name)] if m),
        key=lambda item: item[0],
    )
    results: List[NodeLifecycleResult] = []
    for _, seq, verb, name in waiting:
        path = directory / name
        if verb == NodeLifecycleAction.BACKGROUND.value:
            try:
                deadline = float(path.read_text(encoding="utf-8").strip() or IOS_SLEEP_DEADLINE_S)
            except (OSError, ValueError):
                deadline = IOS_SLEEP_DEADLINE_S
            result = sleep_node(deadline, trigger)
        else:
            result = wake_node(trigger)
        try:
            path.unlink()
        except OSError:
            pass
        _write_ack(directory, seq, result)
        results.append(result)
    return results


def watch_host_requests(
    directory: Path, trigger: str = "host:ios", poll_s: float = 0.25, stop: Optional[threading.Event] = None
) -> None:
    """Handle requests as they arrive, until `stop` is set (a thread's whole life on iOS)."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.warning("[NODE-LIFECYCLE] no request directory %s: %s", directory, _describe(e))
    stale = clear_host_requests(directory)
    logger.info("[NODE-LIFECYCLE] watching %s for the shell's requests (%d stale file(s) removed)", directory, stale)
    while stop is None or not stop.is_set():
        handle_host_requests(directory, trigger)
        time.sleep(poll_s)


def start_host_request_thread(ciris_home: Path, trigger: str = "host:ios") -> threading.Thread:
    """Start the one thread that handles the shell's requests (iOS)."""
    thread = threading.Thread(
        target=watch_host_requests, args=(host_request_dir(ciris_home), trigger), name="ciris-node-lifecycle", daemon=True
    )
    thread.start()
    return thread
