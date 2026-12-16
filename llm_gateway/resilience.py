"""Circuit breaker (per provider) and retry budget (gateway-wide)."""

from __future__ import annotations

CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"
STATE_VALUE = {CLOSED: 0, HALF_OPEN: 1, OPEN: 2}


class CircuitBreaker:
    """Opens after `failure_threshold` consecutive retryable failures. While
    open, the provider is skipped without a network call. After `cooldown_s`
    a single probe request is let through (half-open): success closes the
    breaker, failure re-opens it for another cooldown."""

    def __init__(self, name: str, clock, failure_threshold: int = 5, cooldown_s: float = 30.0) -> None:
        self.name = name
        self.clock = clock
        self.failure_threshold = failure_threshold
        self.cooldown_s = cooldown_s
        self._state = CLOSED
        self._failures = 0
        self._opened_at = 0.0
        self._probe_in_flight = False
        self.times_opened = 0

    @property
    def state(self) -> str:
        if self._state == OPEN and self.clock.monotonic() - self._opened_at >= self.cooldown_s:
            return HALF_OPEN
        return self._state

    def allow(self) -> bool:
        state = self.state
        if state == CLOSED:
            return True
        if state == HALF_OPEN and not self._probe_in_flight:
            self._state = HALF_OPEN
            self._probe_in_flight = True
            return True
        return False

    def record_success(self) -> None:
        self._state = CLOSED
        self._failures = 0
        self._probe_in_flight = False

    def record_failure(self) -> None:
        self._probe_in_flight = False
        if self._state == HALF_OPEN:
            self._trip()
            return
        self._failures += 1
        if self._failures >= self.failure_threshold and self._state == CLOSED:
            self._trip()

    def release(self) -> None:
        """Call when an allowed attempt ended without a verdict on provider health
        (e.g. a non-retryable client error)."""
        if self._state == HALF_OPEN:
            self._probe_in_flight = False

    def _trip(self) -> None:
        self._state = OPEN
        self._opened_at = self.clock.monotonic()
        self._failures = 0
        self.times_opened += 1


class RetryBudget:
    """Token bucket that caps retries to a fraction of traffic. Every request
    deposits `ratio` tokens (up to `capacity`); every retry spends one. When
    the bucket is empty, a failed attempt is returned to the caller instead of
    retried, so a sick provider cannot turn into a retry storm."""

    def __init__(self, ratio: float = 0.2, capacity: float = 20.0) -> None:
        self.ratio = ratio
        self.capacity = capacity
        self.tokens = capacity
        self.denied = 0

    def deposit(self) -> None:
        self.tokens = min(self.capacity, self.tokens + self.ratio)

    def try_spend(self) -> bool:
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        self.denied += 1
        return False
