"""Run-local change notification. The producers' queues remain authoritative."""
import threading
import time


class RunWakeup:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._condition = threading.Condition()
        self._generation = 0

    def generation(self) -> int:
        with self._condition:
            return self._generation

    def notify(self) -> None:
        with self._condition:
            self._generation += 1
            self._condition.notify_all()

    def wait_until_changed(self, observed: int, deadline: float | None = None) -> bool:
        """Wait for a newer generation or an absolute monotonic deadline."""
        with self._condition:
            while self._generation == observed:
                remaining = None if deadline is None else deadline - self._clock()
                if remaining is not None and remaining <= 0:
                    return False
                self._condition.wait(remaining)
            return True
