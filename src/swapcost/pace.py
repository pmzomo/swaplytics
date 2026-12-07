"""One shared speed limit for calls to a server, so free plans and public servers are not overloaded."""
import threading
import time
from collections.abc import Callable


class Pace:
    """Lets one call start every 1/per_second seconds, across all threads. When a server says "slow down", everyone
    waits, including calls that already had a turn and were sleeping until it."""

    def __init__(self, per_second: float, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        if per_second <= 0:
            raise ValueError('per_second must be above zero')
        self.gap, self.sleep, self.clock = 1 / per_second, sleep, clock
        self._lock = threading.Lock()
        self._next = 0.0  # when the next turn starts: one gap after the last
        self._rest = 0.0  # until when the server asked everyone to wait

    def wait(self, until: float | None = None) -> bool:
        """Wait for this call's turn, and keep it. With `until`, a turn that would only start then or later is not
        taken: nobody waits longer, and the answer is False. The turn is found and kept under one lock, so another
        thread cannot move it in between. And a rest asked for while this call slept until its turn (another call
        heard "slow down") holds this call too: it wakes, sees the rest, and takes a new turn after it."""
        while True:
            with self._lock:
                now = self.clock()
                start = max(now, self._next, self._rest)
                if until is not None and start >= until:
                    return False
                self._next = start + self.gap
            if start > now:
                self.sleep(start - now)
            with self._lock:
                if self._rest <= self.clock():
                    return True

    def next_free(self) -> float:
        with self._lock:
            return max(self._next, self._rest)

    def pause(self, seconds: float) -> None:
        with self._lock:
            self._rest = max(self._rest, self.clock() + seconds)
