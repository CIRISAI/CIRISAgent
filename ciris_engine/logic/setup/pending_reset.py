"""Finish a reset that a file in use held up, before this process opens anything.

"Reset account" and "Wipe signing key" run inside the process that holds the database open. Windows does not delete a
file that is open, so there both used to leave everything, and the next start opened the old store and accepted the
old sign-in (measured on a Windows runner, 2026-12-22). The node now leaves a note naming what is still to go, and
clears it at the next start.

The node cannot do that alone in an install with an agent: the agent opens the shared store before it starts the
node. So every entry point calls this first, before the `.env` is read and before the log and the store are opened.

A failure is raised, not logged: starting on would open the data the person asked to have deleted.
"""

from pathlib import Path

#: Written by the node beside data/ and logs/ (ciris_server, system_data.rs).
NOTE = "reset_pending.json"


def finish_pending_reset(home: Path) -> bool:
    """Clear what an unfinished reset left in `home`. True when there was one. Raises when it cannot be finished."""
    if not (home / NOTE).exists():
        return False  # the usual start: the node's library is not even loaded
    print(f"[CIRIS STARTUP] Finishing a reset that was begun before this start: {home}")
    import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

    finish = getattr(ciris_server, "finish_pending_reset", None)
    if finish is None:
        raise RuntimeError(
            f"A reset of {home} is not finished, and the installed ciris-server cannot finish it. "
            "Update ciris-server, or delete that folder while CIRIS is closed."
        )
    finish(str(home))
    if (home / NOTE).exists():
        raise RuntimeError(f"A reset of {home} could not be finished. Close every CIRIS process and start again.")
    print("[CIRIS STARTUP] The reset is finished; this is a first run.")
    return True
