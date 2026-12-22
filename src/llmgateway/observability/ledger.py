"""Thread-safe SQLite WAL telemetry ledger for sanitized gateway call metadata."""

from __future__ import annotations

import re
import sqlite3
import threading
from pathlib import Path
from types import TracebackType
from typing import Any

from llmgateway.models import GatewayCallMeta, TenantUsageSnapshot

_BEARER_PATTERN = re.compile(r"Bearer\s+\S+", re.IGNORECASE)
_SECRET_KEY_PATTERN = re.compile(r"\b(?:sk|pk|rk|ghp|gho|xoxb|xoxp)-[A-Za-z0-9_\-]{6,}\b", re.I)
_KV_SECRET_PATTERN = re.compile(
    r"\b(?:api[_-]?key|secret|token|password)\s*[:=]\s*\S+",
    re.IGNORECASE,
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS gateway_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL,
    created_at_iso TEXT NOT NULL,
    tenant TEXT NOT NULL,
    key_id TEXT NOT NULL,
    requested_model TEXT NOT NULL,
    routed_provider TEXT NOT NULL,
    actual_model TEXT NOT NULL,
    stream INTEGER NOT NULL,
    cache_status TEXT NOT NULL,
    fallback_count INTEGER NOT NULL,
    status_code INTEGER NOT NULL,
    latency_ms REAL NOT NULL,
    ttft_ms REAL,
    prompt_tokens INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    total_tokens INTEGER NOT NULL,
    estimated_cost_usd REAL NOT NULL,
    pii_redacted_count INTEGER NOT NULL,
    injection_flagged INTEGER NOT NULL,
    error_code TEXT
);
CREATE INDEX IF NOT EXISTS idx_gateway_requests_created_at
    ON gateway_requests (created_at_iso DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_gateway_requests_tenant
    ON gateway_requests (tenant);
CREATE INDEX IF NOT EXISTS idx_gateway_requests_request_id
    ON gateway_requests (request_id);
"""

_INSERT_SQL = """
INSERT INTO gateway_requests (
    request_id,
    created_at_iso,
    tenant,
    key_id,
    requested_model,
    routed_provider,
    actual_model,
    stream,
    cache_status,
    fallback_count,
    status_code,
    latency_ms,
    ttft_ms,
    prompt_tokens,
    completion_tokens,
    total_tokens,
    estimated_cost_usd,
    pii_redacted_count,
    injection_flagged,
    error_code
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_TENANT_ROLLUPS_SQL = """
SELECT
    tenant,
    COUNT(*) AS requests,
    SUM(
        CASE
            WHEN status_code >= 400 OR (error_code IS NOT NULL AND error_code != '') THEN 1
            ELSE 0
        END
    ) AS errors,
    SUM(
        CASE
            WHEN cache_status IN ('exact_hit', 'semantic_hit') THEN 1
            ELSE 0
        END
    ) AS cache_hits,
    COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
    COALESCE(SUM(estimated_cost_usd), 0.0) AS estimated_cost_usd
FROM gateway_requests
GROUP BY tenant
ORDER BY estimated_cost_usd DESC, requests DESC, tenant ASC
"""

_RECENT_SQL = """
SELECT
    request_id,
    created_at_iso,
    tenant,
    key_id,
    requested_model,
    routed_provider,
    actual_model,
    stream,
    cache_status,
    fallback_count,
    status_code,
    latency_ms,
    ttft_ms,
    prompt_tokens,
    completion_tokens,
    total_tokens,
    estimated_cost_usd,
    pii_redacted_count,
    injection_flagged,
    error_code
FROM gateway_requests
ORDER BY created_at_iso DESC, id DESC
LIMIT ?
"""

_TOTALS_SQL = """
SELECT
    COUNT(*) AS total_requests,
    COALESCE(
        SUM(
            CASE
                WHEN status_code >= 400 OR (error_code IS NOT NULL AND error_code != '') THEN 1
                ELSE 0
            END
        ),
        0
    ) AS total_errors,
    COALESCE(SUM(total_tokens), 0) AS total_tokens,
    COALESCE(SUM(estimated_cost_usd), 0.0) AS total_cost_usd
FROM gateway_requests
"""


def sanitize_secret_text(value: str | None, *, max_length: int = 256) -> str | None:
    """Redact accidental bearer tokens or API secrets from diagnostic strings."""
    if value is None:
        return None
    cleaned = _BEARER_PATTERN.sub("Bearer [REDACTED]", value)
    cleaned = _SECRET_KEY_PATTERN.sub("[REDACTED]", cleaned)
    cleaned = _KV_SECRET_PATTERN.sub("[REDACTED]", cleaned)
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length]
    return cleaned


def sanitize_key_identifier(value: str) -> str:
    """Prevent raw bearer tokens or provider API keys from being persisted in key_id."""
    cleaned = _BEARER_PATTERN.sub("[REDACTED]", value)
    cleaned = _SECRET_KEY_PATTERN.sub("[REDACTED]", cleaned)
    return cleaned[:128]


def sanitize_call_meta(meta: GatewayCallMeta) -> GatewayCallMeta:
    """Return a sanitized copy of GatewayCallMeta safe for persistence and structured logs.

    Only explicitly whitelisted telemetry attributes on GatewayCallMeta are retained;
    raw prompts, completions, and API secrets are never included.
    """
    prompt_tokens = max(0, int(meta.prompt_tokens))
    completion_tokens = max(0, int(meta.completion_tokens))
    raw_total = max(0, int(meta.total_tokens))
    total_tokens = raw_total if raw_total > 0 else prompt_tokens + completion_tokens
    latency_ms = max(0.0, float(meta.latency_ms))
    ttft_ms = max(0.0, float(meta.ttft_ms)) if meta.ttft_ms is not None else None
    estimated_cost_usd = max(0.0, float(meta.estimated_cost_usd))

    return GatewayCallMeta(
        request_id=str(meta.request_id),
        tenant=str(meta.tenant),
        key_id=sanitize_key_identifier(str(meta.key_id)),
        requested_model=str(meta.requested_model),
        routed_provider=str(meta.routed_provider),
        actual_model=str(meta.actual_model),
        stream=bool(meta.stream),
        cache_status=meta.cache_status,
        cache_similarity=meta.cache_similarity,
        fallback_count=max(0, int(meta.fallback_count)),
        attempted_providers=[str(p) for p in meta.attempted_providers],
        status_code=int(meta.status_code),
        latency_ms=latency_ms,
        ttft_ms=ttft_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        estimated_cost_usd=estimated_cost_usd,
        pii_redacted_count=max(0, int(meta.pii_redacted_count)),
        injection_flagged=bool(meta.injection_flagged),
        error_code=sanitize_secret_text(meta.error_code),
        created_at_iso=str(meta.created_at_iso),
    )


def is_error_call(status_code: int, error_code: str | None) -> bool:
    """Return True when a call represents an HTTP or gateway error."""
    return status_code >= 400 or bool(error_code)


class GatewayLedger:
    """Thread-safe SQLite WAL persistence for sanitized gateway request telemetry."""

    def __init__(self, sqlite_path: str | Path | None = None) -> None:
        self._lock = threading.Lock()
        self._closed = False

        if sqlite_path is None or str(sqlite_path).strip() in ("", ":memory:"):
            self._is_memory = True
            self._sqlite_path = ":memory:"
        else:
            path = Path(sqlite_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._is_memory = False
            self._sqlite_path = str(path)

        self._conn = sqlite3.connect(self._sqlite_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            if not self._is_memory:
                self._conn.execute("PRAGMA journal_mode=WAL;")
                self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.commit()

    @property
    def sqlite_path(self) -> str:
        """Resolved SQLite database path or ':memory:'."""
        return self._sqlite_path

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("GatewayLedger is closed")

    def record(self, meta: GatewayCallMeta) -> None:
        """Persist a single sanitized GatewayCallMeta record."""
        clean = sanitize_call_meta(meta)
        params = (
            clean.request_id,
            clean.created_at_iso,
            clean.tenant,
            clean.key_id,
            clean.requested_model,
            clean.routed_provider,
            clean.actual_model,
            int(clean.stream),
            clean.cache_status,
            clean.fallback_count,
            clean.status_code,
            clean.latency_ms,
            clean.ttft_ms,
            clean.prompt_tokens,
            clean.completion_tokens,
            clean.total_tokens,
            clean.estimated_cost_usd,
            clean.pii_redacted_count,
            int(clean.injection_flagged),
            clean.error_code,
        )
        with self._lock:
            self._ensure_open()
            with self._conn:
                self._conn.execute(_INSERT_SQL, params)

    def tenant_rollups(self) -> list[TenantUsageSnapshot]:
        """Return per-tenant usage rollups ordered by cost desc, then requests desc."""
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(_TENANT_ROLLUPS_SQL).fetchall()
        return [
            TenantUsageSnapshot(
                tenant=str(row["tenant"]),
                requests=int(row["requests"]),
                errors=int(row["errors"]),
                cache_hits=int(row["cache_hits"]),
                prompt_tokens=int(row["prompt_tokens"]),
                completion_tokens=int(row["completion_tokens"]),
                estimated_cost_usd=round(float(row["estimated_cost_usd"]), 10),
            )
            for row in rows
        ]

    def recent(self, limit: int = 50) -> list[GatewayCallMeta]:
        """Return the most recent sanitized request records, newest first."""
        if limit <= 0:
            return []
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(_RECENT_SQL, (int(limit),)).fetchall()
        return [
            GatewayCallMeta(
                request_id=str(row["request_id"]),
                created_at_iso=str(row["created_at_iso"]),
                tenant=str(row["tenant"]),
                key_id=str(row["key_id"]),
                requested_model=str(row["requested_model"]),
                routed_provider=str(row["routed_provider"]),
                actual_model=str(row["actual_model"]),
                stream=bool(row["stream"]),
                cache_status=row["cache_status"],
                fallback_count=int(row["fallback_count"]),
                status_code=int(row["status_code"]),
                latency_ms=float(row["latency_ms"]),
                ttft_ms=float(row["ttft_ms"]) if row["ttft_ms"] is not None else None,
                prompt_tokens=int(row["prompt_tokens"]),
                completion_tokens=int(row["completion_tokens"]),
                total_tokens=int(row["total_tokens"]),
                estimated_cost_usd=float(row["estimated_cost_usd"]),
                pii_redacted_count=int(row["pii_redacted_count"]),
                injection_flagged=bool(row["injection_flagged"]),
                error_code=str(row["error_code"]) if row["error_code"] is not None else None,
            )
            for row in rows
        ]

    def totals(self) -> dict[str, Any]:
        """Return aggregate request, error, token, and cost totals across the ledger."""
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(_TOTALS_SQL).fetchone()
        if row is None:
            return {
                "total_requests": 0,
                "total_errors": 0,
                "total_tokens": 0,
                "total_cost_usd": 0.0,
            }
        return {
            "total_requests": int(row["total_requests"]),
            "total_errors": int(row["total_errors"]),
            "total_tokens": int(row["total_tokens"]),
            "total_cost_usd": round(float(row["total_cost_usd"]), 10),
        }

    def close(self) -> None:
        """Close the underlying SQLite connection (idempotent)."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.close()

    def __enter__(self) -> GatewayLedger:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
