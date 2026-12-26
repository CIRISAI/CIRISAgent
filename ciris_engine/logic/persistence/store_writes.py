"""Whether the store takes writes, told by the last ones (CIRISAgent#1413).

Three hosted agents wrote nothing for a week, on a full disk, and reported ``healthy`` all along: every failed write was
logged where it happened, and soon the log could not be written either. The agent's memory writes, several for every
model call and every minute without one, pass one place, which notes here how they end. Nothing is probed.
"""

import threading
import time
from typing import Callable, Optional

#: A single node can be refused for a reason of its own. The store is what fails when this many in a row are, …
FAILURES_IN_A_ROW = 3
#: … and none has been taken for this long.
SECONDS_WITHOUT_ONE = 60.0


class StoreWrites:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._last_taken = clock()
        self.failed_in_a_row = 0
        self.last_error = ""

    def taken(self) -> None:
        with self._lock:
            self._last_taken = self._clock()
            self.failed_in_a_row = 0
            self.last_error = ""

    def failed(self, error: BaseException) -> None:
        with self._lock:
            self.failed_in_a_row += 1
            self.last_error = type(error).__name__  # never its text: health is read without a session

    def refused_for(self) -> Optional[float]:
        """Seconds since the store last took a write, when it takes none; None while it does."""
        with self._lock:
            seconds = self._clock() - self._last_taken
            stuck = self.failed_in_a_row >= FAILURES_IN_A_ROW and seconds >= SECONDS_WITHOUT_ONE
            return seconds if stuck else None


#: The one store of this process.
store_writes = StoreWrites()

__all__ = ["FAILURES_IN_A_ROW", "SECONDS_WITHOUT_ONE", "StoreWrites", "store_writes"]
