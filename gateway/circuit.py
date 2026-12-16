"""Per-target circuit breaker: stop sending traffic to an upstream that keeps failing.

closed     -> requests flow; consecutive failures are counted.
open       -> after `threshold` consecutive failures, the target is skipped for `cooldown_s`.
half_open  -> after the cooldown, exactly one probe request is let through. Success closes the circuit,
              failure re-opens it for another cooldown.

State is per gateway process (like Envoy's outlier detection): each replica learns on its own.
"""
from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass
class _State:
    failures: int = 0
    opened_at: float | None = None
    probing: bool = False


class CircuitBreaker:
    def __init__(self, threshold: int = 3, cooldown_s: float = 30.0, clock=time.monotonic):
        self.threshold = threshold
        self.cooldown_s = cooldown_s
        self._clock = clock
        self._states: dict[str, _State] = {}

    def _get(self, key: str) -> _State:
        return self._states.setdefault(key, _State())

    def state(self, key: str) -> str:
        s = self._get(key)
        if s.opened_at is None:
            return "closed"
        return "half_open" if self._clock() - s.opened_at >= self.cooldown_s else "open"

    def allow(self, key: str) -> bool:
        s = self._get(key)
        st = self.state(key)
        if st == "closed":
            return True
        if st == "half_open" and not s.probing:
            s.probing = True
            return True
        return False

    def success(self, key: str) -> None:
        self._states[key] = _State()

    def failure(self, key: str) -> None:
        s = self._get(key)
        s.failures += 1
        if s.probing or s.failures >= self.threshold:
            s.opened_at = self._clock()
            s.probing = False

    def release(self, key: str) -> None:
        """A probe ended without a verdict (e.g. the client disconnected): let another probe through."""
        self._get(key).probing = False

    def snapshot(self) -> dict[str, str]:
        return {k: self.state(k) for k in self._states}
