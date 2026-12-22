"""Shared OpenAI-compatible wire models, gateway telemetry, and control-plane schemas."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

CircuitState = Literal["closed", "open", "half_open"]
CacheStatus = Literal["miss", "exact_hit", "semantic_hit", "bypass"]
RoutingStrategy = Literal["priority_failover", "weighted_round_robin", "least_latency"]
ProviderKind = Literal["openai_compatible", "mock_echo"]


class ChatMessage(BaseModel):
    """OpenAI-compatible chat message preserving tool calls & extra fields."""

    model_config = ConfigDict(extra="allow")

    role: str
    content: Any = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[dict[str, Any]] | None = None


class ChatCompletionRequest(BaseModel):
    """OpenAI/DeepSeek-compatible chat completions request preserving extra_body fields."""

    model_config = ConfigDict(extra="allow")

    model: str = Field(min_length=1, max_length=200)
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    max_tokens: int | None = Field(default=None, ge=1)
    tools: list[dict[str, Any]] | None = None
    tool_choice: Any = None
    response_format: dict[str, Any] | None = None
    user: str | None = None
    stream_options: dict[str, Any] | None = None


class UsageInfo(BaseModel):
    """Token usage summary."""

    model_config = ConfigDict(extra="allow")

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class ChatCompletionChoice(BaseModel):
    """Single OpenAI completion choice."""

    model_config = ConfigDict(extra="allow")

    index: int = 0
    message: ChatMessage
    finish_reason: str | None = "stop"


class ChatCompletionResponse(BaseModel):
    """OpenAI-compatible non-streaming chat completion response."""

    model_config = ConfigDict(extra="allow")

    id: str
    object: str = "chat.completion"
    created: int
    model: str
    choices: list[ChatCompletionChoice]
    usage: UsageInfo = Field(default_factory=UsageInfo)


class GatewayCallMeta(BaseModel):
    """Per-request gateway execution & attribution metadata."""

    model_config = ConfigDict(extra="ignore")

    request_id: str
    tenant: str = "default"
    key_id: str = "anonymous"
    requested_model: str
    routed_provider: str = ""
    actual_model: str = ""
    stream: bool = False
    cache_status: CacheStatus = "miss"
    cache_similarity: float | None = None
    fallback_count: int = 0
    attempted_providers: list[str] = Field(default_factory=list)
    status_code: int = 200
    latency_ms: float = 0.0
    ttft_ms: float | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    pii_redacted_count: int = 0
    injection_flagged: bool = False
    error_code: str | None = None
    created_at_iso: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class ProviderStatusSnapshot(BaseModel):
    """Live health, circuit breaker, and EWMA latency snapshot for one provider."""

    name: str
    kind: ProviderKind
    enabled: bool = True
    priority: int = 1
    weight: int = 100
    circuit_state: CircuitState = "closed"
    consecutive_failures: int = 0
    total_requests: int = 0
    total_failures: int = 0
    ewma_latency_ms: float = 0.0
    last_error: str | None = None
    cooldown_remaining_seconds: float = 0.0


class CacheStatsSnapshot(BaseModel):
    """Live exact + semantic cache telemetry."""

    enabled: bool = True
    exact_entries: int = 0
    semantic_entries: int = 0
    exact_hits: int = 0
    semantic_hits: int = 0
    misses: int = 0
    bypasses: int = 0
    evictions: int = 0
    hit_rate: float = 0.0


class TenantUsageSnapshot(BaseModel):
    """Per-tenant token, request, and USD cost ledger rollup."""

    tenant: str
    requests: int = 0
    errors: int = 0
    cache_hits: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated_cost_usd: float = 0.0


class GatewayOverviewSnapshot(BaseModel):
    """Control-plane dashboard and /admin/overview response."""

    status: Literal["ok", "degraded"] = "ok"
    uptime_seconds: float = 0.0
    inflight_requests: int = 0
    total_requests: int = 0
    total_errors: int = 0
    error_rate: float = 0.0
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    p99_ms: float = 0.0
    avg_ttft_ms: float | None = None
    total_tokens: int = 0
    total_cost_usd: float = 0.0
    routing_strategy: RoutingStrategy = "priority_failover"
    providers: list[ProviderStatusSnapshot] = Field(default_factory=list)
    cache: CacheStatsSnapshot = Field(default_factory=CacheStatsSnapshot)
    tenants: list[TenantUsageSnapshot] = Field(default_factory=list)
    recent_requests: list[GatewayCallMeta] = Field(default_factory=list)
