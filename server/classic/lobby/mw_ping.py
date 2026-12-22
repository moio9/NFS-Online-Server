"""Measure the MW lobby round trip using the existing ~png REF echo."""
from threading import Lock
from time import monotonic

UNKNOWN_PING = -1


class MWLobbyPing:
    """One outstanding echo per connection, independent of the client's clock."""

    def __init__(self, interval: float) -> None:
        self._interval = interval
        self._lock = Lock()
        self._reference = ""
        self._sent_at: float | None = None
        self._pending = False
        self._sample: tuple[float, int] | None = None

    def sent(self, reference: str) -> None:
        with self._lock:
            # REF has one-second resolution. A join sync can reuse the idle
            # heartbeat's REF. Neither echo is unambiguous in that case.
            self._pending = bool(reference) and reference != self._reference
            self._reference = reference
            self._sent_at = monotonic()

    def received(self, reference: str) -> None:
        with self._lock:
            if not self._pending or reference != self._reference or self._sent_at is None:
                return
            self._pending = False
            now = monotonic()
            elapsed = now - self._sent_at
            if 0 <= elapsed < self._interval:
                self._sample = now, max(1, round(elapsed * 1000))

    def due(self, now: float, connected_at: float) -> bool:
        with self._lock:
            # Get the first sample in the menu. REF only changes once per second.
            if self._sent_at is None:
                return now - connected_at >= 1.0
            return now - self._sent_at >= self._interval

    @property
    def milliseconds(self) -> int:
        with self._lock:
            # Allow one missed heartbeat before retiring the previous sample.
            if self._sample and monotonic() - self._sample[0] < 2 * self._interval:
                return self._sample[1]
            return UNKNOWN_PING

    def close(self) -> None:
        with self._lock:
            self._pending = False
            self._sample = None
