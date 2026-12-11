"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. The starter version runs, but it is naive on purpose:
no retry, no circuit breaker, no per-tenant limit, no load shedding. Measure
it first (`make baseline`, `make chaos`), then improve one hook at a time and
measure again. Keep every change you can justify with a number.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small", # e.g. "fallback-small"; None = no fallback
    "max_attempts": 3,               # total tries per model (1 = no retry)
    "request_timeout_s": 10.0,       # per provider call
    "max_inflight": 12,              # gateway concurrency cap (C)
    "tenant_rate_per_s": 6.0,        # token-bucket refill per tenant, requests/s (C)
    "tenant_burst": 10,              # token-bucket capacity per tenant (C)
    "breaker_failure_threshold": 5,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 2.0,          # how long the breaker stays open (B)
}


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    `retry_after_s` is the provider's `retry-after` header when it sent a 429,
    else None. Uses exponential backoff with full jitter, honours retry-after,
    and caps the delay so a retry never blows the TTFT SLO on its own.
    """
    cap_s = 0.4
    if retry_after_s is not None:
        return min(max(0.0, retry_after_s), cap_s)
    base_s = 0.05
    exp_s = base_s * (2 ** max(0, attempt - 1))
    return rng.uniform(0.0, min(cap_s, exp_s))


def is_retryable(status: int) -> bool:
    """Which provider statuses are worth retrying?"""
    return status == 429 or 500 <= status < 600


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """closed -> open after N consecutive failures -> half-open after
    `reset_s` (let one probe through) -> closed on success / open on failure."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at = 0.0
        self._half_open_in_flight = False

    def allow(self) -> bool:
        with self._lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if time.monotonic() - self._opened_at >= self.reset_s:
                    self.state = "half-open"
                    self._half_open_in_flight = True
                    return True
                return False
            # half-open: allow only one probe at a time
            if not self._half_open_in_flight:
                self._half_open_in_flight = True
                return True
            return False

    def record(self, success: bool) -> None:
        with self._lock:
            if success:
                self.state = "closed"
                self._failures = 0
                self._half_open_in_flight = False
                return
            if self.state == "half-open":
                self.state = "open"
                self._opened_at = time.monotonic()
                self._half_open_in_flight = False
                return
            self._failures += 1
            if self._failures >= self.failure_threshold:
                self.state = "open"
                self._opened_at = time.monotonic()


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Requests-per-second limit for one tenant. Refills `rate_per_s` tokens
    per second up to `burst`; takes one per request; thread-safe."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.lock = threading.Lock()
        self._tokens = float(burst)
        self._last = now()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            elapsed = max(0.0, t - self._last)
            self._tokens = min(float(self.burst), self._tokens + elapsed * self.rate_per_s)
            self._last = t
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Called before a request is admitted. Return True to answer 503 now
    (fast failure) instead of queueing a request that will miss the SLO anyway."""
    if inflight >= CONFIG["max_inflight"]:
        return True
    if recent_p95_ttft_ms is not None and recent_p95_ttft_ms > 800.0:
        return True
    return False


def now() -> float:
    return time.monotonic()
