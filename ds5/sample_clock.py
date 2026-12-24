"""Monotonic in-process sample clock shared by engine, mixer and scheduler.

The clock counts audio/haptic samples at the engine rate.  It is intentionally
tiny and dependency-free (standard library only, no wall-clock reads): tests
can drive it deterministically and the audio thread can advance it without
ever consulting system time.
"""
from __future__ import annotations

import threading


class SampleClock:
    """A thread-safe, monotonic sample-position counter.

    ``position`` starts at zero and only moves forward via :meth:`advance`.
    The clock holds no mutable reset: the engine creates a fresh instance for
    each engine start (not per audio generation) instead of rewinding a shared
    one.
    """

    def __init__(self, rate: int):
        if isinstance(rate, bool) or not isinstance(rate, int) or rate <= 0:
            raise ValueError('rate must be a positive integer')
        self._rate = int(rate)
        self._position = 0
        self._lock = threading.Lock()

    @property
    def rate(self) -> int:
        return self._rate

    @property
    def position(self) -> int:
        with self._lock:
            return int(self._position)

    def advance(self, n: int) -> int:
        """Advance by ``n`` samples (``n >= 0``) and return the new position."""
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            raise ValueError('n must be a non-negative integer')
        with self._lock:
            if n:
                self._position += int(n)
            return int(self._position)


__all__ = ['SampleClock']
