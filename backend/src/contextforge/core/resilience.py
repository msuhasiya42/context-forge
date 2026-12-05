"""Bounded retries with exponential backoff and jitter, behind a circuit breaker per dependency.

Only transient failures are retried (a timeout, a dropped connection, HTTP 429 or 5xx), and only
for calls that are safe to repeat: the connected-app tools research is offered are read-only.
A wait never runs past the caller's deadline, so a retry cannot hold a task past its own.

The breaker stops every caller from hammering a dependency that is down: after
``failure_threshold`` transient failures in a row it opens and calls fail at once; after
``open_seconds`` one trial call goes through (half-open), and its outcome closes or reopens it.
State is per process. Several worker processes would each keep their own; sharing it would need
a store such as DynamoDB.
"""

import logging
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

logger = logging.getLogger(__name__)


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitOpen(Exception):
    """The dependency's circuit is open: the call was not made."""

    def __init__(self, key: str, retry_in_seconds: float) -> None:
        self.key, self.retry_in_seconds = key, retry_in_seconds
        super().__init__(f"{key} circuit is open; next trial in {retry_in_seconds:.0f}s")


@dataclass(frozen=True)
class RetryPolicy:
    """Wait ``delays[n]`` seconds before retry n+1, plus up to ``jitter_fraction`` of it at
    random, so callers that failed together do not all retry in the same second."""

    delays: tuple[float, ...] = (5.0, 15.0, 30.0)
    jitter_fraction: float = 0.4

    def wait_seconds(self, retry: int, rng: random.Random) -> float:
        base = self.delays[retry]
        return base + rng.uniform(0, base * self.jitter_fraction)


class CircuitBreaker:
    """One dependency's breaker; thread-safe."""

    def __init__(
        self,
        key: str,
        *,
        failure_threshold: int = 4,
        open_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.key = key
        self._threshold, self._open_seconds, self._clock = failure_threshold, open_seconds, clock
        self._state = CircuitState.CLOSED
        self._failures = 0
        self._opened_at = 0.0
        self._trial_in_flight = False
        self._lock = threading.Lock()

    @property
    def state(self) -> CircuitState:
        with self._lock:
            return self._state

    def before_call(self) -> None:
        """Raise ``CircuitOpen`` unless a call may go through now."""
        with self._lock:
            if self._state == CircuitState.CLOSED:
                return
            remaining = self._opened_at + self._open_seconds - self._clock()
            if self._state == CircuitState.OPEN and remaining > 0:
                raise CircuitOpen(self.key, remaining)
            if self._state == CircuitState.HALF_OPEN and self._trial_in_flight:
                raise CircuitOpen(self.key, 0)
            # Open long enough: this call is the one trial.
            self._state, self._trial_in_flight = CircuitState.HALF_OPEN, True
            logger.info("circuit %s half-open: one trial call", self.key)

    def record_success(self) -> None:
        with self._lock:
            if self._state != CircuitState.CLOSED:
                logger.info("circuit %s closed", self.key)
            self._state, self._failures, self._trial_in_flight = CircuitState.CLOSED, 0, False

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._state == CircuitState.HALF_OPEN or self._failures >= self._threshold:
                if self._state != CircuitState.OPEN:
                    logger.warning(
                        "circuit %s opened for %.0fs after %d failures",
                        self.key,
                        self._open_seconds,
                        self._failures,
                    )
                self._state, self._opened_at = CircuitState.OPEN, self._clock()
                self._trial_in_flight = False


class ResilientCalls:
    """Runs calls to named dependencies with ``policy``'s retries behind one breaker each."""

    def __init__(
        self,
        policy: RetryPolicy | None = None,
        *,
        failure_threshold: int = 4,
        open_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self.policy = policy or RetryPolicy()
        self._threshold, self._open_seconds = failure_threshold, open_seconds
        self._clock, self._sleep = clock, sleep
        self._rng = rng or random.Random()
        self._breakers: dict[str, CircuitBreaker] = {}
        self._lock = threading.Lock()

    def breaker(self, key: str) -> CircuitBreaker:
        with self._lock:
            if key not in self._breakers:
                self._breakers[key] = CircuitBreaker(
                    key,
                    failure_threshold=self._threshold,
                    open_seconds=self._open_seconds,
                    clock=self._clock,
                )
            return self._breakers[key]

    def call[T](
        self,
        key: str,
        operation: Callable[[], T],
        *,
        is_transient: Callable[[Exception], bool],
        retry_after: Callable[[Exception], float | None] = lambda _: None,
        deadline: float | None = None,
    ) -> T:
        """``operation``'s result. A transient failure is retried after the policy's wait (or
        the server's Retry-After, when longer) while retries remain, the wait ends before
        ``deadline`` and the breaker stays closed; the last failure is raised. Any other
        failure is raised at once and counts as the dependency answering. ``CircuitOpen`` when
        the breaker refuses a call."""
        breaker = self.breaker(key)
        retry = 0
        while True:
            breaker.before_call()
            try:
                result = operation()
            except Exception as exc:
                if not is_transient(exc):
                    breaker.record_success()  # it answered; the failure is the request's
                    raise
                breaker.record_failure()
                # An open circuit refuses the retry anyway; do not sleep first.
                if retry >= len(self.policy.delays) or breaker.state == CircuitState.OPEN:
                    raise
                wait = max(self.policy.wait_seconds(retry, self._rng), retry_after(exc) or 0.0)
                if deadline is not None and self._clock() + wait >= deadline:
                    logger.warning("%s failed; no retry, the wait would pass the deadline", key)
                    raise
                retry += 1
                logger.warning(
                    "%s failed (%s); retry %d of %d in %.1fs",
                    key,
                    type(exc).__name__,
                    retry,
                    len(self.policy.delays),
                    wait,
                )
                self._sleep(wait)
                continue
            breaker.record_success()
            return result
