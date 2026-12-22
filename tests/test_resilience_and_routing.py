"""Deterministic unit tests for circuit breaker, rate limiter, and model router."""

from __future__ import annotations

import socket
from collections import Counter

import httpx
import pytest

from llmgateway.config import (
    AuthConfig,
    CircuitBreakerConfig,
    ProviderConfig,
    RoutingConfig,
    VirtualKeyConfig,
)
from llmgateway.resilience import (
    CircuitBreaker,
    CircuitBreakerRegistry,
    RateLimitDecision,
    RateLimiter,
)
from llmgateway.routing import ModelRouter


class FakeClock:
    """Deterministic controllable monotonic clock for tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def _provider(
    name: str,
    *,
    priority: int = 1,
    weight: int = 100,
    enabled: bool = True,
) -> ProviderConfig:
    return ProviderConfig(
        name=name,
        kind="mock_echo",
        enabled=enabled,
        priority=priority,
        weight=weight,
    )


# ---------------------------------------------------------------------------
# Circuit Breaker & Registry Tests
# ---------------------------------------------------------------------------


def test_circuit_breaker_disabled_always_allows_and_stays_closed() -> None:
    clock = FakeClock()
    cfg = CircuitBreakerConfig(
        enabled=False,
        failure_threshold=1,
        recovery_timeout_seconds=10.0,
        slow_call_threshold_ms=50.0,
    )
    cb = CircuitBreaker("p-disabled", cfg, clock=clock)

    for _ in range(5):
        cb.record_failure("boom")
    cb.record_success(latency_ms=500.0)
    cb.force_open("manual")

    assert cb.state == "closed"
    assert cb.allow_request() is True
    assert cb.cooldown_remaining() == 0.0
    assert cb.total_requests == 6
    assert cb.total_failures == 5


def test_circuit_breaker_closed_open_half_open_closed_sequential_and_concurrent() -> None:
    clock = FakeClock(start=100.0)
    cfg = CircuitBreakerConfig(
        enabled=True,
        failure_threshold=3,
        recovery_timeout_seconds=15.0,
        half_open_max_calls=2,
    )
    cb = CircuitBreaker("primary", cfg, clock=clock)

    assert cb.state == "closed"
    assert cb.allow_request() is True

    # Two failures followed by a success resets the consecutive failure streak.
    cb.record_failure("502")
    cb.record_failure("503")
    assert cb.state == "closed"
    assert cb.consecutive_failures == 2

    cb.record_success(latency_ms=12.0)
    assert cb.state == "closed"
    assert cb.consecutive_failures == 0

    # Three consecutive failures trip the circuit open.
    cb.record_failure("500-1")
    cb.record_failure("500-2")
    assert cb.state == "closed"
    cb.record_failure("500-3")

    assert cb.state == "open"
    assert cb.last_error == "500-3"
    assert cb.allow_request() is False
    assert cb.cooldown_remaining() == pytest.approx(15.0)

    # Halfway through cooldown, requests remain blocked.
    clock.advance(10.0)
    assert cb.allow_request() is False
    assert cb.cooldown_remaining() == pytest.approx(5.0)

    # Once recovery timeout elapses, circuit enters half_open and allows up to 2 probes.
    clock.advance(5.0)
    assert cb.cooldown_remaining() == 0.0
    assert cb.allow_request() is True
    assert cb.state == "half_open"
    # Second concurrent probe allowed; third blocked while half_open_max_calls == 2.
    assert cb.allow_request() is True
    assert cb.allow_request() is False

    # First probe succeeds -> still half_open until half_open_max_calls successes recorded.
    cb.record_success(latency_ms=10.0)
    assert cb.state == "half_open"

    # Second probe succeeds -> circuit cleanly closes.
    cb.record_success(latency_ms=11.0)
    assert cb.state == "closed"
    assert cb.consecutive_failures == 0
    assert cb.cooldown_remaining() == 0.0
    assert cb.allow_request() is True


def test_circuit_breaker_half_open_sequential_probes_and_second_probe_failure() -> None:
    clock = FakeClock(start=10.0)
    cfg = CircuitBreakerConfig(
        enabled=True,
        failure_threshold=1,
        recovery_timeout_seconds=5.0,
        half_open_max_calls=2,
    )
    cb = CircuitBreaker("seq-p", cfg, clock=clock)

    cb.record_failure("trip")
    assert cb.state == "open"

    # Sequential recovery: allow -> succeed (1/2) -> allow -> succeed (2/2 -> closed).
    clock.advance(5.0)
    assert cb.allow_request() is True
    assert cb.state == "half_open"
    cb.record_success(latency_ms=5.0)
    assert cb.state == "half_open"
    assert cb.allow_request() is True
    cb.record_success(latency_ms=6.0)
    assert cb.state == "closed"

    # Second cycle: 1st probe succeeds, 2nd probe fails -> immediately re-opens.
    cb.record_failure("trip-again")
    assert cb.state == "open"
    clock.advance(5.0)
    assert cb.allow_request() is True
    cb.record_success(latency_ms=5.0)
    assert cb.state == "half_open"
    assert cb.allow_request() is True
    cb.record_failure("second-probe-failed")
    assert cb.state == "open"
    assert cb.cooldown_remaining() == pytest.approx(5.0)


def test_circuit_breaker_half_open_single_call_and_reopen_on_failure() -> None:
    clock = FakeClock(start=50.0)
    cfg = CircuitBreakerConfig(
        enabled=True,
        failure_threshold=2,
        recovery_timeout_seconds=10.0,
        half_open_max_calls=1,
    )
    cb = CircuitBreaker("p1", cfg, clock=clock)

    cb.record_failure("err-1")
    cb.record_failure("err-2")
    assert cb.state == "open"

    clock.advance(10.0)
    assert cb.allow_request() is True
    assert cb.state == "half_open"
    assert cb.allow_request() is False  # max_calls == 1

    # Failure in half_open immediately re-opens with fresh recovery timer.
    clock.advance(2.0)
    cb.record_failure("probe-failed")
    assert cb.state == "open"
    assert cb.last_error == "probe-failed"
    assert cb.cooldown_remaining() == pytest.approx(10.0)
    assert cb.allow_request() is False

    # After another full cooldown, single successful probe closes circuit.
    clock.advance(10.0)
    assert cb.allow_request() is True
    assert cb.state == "half_open"
    cb.record_success(latency_ms=8.0)
    assert cb.state == "closed"
    assert cb.allow_request() is True


def test_circuit_breaker_slow_call_tripping() -> None:
    clock = FakeClock()
    cfg = CircuitBreakerConfig(
        enabled=True,
        failure_threshold=2,
        recovery_timeout_seconds=20.0,
        half_open_max_calls=1,
        slow_call_threshold_ms=100.0,
    )
    cb = CircuitBreaker("slow-p", cfg, clock=clock)

    # Exact threshold is not considered slow.
    cb.record_success(latency_ms=100.0)
    assert cb.consecutive_failures == 0
    assert cb.state == "closed"

    # Strictly above threshold counts as failure.
    cb.record_success(latency_ms=150.0)
    assert cb.consecutive_failures == 1
    assert cb.total_failures == 1
    assert cb.state == "closed"

    cb.record_success(latency_ms=250.0)
    assert cb.state == "open"
    assert cb.total_failures == 2
    assert cb.last_error is not None
    assert "slow_call" in cb.last_error

    # Slow call during half_open probe immediately re-opens circuit.
    clock.advance(20.0)
    assert cb.allow_request() is True
    assert cb.state == "half_open"
    cb.record_success(latency_ms=101.0)
    assert cb.state == "open"


def test_circuit_breaker_manual_force_open_reset_and_registry_snapshots() -> None:
    clock = FakeClock(start=200.0)
    providers = [
        _provider("p1", priority=1, weight=80),
        _provider("p2", priority=2, weight=20),
    ]
    cfg = CircuitBreakerConfig(
        enabled=True,
        failure_threshold=3,
        recovery_timeout_seconds=30.0,
        half_open_max_calls=2,
    )
    registry = CircuitBreakerRegistry(providers, cfg, clock=clock)

    with pytest.raises(KeyError):
        registry.get("nonexistent")

    registry.record_success("p1", latency_ms=25.0)
    registry.force_open("p2", reason="operator_maintenance")

    assert registry.allow("p1") is True
    assert registry.allow("p2") is False

    clock.advance(12.0)
    snapshots = registry.all_snapshots(
        providers,
        latency_fn=lambda name: 25.0 if name == "p1" else 0.0,
    )
    assert len(snapshots) == 2

    snap1, snap2 = snapshots
    assert snap1.name == "p1"
    assert snap1.circuit_state == "closed"
    assert snap1.total_requests == 1
    assert snap1.total_failures == 0
    assert snap1.ewma_latency_ms == pytest.approx(25.0)
    assert snap1.cooldown_remaining_seconds == 0.0

    assert snap2.name == "p2"
    assert snap2.circuit_state == "open"
    assert snap2.last_error == "operator_maintenance"
    assert snap2.cooldown_remaining_seconds == pytest.approx(18.0)

    # Reset restores p2 immediately.
    registry.reset("p2")
    assert registry.allow("p2") is True
    snap2_after = registry.get("p2").snapshot(
        kind="mock_echo",
        enabled=True,
        priority=2,
        weight=20,
        ewma_latency_ms=0.0,
    )
    assert snap2_after.circuit_state == "closed"
    assert snap2_after.last_error is None
    assert snap2_after.cooldown_remaining_seconds == 0.0


# ---------------------------------------------------------------------------
# Rate Limiter Tests
# ---------------------------------------------------------------------------


def test_rate_limiter_rpm_enforcement_and_refill() -> None:
    clock = FakeClock(start=0.0)
    limiter = RateLimiter(AuthConfig(), clock=clock)

    # 60 RPM => 1.0 req/sec; burst capacity = 2 when rpm_limit=2 (refill = 2/60 = 1/30 req/s)
    d1 = limiter.check_and_consume(
        "k-rpm",
        estimated_tokens=10,
        rpm_limit=2,
        tpm_limit=10000,
        daily_budget_usd=10.0,
    )
    d2 = limiter.check_and_consume(
        "k-rpm",
        estimated_tokens=10,
        rpm_limit=2,
        tpm_limit=10000,
        daily_budget_usd=10.0,
    )
    d3 = limiter.check_and_consume(
        "k-rpm",
        estimated_tokens=10,
        rpm_limit=2,
        tpm_limit=10000,
        daily_budget_usd=10.0,
    )

    assert isinstance(d1, RateLimitDecision)
    assert d1.allowed is True
    assert d1.remaining_rpm == 1
    assert d2.allowed is True
    assert d2.remaining_rpm == 0
    assert d3.allowed is False
    assert d3.reason == "rpm_exceeded"
    assert d3.retry_after_seconds == pytest.approx(30.0)

    # Advance halfway -> still rejected with 15s remaining.
    clock.advance(15.0)
    d4 = limiter.check_and_consume(
        "k-rpm",
        estimated_tokens=10,
        rpm_limit=2,
        tpm_limit=10000,
        daily_budget_usd=10.0,
    )
    assert d4.allowed is False
    assert d4.reason == "rpm_exceeded"
    assert d4.retry_after_seconds == pytest.approx(15.0)

    # Advance exact retry_after_seconds -> succeeds cleanly.
    clock.advance(d4.retry_after_seconds)
    d5 = limiter.check_and_consume(
        "k-rpm",
        estimated_tokens=10,
        rpm_limit=2,
        tpm_limit=10000,
        daily_budget_usd=10.0,
    )
    assert d5.allowed is True


def test_rate_limiter_tpm_enforcement_and_atomic_non_consumption() -> None:
    clock = FakeClock(start=500.0)
    limiter = RateLimiter(AuthConfig(), clock=clock)

    # rpm_limit=2, tpm_limit=600 (10 tok/sec).
    ok = limiter.check_and_consume(
        "k-atomic",
        estimated_tokens=550,
        rpm_limit=2,
        tpm_limit=600,
        daily_budget_usd=10.0,
    )
    assert ok.allowed is True
    assert ok.remaining_rpm == 1
    assert ok.remaining_tpm == 50

    # Request needing 100 tokens fails TPM (deficit = 50 -> retry_after = 5.0s).
    # Crucially, RPM token MUST NOT be consumed by this rejected request!
    rejected = limiter.check_and_consume(
        "k-atomic",
        estimated_tokens=100,
        rpm_limit=2,
        tpm_limit=600,
        daily_budget_usd=10.0,
    )
    assert rejected.allowed is False
    assert rejected.reason == "tpm_exceeded"
    assert rejected.retry_after_seconds == pytest.approx(5.0)
    assert rejected.remaining_rpm == 1
    assert rejected.remaining_tpm == 50

    # A smaller request (40 tokens) succeeds immediately because RPM was preserved!
    small_ok = limiter.check_and_consume(
        "k-atomic",
        estimated_tokens=40,
        rpm_limit=2,
        tpm_limit=600,
        daily_budget_usd=10.0,
    )
    assert small_ok.allowed is True
    assert small_ok.remaining_rpm == 0
    assert small_ok.remaining_tpm == 10

    # RPM-exhausted rejection MUST NOT consume remaining TPM tokens.
    rpm_rejected = limiter.check_and_consume(
        "k-atomic",
        estimated_tokens=10,
        rpm_limit=2,
        tpm_limit=600,
        daily_budget_usd=10.0,
    )
    assert rpm_rejected.allowed is False
    assert rpm_rejected.reason == "rpm_exceeded"
    assert rpm_rejected.remaining_tpm == 10


def test_rate_limiter_token_reconciliation_refund_and_debt() -> None:
    clock = FakeClock(start=0.0)
    limiter = RateLimiter(AuthConfig(), clock=clock)

    # Estimate 500 of 1000 TPM -> 500 remaining.
    d1 = limiter.check_and_consume(
        "k-rec",
        estimated_tokens=500,
        rpm_limit=60,
        tpm_limit=1000,
        daily_budget_usd=10.0,
    )
    assert d1.allowed is True
    assert d1.remaining_tpm == 500

    # Overestimate: actual was only 200 -> refund 300 tokens (800 remaining).
    limiter.reconcile_usage(
        "k-rec",
        estimated_tokens=500,
        actual_tokens=200,
        cost_usd=0.02,
    )
    d2 = limiter.check_and_consume(
        "k-rec",
        estimated_tokens=750,
        rpm_limit=60,
        tpm_limit=1000,
        daily_budget_usd=10.0,
    )
    assert d2.allowed is True
    assert d2.remaining_tpm == 50

    # Underestimate: estimated 750, actual 900 -> delta +150 -> bucket enters -100 debt.
    limiter.reconcile_usage(
        "k-rec",
        estimated_tokens=750,
        actual_tokens=900,
        cost_usd=0.08,
    )
    assert limiter.daily_spend("k-rec") == pytest.approx(0.10)

    # Next request of 100 tokens needs 200 tokens refilled (at 1000/60 tok/s -> 12.0s).
    d3 = limiter.check_and_consume(
        "k-rec",
        estimated_tokens=100,
        rpm_limit=60,
        tpm_limit=1000,
        daily_budget_usd=10.0,
    )
    assert d3.allowed is False
    assert d3.reason == "tpm_exceeded"
    assert d3.remaining_tpm == 0
    assert d3.retry_after_seconds == pytest.approx(12.0)

    clock.advance(d3.retry_after_seconds)
    d4 = limiter.check_and_consume(
        "k-rec",
        estimated_tokens=100,
        rpm_limit=60,
        tpm_limit=1000,
        daily_budget_usd=10.0,
    )
    assert d4.allowed is True


def test_rate_limiter_daily_budget_and_24h_reset_and_key_isolation() -> None:
    clock = FakeClock(start=1000.0)
    auth = AuthConfig(
        keys=[
            VirtualKeyConfig(
                key_id="tenant-a",
                rpm_limit=10,
                tpm_limit=5000,
                daily_budget_usd=1.0,
            )
        ]
    )
    limiter = RateLimiter(auth, clock=clock)

    assert limiter.daily_spend("tenant-a") == 0.0

    first = limiter.check_and_consume(
        "tenant-a",
        estimated_tokens=100,
        rpm_limit=10,
        tpm_limit=5000,
        daily_budget_usd=1.0,
    )
    assert first.allowed is True
    assert first.budget_remaining_usd == pytest.approx(1.0)

    limiter.reconcile_usage("tenant-a", estimated_tokens=100, actual_tokens=100, cost_usd=1.0)
    assert limiter.daily_spend("tenant-a") == pytest.approx(1.0)

    # Exhausted budget rejects WITHOUT consuming RPM/TPM.
    clock.advance(3600.0)
    blocked = limiter.check_and_consume(
        "tenant-a",
        estimated_tokens=100,
        rpm_limit=10,
        tpm_limit=5000,
        daily_budget_usd=1.0,
    )
    assert blocked.allowed is False
    assert blocked.reason == "daily_budget_exceeded"
    assert blocked.budget_remaining_usd == 0.0
    assert blocked.retry_after_seconds == pytest.approx(86400.0 - 3600.0)
    assert blocked.remaining_rpm == 10
    assert blocked.remaining_tpm == 5000

    # Other key is unaffected.
    other = limiter.check_and_consume(
        "tenant-b",
        estimated_tokens=100,
        rpm_limit=10,
        tpm_limit=5000,
        daily_budget_usd=1.0,
    )
    assert other.allowed is True

    # Just before 24h window ends -> still blocked.
    clock.advance(86400.0 - 3600.0 - 1.0)
    still_blocked = limiter.check_and_consume(
        "tenant-a",
        estimated_tokens=100,
        rpm_limit=10,
        tpm_limit=5000,
        daily_budget_usd=1.0,
    )
    assert still_blocked.allowed is False
    assert still_blocked.retry_after_seconds == pytest.approx(1.0)

    # At exact 24h rollover -> daily spend resets to 0.0 and request passes.
    clock.advance(1.0)
    assert limiter.daily_spend("tenant-a") == 0.0
    after_reset = limiter.check_and_consume(
        "tenant-a",
        estimated_tokens=100,
        rpm_limit=10,
        tpm_limit=5000,
        daily_budget_usd=1.0,
    )
    assert after_reset.allowed is True
    assert after_reset.budget_remaining_usd == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# Model Router Tests
# ---------------------------------------------------------------------------


def test_router_priority_failover_model_routes_exclude_and_breaker_skipping() -> None:
    clock = FakeClock()
    providers = [
        _provider("p1", priority=2),
        _provider("p2", priority=1),
        _provider("p3", priority=1),
        _provider("p-off", priority=1, enabled=False),
    ]
    breakers = CircuitBreakerRegistry(
        providers,
        CircuitBreakerConfig(failure_threshold=1, recovery_timeout_seconds=10.0),
        clock=clock,
    )
    routing = RoutingConfig(
        strategy="priority_failover",
        model_routes={"custom-alias": ["p3", "p2", "p1"]},
        max_attempts=3,
    )
    router = ModelRouter(providers, routing, breakers)

    # Default model: enabled providers ordered by ascending priority, tie-break by config order.
    default_picks = [p.name for p in router.select_candidates("deepseek-chat")]
    assert default_picks == ["p2", "p3", "p1"]

    # Model route with equal priorities preserves explicit model_routes order (p3 before p2).
    alias_picks = [p.name for p in router.select_candidates("custom-alias")]
    assert alias_picks == ["p3", "p2", "p1"]

    # Respects exclude set and max_attempts cap.
    routing.max_attempts = 2
    excluded_picks = [
        p.name for p in router.select_candidates("custom-alias", exclude={"p3"})
    ]
    assert excluded_picks == ["p2", "p1"]

    # Tripped circuit breaker skips open provider and restores after cooldown.
    breakers.record_failure("p2", "503")
    after_trip = [p.name for p in router.select_candidates("deepseek-chat")]
    assert after_trip == ["p3", "p1"]

    # All remaining providers tripped -> empty list.
    breakers.record_failure("p3", "503")
    breakers.record_failure("p1", "503")
    assert router.select_candidates("deepseek-chat") == []

    # After recovery timeout, providers are probed again.
    clock.advance(10.0)
    recovered = [p.name for p in router.select_candidates("deepseek-chat")]
    assert recovered == ["p2", "p3"]


def test_router_smooth_weighted_round_robin_distribution_and_fallbacks() -> None:
    providers = [
        _provider("heavy", priority=1, weight=5),
        _provider("mid", priority=2, weight=1),
        _provider("light", priority=3, weight=1),
    ]
    breakers = CircuitBreakerRegistry(providers, CircuitBreakerConfig())
    routing = RoutingConfig(strategy="weighted_round_robin", max_attempts=3)
    router = ModelRouter(providers, routing, breakers)

    primaries: list[str] = []
    for _ in range(7):
        candidates = router.select_candidates("gpt-4o")
        names = [p.name for p in candidates]
        # All 3 eligible providers returned (primary + 2 fallbacks), no duplicates.
        assert len(names) == 3
        assert len(set(names)) == 3
        primaries.append(names[0])

    # Exact 5:1:1 distribution over one full cycle, smoothly interleaved (not 5 heavies in a row).
    assert Counter(primaries) == {"heavy": 5, "mid": 1, "light": 1}
    assert primaries == ["heavy", "heavy", "mid", "heavy", "light", "heavy", "heavy"]

    # Tripping heavy routes exclusively to mid/light without crashing.
    breakers.force_open("heavy")
    next_two = [router.select_candidates("gpt-4o")[0].name for _ in range(2)]
    assert Counter(next_two) == {"mid": 1, "light": 1}


def test_router_least_latency_ewma_and_unmeasured_probing() -> None:
    providers = [
        _provider("p1", priority=1),
        _provider("p2", priority=2),
        _provider("p3", priority=3),
    ]
    breakers = CircuitBreakerRegistry(providers, CircuitBreakerConfig())
    routing = RoutingConfig(strategy="least_latency", ewma_alpha=0.5, max_attempts=3)
    router = ModelRouter(providers, routing, breakers)

    # All unmeasured (0.0) -> tie-break by ascending priority.
    assert [p.name for p in router.select_candidates("m")] == ["p1", "p2", "p3"]
    assert router.get_ewma_latency("p1") == 0.0

    # Measure p1 = 120ms -> unmeasured p2 & p3 (0.0) probed before p1.
    router.record_latency("p1", 120.0)
    assert router.get_ewma_latency("p1") == pytest.approx(120.0)
    assert [p.name for p in router.select_candidates("m")] == ["p2", "p3", "p1"]

    # Measure p2 = 40ms, p3 = 80ms -> ordered p2 (40), p3 (80), p1 (120).
    router.record_latency("p2", 40.0)
    router.record_latency("p3", 80.0)
    assert [p.name for p in router.select_candidates("m")] == ["p2", "p3", "p1"]

    # p2 spikes to 200ms -> EWMA = 0.5*200 + 0.5*40 = 120ms -> p3 (80) becomes fastest;
    # p1 and p2 tie at 120ms so priority breaks tie (p1 before p2).
    router.record_latency("p2", 200.0)
    assert router.get_ewma_latency("p2") == pytest.approx(120.0)
    assert [p.name for p in router.select_candidates("m")] == ["p3", "p1", "p2"]

    # Breaker open on p3 -> falls back to [p1, p2].
    breakers.force_open("p3")
    assert [p.name for p in router.select_candidates("m")] == ["p1", "p2"]


def test_router_should_retry_statuses_and_exceptions() -> None:
    providers = [_provider("p1")]
    breakers = CircuitBreakerRegistry(providers, CircuitBreakerConfig())
    router = ModelRouter(providers, RoutingConfig(), breakers)

    for status in (429, 500, 502, 503, 504):
        assert router.should_retry(status) is True

    for status in (200, 400, 401, 403, 404, 422):
        assert router.should_retry(status) is False

    assert router.should_retry(None, None) is False
    assert router.should_retry(None, httpx.ReadTimeout("timed out")) is True
    assert router.should_retry(None, httpx.ConnectError("refused")) is True
    assert router.should_retry(None, httpx.RemoteProtocolError("peer closed")) is True
    assert router.should_retry(None, TimeoutError("timeout")) is True
    assert router.should_retry(None, ConnectionResetError("reset")) is True
    assert router.should_retry(None, socket.gaierror("dns")) is True
    assert router.should_retry(None, ValueError("invalid payload")) is False

    req = httpx.Request("POST", "https://example.test/v1/chat/completions")
    err_503 = httpx.HTTPStatusError("503", request=req, response=httpx.Response(503, request=req))
    err_400 = httpx.HTTPStatusError("400", request=req, response=httpx.Response(400, request=req))
    assert router.should_retry(None, err_503) is True
    assert router.should_retry(None, err_400) is False
