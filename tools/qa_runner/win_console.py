"""UTF-8 output for the runner on a Windows console.

Windows cp1252 consoles raise UnicodeEncodeError on any non-ASCII glyph, which takes the whole process down, and the
runner prints them (a check's status is one). The engine's own shim does this for the agent; it is used when it is
there. Against an agent that is not the Python engine it is not, and the streams are switched to UTF-8 here.
"""

import sys


def setup() -> None:
    """Make stdout and stderr accept every character. Safe to call more than once; does nothing off Windows."""
    try:
        from ciris_engine.logic.utils import win_console

        win_console.setup()
    except Exception:  # never let the shim stop the runner
        if sys.platform != "win32":
            return
        for stream in (sys.stdout, sys.stderr):
            reconfigure = getattr(stream, "reconfigure", None)
            if reconfigure is not None:
                reconfigure(encoding="utf-8", errors="replace")
