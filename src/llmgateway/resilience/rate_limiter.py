"""Per-key dual token-bucket (RPM + TPM) and daily USD budget rate limiter."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from pydantic import BaseModel

from llmgateway.config import AuthConfig, VirtualKeyConfig

_SECONDS_PER_MINUTE = 60.0
_SECONDS_PER_DAY = 86400.0
_EPSILON = 1e-9


class RateLimitDecision(BaseModel):
    """Outcome of an atomic RPM, TPM, and daily budget enforcement check."""

    allowed: bool
    reason: str | None = None
    retry_after_seconds: float = 0.0
    remaining_rpm: int = 0
    remaining_tpm: int = 0
    budget_remaining_usd: float = 0.0


@dataclass
class _KeyBucketState:
    """Mutable token-bucket and daily budget ledger for a single virtual key."""

    rpm_tokens: float
    tpm_tokens: float
    rpm_capacity: int
    tpm_capacity: int
    last_refill: float
    budget_window_start: float
    daily_spend_usd: float = 0.0


class RateLimiter:
    """Atomic per-key RPM/TPM dual token-bucket and 24-hour USD budget enforcer."""

    def __init__(
        self,
        auth: AuthConfig,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.auth = auth
        self._clock: Callable[[], float] = clock or time.monotonic
        self._lock = threading.Lock()
        self._keys_by_id: dict[str, VirtualKeyConfig] = {k.key_id: k for k in auth.keys}
        self._buckets: dict[str, _KeyBucketState] = {}

    def _default_limits(self, key_id: str) -> tuple[int, int, float]:
        cfg = self._keys_by_id.get(key_id)
        if cfg is not None:
            return cfg.rpm_limit, cfg.tpm_limit, cfg.daily_budget_usd
        return (
            self.auth.default_rpm_limit,
            self.auth.default_tpm_limit,
            self.auth.default_daily_budget_usd,
        )

    def _get_or_create_locked(
        self,
        key_id: str,
        now: float,
        rpm_limit: int,
        tpm_limit: int,
    ) -> _KeyBucketState:
        state = self._buckets.get(key_id)
        if state is None:
            state = _KeyBucketState(
                rpm_tokens=float(rpm_limit),
                tpm_tokens=float(tpm_limit),
                rpm_capacity=rpm_limit,
                tpm_capacity=tpm_limit,
                last_refill=now,
                budget_window_start=now,
                daily_spend_usd=0.0,
            )
            self._buckets[key_id] = state
            return state

        self._rollover_budget_locked(state, now)

        dt = max(0.0, now - state.last_refill)
        if dt > 0.0:
            state.rpm_tokens = min(
                float(rpm_limit),
                state.rpm_tokens + dt * (rpm_limit / _SECONDS_PER_MINUTE),
            )
            state.tpm_tokens = min(
                float(tpm_limit),
                state.tpm_tokens + dt * (tpm_limit / _SECONDS_PER_MINUTE),
            )
            state.last_refill = now
        else:
            state.rpm_tokens = min(float(rpm_limit), state.rpm_tokens)
            state.tpm_tokens = min(float(tpm_limit), state.tpm_tokens)

        state.rpm_capacity = rpm_limit
        state.tpm_capacity = tpm_limit
        return state

    @staticmethod
    def _rollover_budget_locked(state: _KeyBucketState, now: float) -> None:
        elapsed_day = now - state.budget_window_start
        if elapsed_day >= _SECONDS_PER_DAY:
            windows_passed = int(elapsed_day // _SECONDS_PER_DAY)
            state.budget_window_start += windows_passed * _SECONDS_PER_DAY
            state.daily_spend_usd = 0.0

    def check_and_consume(
        self,
        key_id: str,
        *,
        estimated_tokens: int,
        rpm_limit: int | None = None,
        tpm_limit: int | None = None,
        daily_budget_usd: float | None = None,
    ) -> RateLimitDecision:
        """Atomically verify daily budget, RPM, and TPM limits and consume on success.

        If any check fails, neither RPM nor TPM tokens are deducted.
        """
        default_rpm, default_tpm, default_budget = self._default_limits(key_id)
        effective_rpm = default_rpm if rpm_limit is None else rpm_limit
        effective_tpm = default_tpm if tpm_limit is None else tpm_limit
        effective_budget = default_budget if daily_budget_usd is None else daily_budget_usd

        if effective_rpm <= 0:
            raise ValueError("rpm_limit must be positive")
        if effective_tpm <= 0:
            raise ValueError("tpm_limit must be positive")
        if effective_budget <= 0:
            raise ValueError("daily_budget_usd must be positive")

        tokens_needed = max(0, int(estimated_tokens))

        with self._lock:
            now = self._clock()
            state = self._get_or_create_locked(key_id, now, effective_rpm, effective_tpm)

            remaining_budget = max(0.0, effective_budget - state.daily_spend_usd)
            budget_exhausted = state.daily_spend_usd >= effective_budget or (
                effective_budget > _EPSILON and state.daily_spend_usd + 1e-12 >= effective_budget
            )
            if budget_exhausted:
                retry_after = max(0.0, _SECONDS_PER_DAY - (now - state.budget_window_start))
                return RateLimitDecision(
                    allowed=False,
                    reason="daily_budget_exceeded",
                    retry_after_seconds=retry_after,
                    remaining_rpm=max(0, int(state.rpm_tokens + _EPSILON)),
                    remaining_tpm=max(0, int(state.tpm_tokens + _EPSILON)),
                    budget_remaining_usd=0.0,
                )

            rpm_rate = effective_rpm / _SECONDS_PER_MINUTE
            if state.rpm_tokens + _EPSILON < 1.0:
                deficit_rpm = max(0.0, 1.0 - state.rpm_tokens)
                return RateLimitDecision(
                    allowed=False,
                    reason="rpm_exceeded",
                    retry_after_seconds=deficit_rpm / rpm_rate,
                    remaining_rpm=max(0, int(state.rpm_tokens + _EPSILON)),
                    remaining_tpm=max(0, int(state.tpm_tokens + _EPSILON)),
                    budget_remaining_usd=remaining_budget,
                )

            tpm_rate = effective_tpm / _SECONDS_PER_MINUTE
            if state.tpm_tokens + _EPSILON < float(tokens_needed):
                deficit_tpm = max(0.0, float(tokens_needed) - state.tpm_tokens)
                return RateLimitDecision(
                    allowed=False,
                    reason="tpm_exceeded",
                    retry_after_seconds=deficit_tpm / tpm_rate,
                    remaining_rpm=max(0, int(state.rpm_tokens + _EPSILON)),
                    remaining_tpm=max(0, int(state.tpm_tokens + _EPSILON)),
                    budget_remaining_usd=remaining_budget,
                )

            # All three guards passed — consume RPM and TPM atomically.
            state.rpm_tokens = max(0.0, state.rpm_tokens - 1.0)
            state.tpm_tokens = max(0.0, state.tpm_tokens - float(tokens_needed))

            return RateLimitDecision(
                allowed=True,
                reason=None,
                retry_after_seconds=0.0,
                remaining_rpm=max(0, int(state.rpm_tokens + _EPSILON)),
                remaining_tpm=max(0, int(state.tpm_tokens + _EPSILON)),
                budget_remaining_usd=remaining_budget,
            )

    def reconcile_usage(
        self,
        key_id: str,
        *,
        estimated_tokens: int,
        actual_tokens: int,
        cost_usd: float,
    ) -> None:
        """Reconcile actual vs estimated TPM tokens and accrue daily USD spend."""
        with self._lock:
            now = self._clock()
            existing = self._buckets.get(key_id)
            if existing is None:
                default_rpm, default_tpm, _ = self._default_limits(key_id)
                state = self._get_or_create_locked(key_id, now, default_rpm, default_tpm)
            else:
                state = self._get_or_create_locked(
                    key_id,
                    now,
                    existing.rpm_capacity,
                    existing.tpm_capacity,
                )

            delta = int(actual_tokens) - int(estimated_tokens)
            state.tpm_tokens = min(float(state.tpm_capacity), state.tpm_tokens - float(delta))
            state.daily_spend_usd += max(0.0, float(cost_usd))

    def daily_spend(self, key_id: str) -> float:
        """Return accrued USD spend for ``key_id`` in the active 24-hour window."""
        with self._lock:
            state = self._buckets.get(key_id)
            if state is None:
                return 0.0
            self._rollover_budget_locked(state, self._clock())
            return state.daily_spend_usd
