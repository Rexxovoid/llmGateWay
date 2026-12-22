"""Multi-strategy upstream model router with EWMA latency tracking and failover."""

from __future__ import annotations

import socket
import threading

import httpx

from llmgateway.config import ProviderConfig, RoutingConfig
from llmgateway.resilience.circuit_breaker import CircuitBreakerRegistry

_TRANSIENT_EXCEPTIONS: tuple[type[BaseException], ...] = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.RemoteProtocolError,
    TimeoutError,
    ConnectionError,
    socket.gaierror,
    socket.herror,
)


class ModelRouter:
    """Selects and orders candidate upstream providers for a requested model.

    Supports ``priority_failover``, smooth ``weighted_round_robin``, and EWMA
    ``least_latency`` strategies with automatic circuit-breaker filtering.
    """

    def __init__(
        self,
        providers: list[ProviderConfig],
        routing: RoutingConfig,
        breakers: CircuitBreakerRegistry,
    ) -> None:
        self.providers: list[ProviderConfig] = list(providers)
        self.routing = routing
        self.breakers = breakers

        self._providers_by_name: dict[str, ProviderConfig] = {p.name: p for p in self.providers}
        self._ewma_latency: dict[str, float] = {}
        self._rr_weights: dict[str, int] = {p.name: 0 for p in self.providers}
        self._lock = threading.Lock()

    def record_latency(self, provider_name: str, latency_ms: float) -> None:
        """Update per-provider EWMA latency with a new observation in milliseconds."""
        sample = max(0.0, float(latency_ms))
        alpha = self.routing.ewma_alpha
        with self._lock:
            previous = self._ewma_latency.get(provider_name)
            if previous is None:
                self._ewma_latency[provider_name] = sample
            else:
                self._ewma_latency[provider_name] = alpha * sample + (1.0 - alpha) * previous

    def get_ewma_latency(self, provider_name: str) -> float:
        """Return the current EWMA latency in milliseconds (0.0 if unmeasured)."""
        with self._lock:
            return self._ewma_latency.get(provider_name, 0.0)

    def select_candidates(
        self,
        requested_model: str,
        *,
        exclude: set[str] | None = None,
    ) -> list[ProviderConfig]:
        """Return ordered fallback candidate providers capped at ``routing.max_attempts``."""
        if requested_model in self.routing.model_routes:
            base: list[ProviderConfig] = []
            seen: set[str] = set()
            for name in self.routing.model_routes[requested_model]:
                provider = self._providers_by_name.get(name)
                if provider is not None and name not in seen:
                    base.append(provider)
                    seen.add(name)
        else:
            base = list(self.providers)

        excluded = exclude or set()
        eligible: list[ProviderConfig] = [
            p
            for p in base
            if p.enabled and p.name not in excluded and self.breakers.allow(p.name)
        ]
        if not eligible:
            return []

        strategy = self.routing.strategy
        if strategy == "priority_failover":
            ordered = sorted(eligible, key=lambda p: p.priority)
        elif strategy == "weighted_round_robin":
            ordered = self._order_weighted_round_robin(eligible)
        elif strategy == "least_latency":
            with self._lock:
                latencies = {p.name: self._ewma_latency.get(p.name, 0.0) for p in eligible}
            ordered = sorted(eligible, key=lambda p: (latencies[p.name], p.priority))
        else:
            ordered = sorted(eligible, key=lambda p: p.priority)

        return ordered[: self.routing.max_attempts]

    def _order_weighted_round_robin(
        self,
        eligible: list[ProviderConfig],
    ) -> list[ProviderConfig]:
        """Select primary via Nginx smooth weighted round-robin; append fallbacks."""
        with self._lock:
            if not eligible:
                return []
            total_weight = sum(p.weight for p in eligible)
            best_provider = eligible[0]
            best_weight = self._rr_weights.get(best_provider.name, 0) + best_provider.weight
            self._rr_weights[best_provider.name] = best_weight

            for provider in eligible[1:]:
                updated = self._rr_weights.get(provider.name, 0) + provider.weight
                self._rr_weights[provider.name] = updated
                if updated > best_weight:
                    best_provider = provider
                    best_weight = updated

            self._rr_weights[best_provider.name] -= total_weight

            fallbacks = [p for p in eligible if p.name != best_provider.name]
            fallbacks.sort(key=lambda p: (-self._rr_weights.get(p.name, 0), p.priority))
            return [best_provider, *fallbacks]

    def should_retry(self, status_code: int | None, exc: Exception | None = None) -> bool:
        """Return True when status code or exception warrants retrying another candidate."""
        if status_code is not None and status_code in self.routing.retry_on_statuses:
            return True
        if exc is None:
            return False
        if isinstance(exc, _TRANSIENT_EXCEPTIONS):
            return True
        if isinstance(exc, httpx.HTTPStatusError):
            return exc.response.status_code in self.routing.retry_on_statuses
        return False
