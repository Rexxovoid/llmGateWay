"""Unit tests for GatewayLedger (SQLite WAL), MetricsCollector, JSON logs, and Prometheus export."""

from __future__ import annotations

import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from llmgateway.config import ObservabilityConfig
from llmgateway.models import (
    CacheStatsSnapshot,
    GatewayCallMeta,
    ProviderStatusSnapshot,
)
from llmgateway.observability import (
    DURATION_BUCKETS_SECONDS,
    ROLLING_WINDOW_SIZE,
    TTFT_BUCKETS_SECONDS,
    GatewayLedger,
    MetricsCollector,
    escape_prometheus_label,
)

_PROM_SAMPLE_LINE_RE = re.compile(
    r"^[a-zA-Z_:][a-zA-Z0-9_:]*"
    r'(?:\{[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\]|\\["\\n])*"'
    r'(?:,[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\]|\\["\\n])*")*\})?'
    r" (?:-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|\+Inf|-Inf|NaN)$"
)

_BUCKET_LINE_RE = re.compile(r'^([a-zA-Z0-9_:]+_bucket)\{le="([^"]+)"\} (\d+)$')


def _make_meta(**overrides: object) -> GatewayCallMeta:
    defaults: dict[str, object] = {
        "request_id": "req-001",
        "tenant": "acme",
        "key_id": "key-acme-1",
        "requested_model": "deepseek-chat",
        "routed_provider": "deepseek-primary",
        "actual_model": "deepseek-chat",
        "stream": False,
        "cache_status": "miss",
        "fallback_count": 0,
        "status_code": 200,
        "latency_ms": 120.0,
        "ttft_ms": 40.0,
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "total_tokens": 150,
        "estimated_cost_usd": 0.0025,
        "pii_redacted_count": 0,
        "injection_flagged": False,
        "error_code": None,
    }
    defaults.update(overrides)
    return GatewayCallMeta.model_validate(defaults)


class TestGatewayLedger:
    """Tests for SQLite WAL persistence, rollups, ordering, concurrency, and sanitization."""

    def test_wal_persistence_across_reopen(self, tmp_path: Path) -> None:
        db_path = tmp_path / "nested" / "gateway.sqlite3"
        ledger = GatewayLedger(db_path)
        try:
            # Verify WAL journal mode and busy_timeout on filesystem DB.
            assert ledger._conn.execute("PRAGMA busy_timeout;").fetchone()[0] == 5000
            conn = sqlite3.connect(str(db_path))
            try:
                mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
                assert str(mode).lower() == "wal"
            finally:
                conn.close()

            ledger.record(
                _make_meta(
                    request_id="req-1",
                    tenant="alpha",
                    created_at_iso="2026-01-01T00:00:01+00:00",
                    cache_status="miss",
                    prompt_tokens=100,
                    completion_tokens=40,
                    total_tokens=140,
                    estimated_cost_usd=0.01,
                )
            )
            ledger.record(
                _make_meta(
                    request_id="req-2",
                    tenant="beta",
                    created_at_iso="2026-01-01T00:00:02+00:00",
                    cache_status="exact_hit",
                    prompt_tokens=50,
                    completion_tokens=20,
                    total_tokens=70,
                    estimated_cost_usd=0.05,
                )
            )
            ledger.record(
                _make_meta(
                    request_id="req-3",
                    tenant="alpha",
                    created_at_iso="2026-01-01T00:00:03+00:00",
                    cache_status="semantic_hit",
                    status_code=502,
                    error_code="upstream_502",
                    prompt_tokens=10,
                    completion_tokens=0,
                    total_tokens=10,
                    estimated_cost_usd=0.04,
                )
            )
        finally:
            ledger.close()

        # Reopen from disk and verify full durability and query semantics.
        reopened = GatewayLedger(db_path)
        try:
            recent = reopened.recent(limit=10)
            assert [r.request_id for r in recent] == ["req-3", "req-2", "req-1"]
            assert recent[0].error_code == "upstream_502"
            assert recent[0].status_code == 502
            assert reopened.recent(limit=2)[1].request_id == "req-2"
            assert reopened.recent(limit=0) == []

            rollups = reopened.tenant_rollups()
            assert len(rollups) == 2
            # Both tenants have total cost 0.05; alpha has 2 requests vs beta's 1 -> alpha first.
            assert rollups[0].tenant == "alpha"
            assert rollups[0].requests == 2
            assert rollups[0].errors == 1
            assert rollups[0].cache_hits == 1
            assert rollups[0].prompt_tokens == 110
            assert rollups[0].completion_tokens == 40
            assert rollups[0].estimated_cost_usd == pytest.approx(0.05)

            assert rollups[1].tenant == "beta"
            assert rollups[1].requests == 1
            assert rollups[1].errors == 0
            assert rollups[1].cache_hits == 1
            assert rollups[1].estimated_cost_usd == pytest.approx(0.05)

            totals = reopened.totals()
            assert totals["total_requests"] == 3
            assert totals["total_errors"] == 1
            assert totals["total_tokens"] == 220
            assert totals["total_cost_usd"] == pytest.approx(0.10)
        finally:
            reopened.close()

    def test_tenant_rollups_ordering_by_cost_then_requests(self) -> None:
        with GatewayLedger(None) as ledger:
            assert ledger.totals() == {
                "total_requests": 0,
                "total_errors": 0,
                "total_tokens": 0,
                "total_cost_usd": 0.0,
            }
            # cheap-busy: 3 requests, $0.03
            for i in range(3):
                ledger.record(
                    _make_meta(
                        request_id=f"cb-{i}",
                        tenant="cheap-busy",
                        estimated_cost_usd=0.01,
                    )
                )
            # expensive-quiet: 1 request, $0.50
            ledger.record(
                _make_meta(
                    request_id="eq-1",
                    tenant="expensive-quiet",
                    estimated_cost_usd=0.50,
                )
            )
            # tied-more: 2 requests, $0.10
            for i in range(2):
                ledger.record(
                    _make_meta(
                        request_id=f"tm-{i}",
                        tenant="tied-more",
                        estimated_cost_usd=0.05,
                    )
                )
            # tied-fewer: 1 request, $0.10
            ledger.record(
                _make_meta(
                    request_id="tf-1",
                    tenant="tied-fewer",
                    estimated_cost_usd=0.10,
                )
            )

            rollups = ledger.tenant_rollups()
            assert [t.tenant for t in rollups] == [
                "expensive-quiet",
                "tied-more",
                "tied-fewer",
                "cheap-busy",
            ]

    def test_zero_raw_secrets_or_prompts_stored(self, tmp_path: Path) -> None:
        db_path = tmp_path / "sanitized.sqlite3"
        raw_prompt = "TOP_SECRET_PROMPT_DO_NOT_PERSIST_9911"
        raw_completion = "TOP_SECRET_COMPLETION_DO_NOT_PERSIST_8822"
        raw_secret = "sk-live-SUPERSECRETTOKEN1234567890"
        raw_bearer = "Bearer eyJhbGciOiJIUzI1NiJ9.supersecret.signature"

        meta = GatewayCallMeta.model_validate(
            {
                "request_id": "req-sanitize-1",
                "tenant": "sec-tenant",
                "key_id": raw_secret,
                "requested_model": "deepseek-chat",
                "routed_provider": "mock-primary",
                "actual_model": "deepseek-chat",
                "status_code": 401,
                "error_code": f"auth_failed {raw_bearer} key={raw_secret}",
                # Extra fields must be stripped by schema & ignored by ledger.
                "prompt": raw_prompt,
                "completion": raw_completion,
                "messages": [{"role": "user", "content": raw_prompt}],
                "api_key": raw_secret,
            }
        )

        with GatewayLedger(db_path) as ledger:
            ledger.record(meta)
            recent = ledger.recent(limit=5)
            assert len(recent) == 1
            rec = recent[0]
            assert raw_secret not in rec.key_id
            assert rec.error_code is not None
            assert raw_secret not in rec.error_code
            assert "supersecret" not in rec.error_code

        # Inspect SQLite table schema and raw database bytes on disk.
        conn = sqlite3.connect(str(db_path))
        try:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(gateway_requests);")}
        finally:
            conn.close()

        expected_cols = {
            "id",
            "request_id",
            "created_at_iso",
            "tenant",
            "key_id",
            "requested_model",
            "routed_provider",
            "actual_model",
            "stream",
            "cache_status",
            "fallback_count",
            "status_code",
            "latency_ms",
            "ttft_ms",
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "estimated_cost_usd",
            "pii_redacted_count",
            "injection_flagged",
            "error_code",
        }
        assert cols == expected_cols
        for forbidden in ("prompt", "messages", "completion", "content", "api_key"):
            assert forbidden not in cols

        raw_bytes = db_path.read_bytes()
        for sensitive in (raw_prompt, raw_completion, raw_secret, "supersecret"):
            assert sensitive.encode("utf-8") not in raw_bytes

    def test_thread_safe_concurrent_records(self, tmp_path: Path) -> None:
        db_path = tmp_path / "concurrent.sqlite3"
        num_threads = 6
        per_thread = 20

        with GatewayLedger(db_path) as ledger:

            def _worker(worker_id: int) -> None:
                for idx in range(per_thread):
                    ledger.record(
                        _make_meta(
                            request_id=f"w{worker_id}-r{idx}",
                            tenant=f"tenant-{worker_id % 3}",
                            prompt_tokens=10,
                            completion_tokens=5,
                            total_tokens=15,
                            estimated_cost_usd=0.001,
                        )
                    )
                    if idx % 5 == 0:
                        _ = ledger.totals()
                        _ = ledger.recent(limit=5)

            with ThreadPoolExecutor(max_workers=num_threads) as pool:
                futures = [pool.submit(_worker, wid) for wid in range(num_threads)]
                for fut in futures:
                    fut.result()

            totals = ledger.totals()
            expected_count = num_threads * per_thread
            assert totals["total_requests"] == expected_count
            assert totals["total_tokens"] == expected_count * 15
            assert totals["total_cost_usd"] == pytest.approx(expected_count * 0.001)

    def test_close_is_idempotent_and_guards_subsequent_calls(self) -> None:
        ledger = GatewayLedger(None)
        ledger.close()
        ledger.close()
        with pytest.raises(RuntimeError, match="closed"):
            ledger.totals()


class TestMetricsCollector:
    """Tests for rolling percentiles, inflight tracking, overview status, logs, and Prometheus."""

    def test_percentiles_ttft_and_inflight(self) -> None:
        cfg = ObservabilityConfig(sqlite_path=None, log_dir=None, recent_traces_limit=25)
        with MetricsCollector(cfg) as collector:
            assert collector.inflight == 0
            assert collector.inc_inflight() == 1
            assert collector.inc_inflight() == 2
            assert collector.inflight == 2
            assert collector.dec_inflight() == 1
            assert collector.dec_inflight() == 0
            assert collector.dec_inflight() == 0  # Clamped at zero.

            empty = collector.overview([], CacheStatsSnapshot(), "priority_failover")
            assert empty.status == "ok"
            assert empty.p50_ms == 0.0
            assert empty.p95_ms == 0.0
            assert empty.p99_ms == 0.0
            assert empty.avg_ttft_ms is None
            assert empty.error_rate == 0.0

            # Record latencies 1.0 .. 100.0 ms, with TTFT present on half of requests.
            for i in range(1, 101):
                collector.record_call(
                    _make_meta(
                        request_id=f"lat-{i:03d}",
                        latency_ms=float(i),
                        ttft_ms=float(i * 2) if i <= 50 else None,
                        status_code=500 if i % 25 == 0 else 200,
                        error_code="err_500" if i % 25 == 0 else None,
                    )
                )

            collector.inc_inflight()
            snap = collector.overview([], CacheStatsSnapshot(), "least_latency")
            assert snap.inflight_requests == 1
            assert snap.total_requests == 100
            assert snap.total_errors == 4
            assert snap.error_rate == pytest.approx(0.04)
            assert snap.p50_ms == pytest.approx(50.5)
            assert snap.p95_ms == pytest.approx(95.05)
            assert snap.p99_ms == pytest.approx(99.01)
            # Average of 2, 4, ..., 100 is 51.0
            assert snap.avg_ttft_ms == pytest.approx(51.0)
            assert snap.routing_strategy == "least_latency"
            assert snap.uptime_seconds >= 0.0
            assert len(snap.recent_requests) == 25
            assert collector._latencies_ms.maxlen == ROLLING_WINDOW_SIZE
            assert collector._ttfts_ms.maxlen == ROLLING_WINDOW_SIZE

    def test_overview_degraded_when_all_enabled_providers_open(self) -> None:
        cfg = ObservabilityConfig(sqlite_path=None, log_dir=None)
        with MetricsCollector(cfg) as collector:
            all_open = [
                ProviderStatusSnapshot(
                    name="p1", kind="mock_echo", enabled=True, circuit_state="open"
                ),
                ProviderStatusSnapshot(
                    name="p2", kind="mock_echo", enabled=True, circuit_state="open"
                ),
                # Disabled closed provider must NOT prevent degraded status.
                ProviderStatusSnapshot(
                    name="p3-disabled", kind="mock_echo", enabled=False, circuit_state="closed"
                ),
            ]
            snap_degraded = collector.overview(
                all_open, CacheStatsSnapshot(), "priority_failover"
            )
            assert snap_degraded.status == "degraded"

            one_half_open = [
                ProviderStatusSnapshot(
                    name="p1", kind="mock_echo", enabled=True, circuit_state="open"
                ),
                ProviderStatusSnapshot(
                    name="p2", kind="mock_echo", enabled=True, circuit_state="half_open"
                ),
            ]
            snap_ok = collector.overview(
                one_half_open, CacheStatsSnapshot(), "priority_failover"
            )
            assert snap_ok.status == "ok"

    def test_sanitized_atomic_json_log_writer_and_error_resilience(self, tmp_path: Path) -> None:
        log_dir = tmp_path / "logs"
        cfg = ObservabilityConfig(sqlite_path=None, log_dir=str(log_dir))
        secret = "sk-live-DO_NOT_LEAK_987654321"
        with MetricsCollector(cfg) as collector:
            collector.record_call(
                _make_meta(
                    request_id="req-log-42",
                    key_id=secret,
                    error_code=f"upstream Bearer {secret}",
                    prompt_tokens=30,
                    completion_tokens=20,
                    total_tokens=0,  # Automatically resolved to 50.
                )
            )
            # Path traversal attempt in request_id must stay inside gateway/ dir.
            collector.record_call(_make_meta(request_id="../../escape/req-99"))

        gateway_dir = log_dir / "gateway"
        log_file = gateway_dir / "req-log-42.json"
        assert log_file.is_file()
        # No stray .tmp files left behind.
        assert list(gateway_dir.glob("*.tmp")) == []

        raw_text = log_file.read_text(encoding="utf-8")
        assert secret not in raw_text
        data = json.loads(raw_text)
        assert data["request_id"] == "req-log-42"
        assert data["total_tokens"] == 50
        assert "prompt" not in data
        assert "messages" not in data
        assert "completion" not in data
        assert "api_key" not in data

        # Ensure escaped traversal file stayed inside gateway_dir.
        assert not (tmp_path / "req-99.json").exists()
        assert len(list(gateway_dir.glob("*.json"))) == 2

        # Disk error resilience: point log_dir at an existing regular file so mkdir fails.
        blocking_file = tmp_path / "not_a_directory"
        blocking_file.write_text("occupied", encoding="utf-8")
        cfg_bad = ObservabilityConfig(sqlite_path=None, log_dir=str(blocking_file))
        with MetricsCollector(cfg_bad) as resilient:
            # Must not raise despite unwritable log_dir.
            resilient.record_call(_make_meta(request_id="req-resilient"))
            assert resilient.ledger.totals()["total_requests"] == 1

    def test_prometheus_export_syntax_buckets_and_label_escaping(self) -> None:
        cfg = ObservabilityConfig(sqlite_path=None, log_dir=None)
        weird_provider = 'prov-"a"\\b\r\nline2'
        weird_model = 'model-"v1"\\chat\nx'

        with MetricsCollector(cfg) as collector:
            collector.inc_inflight()
            collector.inc_inflight()

            collector.record_call(
                _make_meta(
                    request_id="p-1",
                    routed_provider=weird_provider,
                    actual_model=weird_model,
                    status_code=200,
                    cache_status="exact_hit",
                    latency_ms=15.0,  # 0.015s -> <= 0.025
                    ttft_ms=8.0,  # 0.008s -> <= 0.01
                    prompt_tokens=100,
                    completion_tokens=40,
                    total_tokens=140,
                    estimated_cost_usd=0.0012,
                )
            )
            collector.record_call(
                _make_meta(
                    request_id="p-2",
                    routed_provider="primary",
                    actual_model="deepseek-chat",
                    status_code=503,
                    cache_status="miss",
                    latency_ms=1200.0,  # 1.2s -> <= 2.5
                    ttft_ms=600.0,  # 0.6s -> <= 1.0
                    prompt_tokens=50,
                    completion_tokens=10,
                    total_tokens=60,
                    estimated_cost_usd=0.0008,
                    error_code="upstream_503",
                )
            )
            collector.record_call(
                _make_meta(
                    request_id="p-3",
                    routed_provider="primary",
                    actual_model="deepseek-chat",
                    status_code=200,
                    cache_status="semantic_hit",
                    latency_ms=45000.0,  # 45.0s -> > 30.0 (only +Inf)
                    ttft_ms=None,  # Non-streaming: does not observe TTFT histogram
                    prompt_tokens=20,
                    completion_tokens=30,
                    total_tokens=50,
                    estimated_cost_usd=0.0005,
                )
            )

            providers = [
                ProviderStatusSnapshot(
                    name=weird_provider, kind="mock_echo", enabled=True, circuit_state="closed"
                ),
                ProviderStatusSnapshot(
                    name="backup-half", kind="mock_echo", enabled=True, circuit_state="half_open"
                ),
                ProviderStatusSnapshot(
                    name="down-open", kind="mock_echo", enabled=True, circuit_state="open"
                ),
            ]
            cache_snap = CacheStatsSnapshot(exact_hits=1, semantic_hits=1, misses=1)

            output = collector.render_prometheus(providers, cache_snap)

        assert output.endswith("\n")
        lines = output.splitlines()

        # Verify all expected metric families have HELP and TYPE headers.
        expected_families = [
            ("llmgateway_requests_total", "counter"),
            ("llmgateway_request_duration_seconds", "histogram"),
            ("llmgateway_ttft_seconds", "histogram"),
            ("llmgateway_cache_hits_total", "counter"),
            ("llmgateway_tokens_total", "counter"),
            ("llmgateway_cost_usd_total", "counter"),
            ("llmgateway_circuit_breaker_state", "gauge"),
            ("llmgateway_inflight_requests", "gauge"),
        ]
        for name, mtype in expected_families:
            assert any(line.startswith(f"# HELP {name} ") for line in lines), f"Missing HELP {name}"
            assert f"# TYPE {name} {mtype}" in lines, f"Missing TYPE {name} {mtype}"

        # Validate every non-comment line strictly against Prometheus exposition syntax.
        sample_lines = [line for line in lines if line and not line.startswith("#")]
        for line in sample_lines:
            assert _PROM_SAMPLE_LINE_RE.match(line), f"Invalid Prometheus sample line: {line!r}"

        # Check label escaping for quotes, backslashes, and newlines.
        escaped_prov = escape_prometheus_label(weird_provider)
        escaped_model = escape_prometheus_label(weird_model)
        assert escaped_prov == r'prov-\"a\"\\b\nline2'
        assert escaped_model == r'model-\"v1\"\\chat\nx'
        assert (
            f'llmgateway_requests_total{{provider="{escaped_prov}",'
            f'model="{escaped_model}",status="200"}} 1' in sample_lines
        )

        # Check circuit breaker state mapping: closed=0, half_open=1, open=2.
        assert f'llmgateway_circuit_breaker_state{{provider="{escaped_prov}"}} 0' in sample_lines
        assert 'llmgateway_circuit_breaker_state{provider="backup-half"} 1' in sample_lines
        assert 'llmgateway_circuit_breaker_state{provider="down-open"} 2' in sample_lines

        # Check inflight, tokens, cache hits, cost.
        assert "llmgateway_inflight_requests 2" in sample_lines
        assert 'llmgateway_tokens_total{type="prompt"} 170' in sample_lines
        assert 'llmgateway_tokens_total{type="completion"} 80' in sample_lines
        assert 'llmgateway_cache_hits_total{tier="exact"} 1' in sample_lines
        assert 'llmgateway_cache_hits_total{tier="semantic"} 1' in sample_lines
        assert "llmgateway_cost_usd_total 0.0025" in sample_lines

        # Check histogram buckets monotonic, exact bounds, +Inf present, sum & count exact.
        dur_buckets: list[tuple[str, int]] = []
        ttft_buckets: list[tuple[str, int]] = []
        for line in sample_lines:
            m = _BUCKET_LINE_RE.match(line)
            if not m:
                continue
            metric_name, le_val, count_str = m.groups()
            if metric_name == "llmgateway_request_duration_seconds_bucket":
                dur_buckets.append((le_val, int(count_str)))
            elif metric_name == "llmgateway_ttft_seconds_bucket":
                ttft_buckets.append((le_val, int(count_str)))

        assert len(dur_buckets) == len(DURATION_BUCKETS_SECONDS)
        assert dur_buckets[-1][0] == "+Inf"
        assert dur_buckets[-1][1] == 3
        assert [c for _, c in dur_buckets] == sorted(c for _, c in dur_buckets)
        # Specific bucket counts for [0.015s, 1.2s, 45.0s]:
        dur_map = dict(dur_buckets)
        assert dur_map["0.01"] == 0
        assert dur_map["0.025"] == 1
        assert dur_map["1.0"] == 1
        assert dur_map["2.5"] == 2
        assert dur_map["30.0"] == 2
        assert dur_map["+Inf"] == 3
        assert "llmgateway_request_duration_seconds_count 3" in sample_lines
        assert "llmgateway_request_duration_seconds_sum 46.215" in sample_lines

        assert len(ttft_buckets) == len(TTFT_BUCKETS_SECONDS)
        assert ttft_buckets[-1][0] == "+Inf"
        assert ttft_buckets[-1][1] == 2  # Third call had ttft_ms=None.
        assert [c for _, c in ttft_buckets] == sorted(c for _, c in ttft_buckets)
        ttft_map = dict(ttft_buckets)
        assert ttft_map["0.01"] == 1
        assert ttft_map["0.5"] == 1
        assert ttft_map["1.0"] == 2
        assert ttft_map["+Inf"] == 2
        assert "llmgateway_ttft_seconds_count 2" in sample_lines
        assert "llmgateway_ttft_seconds_sum 0.608" in sample_lines
