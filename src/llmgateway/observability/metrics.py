"""Real-time gateway metrics, rolling percentiles, sanitized JSON logs, and Prometheus export."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
import uuid
from collections import defaultdict, deque
from pathlib import Path
from types import TracebackType
from typing import Literal

from llmgateway.config import ObservabilityConfig
from llmgateway.models import (
    CacheStatsSnapshot,
    CircuitState,
    GatewayCallMeta,
    GatewayOverviewSnapshot,
    ProviderStatusSnapshot,
    RoutingStrategy,
)
from llmgateway.observability.ledger import GatewayLedger, sanitize_call_meta

logger = logging.getLogger(__name__)

ROLLING_WINDOW_SIZE = 10_000

DURATION_BUCKETS_SECONDS: tuple[float, ...] = (
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    math.inf,
)

TTFT_BUCKETS_SECONDS: tuple[float, ...] = (
    0.01,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    math.inf,
)

_CIRCUIT_STATE_CODE: dict[CircuitState, int] = {
    "closed": 0,
    "half_open": 1,
    "open": 2,
}

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def escape_prometheus_label(value: str) -> str:
    """Escape a Prometheus label value according to text exposition format 0.0.4."""
    normalized = value.replace("\r\n", "\n").replace("\r", "")
    return normalized.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_prom_labels(labels: dict[str, str]) -> str:
    if not labels:
        return ""
    inner = ",".join(f'{k}="{escape_prometheus_label(v)}"' for k, v in labels.items())
    return "{" + inner + "}"


def _format_prom_number(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if value == 0.0:
        return "0"
    return f"{value:.10g}"


def _format_bucket_bound(bound: float) -> str:
    if math.isinf(bound):
        return "+Inf"
    return str(bound)


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Compute exact linear-interpolated (R-7) percentile from a sorted list."""
    n = len(sorted_values)
    if n == 0:
        return 0.0
    if n == 1:
        return round(float(sorted_values[0]), 4)
    pos = (pct / 100.0) * (n - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return round(float(sorted_values[lo]), 4)
    frac = pos - lo
    interp = sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo])
    return round(float(interp), 4)


def _safe_request_filename(request_id: str) -> str:
    cleaned = _SAFE_FILENAME_RE.sub("_", request_id).replace("..", "_").lstrip(".")
    if not cleaned:
        return "unknown"
    return cleaned[:128]


class _Histogram:
    """Cumulative Prometheus-compatible histogram with fixed upper bounds."""

    def __init__(self, buckets: tuple[float, ...]) -> None:
        self._finite_bounds: tuple[float, ...] = tuple(b for b in buckets if not math.isinf(b))
        self._counts: list[int] = [0] * (len(self._finite_bounds) + 1)
        self._sum: float = 0.0
        self._total_count: int = 0

    def observe(self, value: float) -> None:
        v = max(0.0, float(value))
        for idx, bound in enumerate(self._finite_bounds):
            if v <= bound:
                self._counts[idx] += 1
        self._counts[-1] += 1
        self._sum += v
        self._total_count += 1

    def snapshot(self) -> tuple[list[tuple[str, int]], float, int]:
        buckets: list[tuple[str, int]] = [
            (_format_bucket_bound(bound), self._counts[idx])
            for idx, bound in enumerate(self._finite_bounds)
        ]
        buckets.append(("+Inf", self._counts[-1]))
        return buckets, self._sum, self._total_count


class MetricsCollector:
    """In-memory metrics aggregator, Prometheus renderer, ledger facade, and log writer."""

    def __init__(self, config: ObservabilityConfig | None = None) -> None:
        self._config = config or ObservabilityConfig()
        self._lock = threading.Lock()
        self.started_at: float = time.time()
        self._started_monotonic: float = time.monotonic()

        self._latencies_ms: deque[float] = deque(maxlen=ROLLING_WINDOW_SIZE)
        self._ttfts_ms: deque[float] = deque(maxlen=ROLLING_WINDOW_SIZE)
        self._inflight: int = 0

        self._request_counts: dict[tuple[str, str, str], int] = defaultdict(int)
        self._cache_status_counts: dict[str, int] = defaultdict(int)
        self._prompt_tokens_total: int = 0
        self._completion_tokens_total: int = 0
        self._total_tokens: int = 0
        self._total_cost_usd: float = 0.0

        self._duration_histogram = _Histogram(DURATION_BUCKETS_SECONDS)
        self._ttft_histogram = _Histogram(TTFT_BUCKETS_SECONDS)

        self._ledger = GatewayLedger(self._config.sqlite_path)

    @property
    def ledger(self) -> GatewayLedger:
        """Underlying SQLite WAL telemetry ledger."""
        return self._ledger

    @property
    def inflight(self) -> int:
        """Current count of in-flight gateway requests."""
        with self._lock:
            return self._inflight

    def inc_inflight(self) -> int:
        """Increment and return the in-flight request count."""
        with self._lock:
            self._inflight += 1
            return self._inflight

    def dec_inflight(self) -> int:
        """Decrement (clamped at 0) and return the in-flight request count."""
        with self._lock:
            if self._inflight > 0:
                self._inflight -= 1
            return self._inflight

    def record_call(self, meta: GatewayCallMeta) -> None:
        """Record call metrics in memory, persist to SQLite ledger, and write optional JSON log."""
        clean = sanitize_call_meta(meta)

        provider_label = clean.routed_provider or "none"
        model_label = clean.actual_model or clean.requested_model or "unknown"
        status_label = str(clean.status_code)

        duration_s = clean.latency_ms / 1000.0
        ttft_s = (clean.ttft_ms / 1000.0) if clean.ttft_ms is not None else None

        with self._lock:
            self._latencies_ms.append(clean.latency_ms)
            if clean.ttft_ms is not None:
                self._ttfts_ms.append(clean.ttft_ms)
            self._request_counts[(provider_label, model_label, status_label)] += 1
            self._cache_status_counts[clean.cache_status] += 1
            self._prompt_tokens_total += clean.prompt_tokens
            self._completion_tokens_total += clean.completion_tokens
            self._total_tokens += clean.total_tokens
            self._total_cost_usd += clean.estimated_cost_usd
            self._duration_histogram.observe(duration_s)
            if ttft_s is not None:
                self._ttft_histogram.observe(ttft_s)

        self._ledger.record(clean)
        self._write_sanitized_log(clean)

    def _write_sanitized_log(self, clean: GatewayCallMeta) -> None:
        log_dir = self._config.log_dir
        if not log_dir or not str(log_dir).strip():
            return
        safe_id = _safe_request_filename(clean.request_id)
        tmp_path: Path | None = None
        try:
            gateway_dir = Path(log_dir) / "gateway"
            gateway_dir.mkdir(parents=True, exist_ok=True)
            target_path = gateway_dir / f"{safe_id}.json"
            tmp_name = (
                f".{safe_id}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
            )
            tmp_path = gateway_dir / tmp_name
            payload = json.dumps(
                clean.model_dump(mode="json"),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            tmp_path.write_text(payload + "\n", encoding="utf-8")
            os.replace(tmp_path, target_path)
            tmp_path = None
        except (OSError, ValueError) as exc:
            logger.debug("Unable to write sanitized gateway log for %s: %s", safe_id, exc)
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def overview(
        self,
        providers: list[ProviderStatusSnapshot],
        cache: CacheStatsSnapshot,
        routing_strategy: RoutingStrategy,
    ) -> GatewayOverviewSnapshot:
        """Build a live GatewayOverviewSnapshot combining rolling metrics and ledger rollups."""
        with self._lock:
            inflight = self._inflight
            latencies = sorted(self._latencies_ms)
            ttfts = list(self._ttfts_ms)

        totals = self._ledger.totals()
        tenants = self._ledger.tenant_rollups()
        recent_requests = self._ledger.recent(limit=self._config.recent_traces_limit)

        total_requests = int(totals["total_requests"])
        total_errors = int(totals["total_errors"])
        error_rate = round(total_errors / total_requests, 6) if total_requests > 0 else 0.0

        p50_ms = _percentile(latencies, 50.0)
        p95_ms = _percentile(latencies, 95.0)
        p99_ms = _percentile(latencies, 99.0)
        avg_ttft_ms = round(sum(ttfts) / len(ttfts), 4) if ttfts else None

        uptime_seconds = round(max(0.0, time.monotonic() - self._started_monotonic), 3)

        enabled_providers = [p for p in providers if p.enabled]
        status: Literal["ok", "degraded"] = (
            "degraded"
            if enabled_providers and all(p.circuit_state == "open" for p in enabled_providers)
            else "ok"
        )

        return GatewayOverviewSnapshot(
            status=status,
            uptime_seconds=uptime_seconds,
            inflight_requests=inflight,
            total_requests=total_requests,
            total_errors=total_errors,
            error_rate=error_rate,
            p50_ms=p50_ms,
            p95_ms=p95_ms,
            p99_ms=p99_ms,
            avg_ttft_ms=avg_ttft_ms,
            total_tokens=int(totals["total_tokens"]),
            total_cost_usd=float(totals["total_cost_usd"]),
            routing_strategy=routing_strategy,
            providers=list(providers),
            cache=cache,
            tenants=tenants,
            recent_requests=recent_requests,
        )

    def render_prometheus(
        self,
        providers: list[ProviderStatusSnapshot],
        cache: CacheStatsSnapshot,
    ) -> str:
        """Render gateway metrics in valid Prometheus text exposition format (0.0.4)."""
        with self._lock:
            request_counts = sorted(self._request_counts.items())
            cache_exact_recorded = self._cache_status_counts.get("exact_hit", 0)
            cache_semantic_recorded = self._cache_status_counts.get("semantic_hit", 0)
            prompt_tokens = self._prompt_tokens_total
            completion_tokens = self._completion_tokens_total
            cost_usd = self._total_cost_usd
            inflight = self._inflight
            dur_buckets, dur_sum, dur_count = self._duration_histogram.snapshot()
            ttft_buckets, ttft_sum, ttft_count = self._ttft_histogram.snapshot()

        exact_hits = max(int(cache.exact_hits), int(cache_exact_recorded))
        semantic_hits = max(int(cache.semantic_hits), int(cache_semantic_recorded))

        lines: list[str] = []

        # 1. Requests counter
        lines.append("# HELP llmgateway_requests_total Total number of gateway requests processed.")
        lines.append("# TYPE llmgateway_requests_total counter")
        for (provider, model, status), count in request_counts:
            lbl = _format_prom_labels({"provider": provider, "model": model, "status": status})
            lines.append(f"llmgateway_requests_total{lbl} {count}")

        # 2. Request duration histogram
        lines.append(
            "# HELP llmgateway_request_duration_seconds "
            "Gateway end-to-end request duration in seconds."
        )
        lines.append("# TYPE llmgateway_request_duration_seconds histogram")
        for le_str, count in dur_buckets:
            lbl = _format_prom_labels({"le": le_str})
            lines.append(f"llmgateway_request_duration_seconds_bucket{lbl} {count}")
        lines.append(f"llmgateway_request_duration_seconds_sum {_format_prom_number(dur_sum)}")
        lines.append(f"llmgateway_request_duration_seconds_count {dur_count}")

        # 3. TTFT histogram
        lines.append(
            "# HELP llmgateway_ttft_seconds Gateway streaming time-to-first-token in seconds."
        )
        lines.append("# TYPE llmgateway_ttft_seconds histogram")
        for le_str, count in ttft_buckets:
            lbl = _format_prom_labels({"le": le_str})
            lines.append(f"llmgateway_ttft_seconds_bucket{lbl} {count}")
        lines.append(f"llmgateway_ttft_seconds_sum {_format_prom_number(ttft_sum)}")
        lines.append(f"llmgateway_ttft_seconds_count {ttft_count}")

        # 4. Cache hits counter
        lines.append("# HELP llmgateway_cache_hits_total Total number of cache hits by tier.")
        lines.append("# TYPE llmgateway_cache_hits_total counter")
        lines.append(
            f'llmgateway_cache_hits_total{_format_prom_labels({"tier": "exact"})} {exact_hits}'
        )
        lines.append(
            f'llmgateway_cache_hits_total{_format_prom_labels({"tier": "semantic"})} '
            f"{semantic_hits}"
        )

        # 5. Token totals counter
        lines.append("# HELP llmgateway_tokens_total Total number of LLM tokens processed.")
        lines.append("# TYPE llmgateway_tokens_total counter")
        lines.append(
            f'llmgateway_tokens_total{_format_prom_labels({"type": "prompt"})} {prompt_tokens}'
        )
        lines.append(
            f'llmgateway_tokens_total{_format_prom_labels({"type": "completion"})} '
            f"{completion_tokens}"
        )

        # 6. Estimated cost counter
        lines.append("# HELP llmgateway_cost_usd_total Total estimated LLM spend in USD.")
        lines.append("# TYPE llmgateway_cost_usd_total counter")
        lines.append(f"llmgateway_cost_usd_total {_format_prom_number(cost_usd)}")

        # 7. Circuit breaker state gauge
        lines.append(
            "# HELP llmgateway_circuit_breaker_state "
            "Provider circuit breaker state (0=closed, 1=half_open, 2=open)."
        )
        lines.append("# TYPE llmgateway_circuit_breaker_state gauge")
        for provider_snap in providers:
            state_val = _CIRCUIT_STATE_CODE.get(provider_snap.circuit_state, 0)
            lbl = _format_prom_labels({"provider": provider_snap.name})
            lines.append(f"llmgateway_circuit_breaker_state{lbl} {state_val}")

        # 8. Inflight requests gauge
        lines.append(
            "# HELP llmgateway_inflight_requests Number of currently in-flight gateway requests."
        )
        lines.append("# TYPE llmgateway_inflight_requests gauge")
        lines.append(f"llmgateway_inflight_requests {inflight}")

        return "\n".join(lines) + "\n"

    def close(self) -> None:
        """Close the internal SQLite ledger."""
        self._ledger.close()

    def __enter__(self) -> MetricsCollector:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
