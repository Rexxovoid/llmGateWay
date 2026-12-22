"""Three-state per-provider circuit breaker and registry."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from llmgateway.config import CircuitBreakerConfig, ProviderConfig
from llmgateway.models import CircuitState, ProviderKind, ProviderStatusSnapshot


class CircuitBreaker:
    """Three-state circuit breaker (closed -> open -> half_open -> closed).

    Thread-safe and deterministic when injected with a custom monotonic ``clock``.
    """

    def __init__(
        self,
        name: str,
        config: CircuitBreakerConfig,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.name = name
        self.config = config
        self._clock: Callable[[], float] = clock or time.monotonic
        self._lock = threading.Lock()

        self._state: CircuitState = "closed"
        self._consecutive_failures: int = 0
        self._total_requests: int = 0
        self._total_failures: int = 0
        self._last_error: str | None = None
        self._opened_at: float | None = None
        self._half_open_calls: int = 0
        self._half_open_successes: int = 0

    @property
    def state(self) -> CircuitState:
        """Return the current circuit state."""
        with self._lock:
            return self._state

    @property
    def consecutive_failures(self) -> int:
        """Return the current count of consecutive failures."""
        with self._lock:
            return self._consecutive_failures

    @property
    def total_requests(self) -> int:
        """Return total recorded requests (successes + failures)."""
        with self._lock:
            return self._total_requests

    @property
    def total_failures(self) -> int:
        """Return total recorded failures (including slow-call failures)."""
        with self._lock:
            return self._total_failures

    @property
    def last_error(self) -> str | None:
        """Return the last recorded error or trip reason, if any."""
        with self._lock:
            return self._last_error

    def allow_request(self) -> bool:
        """Decide whether a request may be dispatched to this provider."""
        with self._lock:
            if not self.config.enabled:
                return True

            if self._state == "closed":
                return True

            if self._state == "open":
                if (
                    self._opened_at is not None
                    and (self._clock() - self._opened_at) >= self.config.recovery_timeout_seconds
                ):
                    self._state = "half_open"
                    self._half_open_calls = 1
                    self._half_open_successes = 0
                    return True
                return False

            # half_open: allow up to half_open_max_calls concurrent/sequential probes.
            if self._half_open_calls < self.config.half_open_max_calls:
                self._half_open_calls += 1
                return True
            return False

    def record_success(self, latency_ms: float | None = None) -> None:
        """Record a successful provider call, or trip on slow-call threshold violation."""
        with self._lock:
            if (
                self.config.enabled
                and self.config.slow_call_threshold_ms is not None
                and latency_ms is not None
                and latency_ms > self.config.slow_call_threshold_ms
            ):
                self._record_failure_locked(
                    f"slow_call:{latency_ms:.1f}ms>{self.config.slow_call_threshold_ms:.1f}ms"
                )
                return

            self._total_requests += 1
            if not self.config.enabled:
                self._consecutive_failures = 0
                return

            if self._state == "closed":
                self._consecutive_failures = 0
            elif self._state == "half_open":
                self._half_open_successes += 1
                if self._half_open_successes >= self.config.half_open_max_calls:
                    self._state = "closed"
                    self._consecutive_failures = 0
                    self._opened_at = None
                    self._half_open_calls = 0
                    self._half_open_successes = 0

    def record_failure(self, error: str | None = None) -> None:
        """Record a provider failure and transition state according to thresholds."""
        with self._lock:
            self._record_failure_locked(error)

    def _record_failure_locked(self, error: str | None = None) -> None:
        self._total_requests += 1
        self._total_failures += 1
        if error is not None:
            self._last_error = error

        if not self.config.enabled:
            return

        self._consecutive_failures += 1

        if self._state == "half_open":
            self._state = "open"
            self._opened_at = self._clock()
            self._half_open_calls = 0
            self._half_open_successes = 0
        elif self._state == "closed":
            if self._consecutive_failures >= self.config.failure_threshold:
                self._state = "open"
                self._opened_at = self._clock()
                self._half_open_calls = 0
                self._half_open_successes = 0
        elif self._opened_at is None:
            self._opened_at = self._clock()

    def force_open(self, reason: str = "manual_trip") -> None:
        """Manually trip the circuit breaker open for one recovery window."""
        with self._lock:
            if not self.config.enabled:
                return
            self._state = "open"
            self._opened_at = self._clock()
            self._last_error = reason
            self._half_open_calls = 0
            self._half_open_successes = 0

    def reset(self) -> None:
        """Reset the circuit breaker back to closed, clearing failure streak and error."""
        with self._lock:
            self._state = "closed"
            self._consecutive_failures = 0
            self._opened_at = None
            self._half_open_calls = 0
            self._half_open_successes = 0
            self._last_error = None

    def cooldown_remaining(self) -> float:
        """Return remaining seconds before an open circuit allows a half-open probe."""
        with self._lock:
            return self._cooldown_remaining_locked()

    def _cooldown_remaining_locked(self) -> float:
        if not self.config.enabled or self._state != "open" or self._opened_at is None:
            return 0.0
        elapsed = max(0.0, self._clock() - self._opened_at)
        return max(0.0, self.config.recovery_timeout_seconds - elapsed)

    def snapshot(
        self,
        kind: ProviderKind,
        enabled: bool = True,
        priority: int = 1,
        weight: int = 100,
        ewma_latency_ms: float = 0.0,
    ) -> ProviderStatusSnapshot:
        """Build a live ProviderStatusSnapshot for dashboards and admin APIs."""
        with self._lock:
            return ProviderStatusSnapshot(
                name=self.name,
                kind=kind,
                enabled=enabled,
                priority=priority,
                weight=weight,
                circuit_state=self._state,
                consecutive_failures=self._consecutive_failures,
                total_requests=self._total_requests,
                total_failures=self._total_failures,
                ewma_latency_ms=float(ewma_latency_ms),
                last_error=self._last_error,
                cooldown_remaining_seconds=float(self._cooldown_remaining_locked()),
            )


class CircuitBreakerRegistry:
    """Registry managing one CircuitBreaker instance per configured provider."""

    def __init__(
        self,
        providers: list[ProviderConfig],
        config: CircuitBreakerConfig,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._config = config
        self._clock = clock
        self._lock = threading.Lock()
        self._breakers: dict[str, CircuitBreaker] = {
            provider.name: CircuitBreaker(provider.name, config, clock=clock)
            for provider in providers
        }

    def get(self, name: str) -> CircuitBreaker:
        """Return the CircuitBreaker for ``name``, raising KeyError if unknown."""
        with self._lock:
            if name not in self._breakers:
                raise KeyError(f"Unknown provider circuit breaker: {name!r}")
            return self._breakers[name]

    def allow(self, name: str) -> bool:
        """Return whether requests to provider ``name`` are currently allowed."""
        return self.get(name).allow_request()

    def record_success(self, name: str, latency_ms: float | None = None) -> None:
        """Record a successful call for provider ``name``."""
        self.get(name).record_success(latency_ms=latency_ms)

    def record_failure(self, name: str, error: str | None = None) -> None:
        """Record a failed call for provider ``name``."""
        self.get(name).record_failure(error=error)

    def force_open(self, name: str, reason: str = "manual_trip") -> None:
        """Manually trip provider ``name`` open."""
        self.get(name).force_open(reason=reason)

    def reset(self, name: str) -> None:
        """Reset provider ``name`` back to closed."""
        self.get(name).reset()

    def all_snapshots(
        self,
        providers: list[ProviderConfig],
        latency_fn: Callable[[str], float] | None = None,
    ) -> list[ProviderStatusSnapshot]:
        """Collect ProviderStatusSnapshot objects for all given providers."""
        snapshots: list[ProviderStatusSnapshot] = []
        for provider in providers:
            breaker = self.get(provider.name)
            ewma = latency_fn(provider.name) if latency_fn is not None else 0.0
            snapshots.append(
                breaker.snapshot(
                    kind=provider.kind,
                    enabled=provider.enabled,
                    priority=provider.priority,
                    weight=provider.weight,
                    ewma_latency_ms=ewma,
                )
            )
        return snapshots
