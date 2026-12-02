"""One shared speed limit for calls to a server, so free plans and public servers are not overloaded."""
import threading
import time
from collections.abc import Callable


class Pace:
    """Lets one call start every 1/per_second seconds, across all threads. When a server says "slow down", everyone
    waits."""

    def __init__(self, per_second: float, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        if per_second <= 0:
            raise ValueError('per_second must be above zero')
        self.gap, self.sleep, self.clock = 1 / per_second, sleep, clock
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        with self._lock:
            now = self.clock()
            start = max(now, self._next)
            self._next = start + self.gap
        if start > now:
            self.sleep(start - now)

    def next_free(self) -> float:
        with self._lock:
            return self._next

    def pause(self, seconds: float) -> None:
        with self._lock:
            self._next = max(self._next, self.clock() + seconds)
